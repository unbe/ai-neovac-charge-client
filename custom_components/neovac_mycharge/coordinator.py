"""DataUpdateCoordinator and real-time SignalR push manager for NeoVac myCharge V."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
import logging
import random
import time
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import (
    NeoVacApiError,
    NeoVacAsyncClient,
    NeoVacAuthError,
    NeoVacConnectionError,
    evaluate_state_transitions,
)
from .const import (
    CONF_ENABLE_WEBSOCKET,
    CONF_SCAN_INTERVAL,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    EVENT_BUS_NAME,
    EVENT_CHARGING_STARTED,
    EVENT_CHARGING_STOPPED,
    EVENT_PRICE_UPDATED,
    EVENT_SETTINGS_CHANGED,
    FALLBACK_SCAN_INTERVAL,
    HUB_CONNECTOR,
    HUB_EVENTS,
    STATUS_CHARGING,
    STATUS_FINISHING,
    canonical_status,
)

_LOGGER = logging.getLogger(__name__)


def _get_ci(data: dict[str, Any], *keys: str, default: Any = None) -> Any:
    """Case-insensitive / camelCase + PascalCase dictionary lookup helper."""
    if not isinstance(data, dict):
        return default
    for k in keys:
        if k in data and data[k] is not None:
            return data[k]
        # Try camelCase / PascalCase variants
        camel = k[0].lower() + k[1:] if k else k
        pascal = k[0].upper() + k[1:] if k else k
        if camel in data and data[camel] is not None:
            return data[camel]
        if pascal in data and data[pascal] is not None:
            return data[pascal]
    return default


def _extract_station_status(data: dict[str, Any]) -> str | None:
    """Extracts station status directly from API payload."""
    if not isinstance(data, dict):
        return None
    raw = data.get("ocppStatus") or data.get("status")
    return canonical_status(raw) if raw else None


class NeoVacDataUpdateCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Manages polling NeoVac REST endpoints and streaming real-time SignalR hubs."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        client: NeoVacAsyncClient,
    ) -> None:
        self.entry = entry
        self.client = client
        scan_seconds = entry.options.get(
            CONF_SCAN_INTERVAL,
            entry.data.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL),
        )
        self.enable_websocket: bool = entry.options.get(
            CONF_ENABLE_WEBSOCKET,
            entry.data.get(CONF_ENABLE_WEBSOCKET, True),
        )
        self._base_scan_interval: int = int(scan_seconds)
        self._connected_hubs: set[str] = set()

        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=self._base_scan_interval),
        )

        self._stop_event = asyncio.Event()
        self._ws_tasks: list[asyncio.Task[None]] = []
        self._event_listeners: dict[int, list[Callable[[str, dict[str, Any]], None]]] = {}
        self._previous_statuses: dict[int, str] = {}
        self.selected_rfid_tags: dict[int, str | None] = {}
        self._live_transactions: dict[int, dict[str, Any]] = {}
        self._sites: list[dict[str, Any]] = []
        self._signalr_hub_updates: dict[str, datetime] = {}
        self._signalr_stream_updates: dict[str, dict[str, datetime]] = {}
        self._station_signalr_updates: dict[int, dict[str, dict[str, datetime]]] = {}
        self._signalr_latest_messages: dict[str, dict[str, Any]] = {
            "hubs": {},
            "streams": {},
        }

    @staticmethod
    def _infer_signalr_hub(target: str) -> str:
        """Infers the SignalR hub name from the event target when not explicitly provided."""
        if target in (
            "OnTransactionReport",
            "StartTransactionNotification",
            "StopTransactionNotification",
        ):
            return HUB_CONNECTOR
        return HUB_EVENTS

    def _record_signalr_update(
        self,
        hub_name: str,
        target: str,
        cp_id: int | None = None,
        timestamp: datetime | None = None,
        arguments: list[Any] | None = None,
    ) -> None:
        """Records the last-received UTC timestamp and optional latest payload for a SignalR hub and stream."""
        now = timestamp or datetime.now(timezone.utc)
        self._signalr_hub_updates[hub_name] = now
        if arguments is not None:
            msg_entry = {
                "timestamp": now.isoformat(),
                "target": target,
                "arguments": arguments,
            }
            self._signalr_latest_messages["hubs"][hub_name] = msg_entry
            if target:
                self._signalr_latest_messages["streams"].setdefault(hub_name, {})[
                    target
                ] = msg_entry
        if target:
            self._signalr_stream_updates.setdefault(hub_name, {})[target] = now
            if cp_id is not None:
                self._station_signalr_updates.setdefault(cp_id, {}).setdefault(
                    hub_name, {}
                )[target] = now
                if self.data:
                    cp_bundle = self.data.get("charge_points", {}).get(cp_id)
                    if isinstance(cp_bundle, dict):
                        cp_bundle["signalr_updates"] = {
                            h: {s: ts.isoformat() for s, ts in streams.items()}
                            for h, streams in self._station_signalr_updates[cp_id].items()
                        }
        if self.data:
            self.data["signalr_updates"] = {
                "hubs": {h: ts.isoformat() for h, ts in self._signalr_hub_updates.items()},
                "streams": {
                    h: {s: ts.isoformat() for s, ts in streams.items()}
                    for h, streams in self._signalr_stream_updates.items()
                },
            }

    def get_signalr_hub_last_update(
        self, hub_name: str, cp_id: int | None = None
    ) -> datetime | None:
        """Returns the latest UTC timestamp for a SignalR hub (station-scoped if available)."""
        if cp_id is not None:
            station_streams = self._station_signalr_updates.get(cp_id, {}).get(hub_name)
            if station_streams:
                return max(station_streams.values())
        return self._signalr_hub_updates.get(hub_name)

    def get_signalr_streams(
        self, hub_name: str, cp_id: int | None = None
    ) -> dict[str, datetime]:
        """Returns a mapping of SignalR stream target names to their latest UTC timestamps."""
        merged = dict(self._signalr_stream_updates.get(hub_name, {}))
        if cp_id is not None:
            merged.update(self._station_signalr_updates.get(cp_id, {}).get(hub_name, {}))
        return merged

    def get_signalr_latest_messages(self) -> dict[str, Any]:
        """Returns the latest SignalR message received per hub and per stream target."""
        return {
            "hubs": dict(self._signalr_latest_messages.get("hubs", {})),
            "streams": {
                hub: dict(streams)
                for hub, streams in self._signalr_latest_messages.get("streams", {}).items()
            },
        }

    @callback
    def _set_poll_interval(self, seconds: int) -> None:
        """Dynamically adjusts the coordinator polling interval based on WebSocket health."""
        new_interval = timedelta(seconds=seconds)
        if self.update_interval != new_interval:
            _LOGGER.info(
                "Coordinator polling interval adjusted to %ds (WebSocket %s)",
                seconds,
                "connected" if seconds == self._base_scan_interval else "disconnected",
            )
            self.update_interval = new_interval
            if hasattr(self, "_unsub_refresh") and self._unsub_refresh:
                self._unsub_refresh()
                self._unsub_refresh = None
            if hasattr(self, "_schedule_refresh"):
                self._schedule_refresh()

    def register_event_listener(
        self,
        charge_point_id: int,
        listener: Callable[[str, dict[str, Any]], None],
    ) -> Callable[[], None]:
        """Registers an EventEntity listener for a specific charge point."""
        listeners = self._event_listeners.setdefault(int(charge_point_id), [])
        listeners.append(listener)

        @callback
        def _remove() -> None:
            if listener in listeners:
                listeners.remove(listener)

        return _remove

    @callback
    def _emit_event(
        self,
        charge_point_id: int,
        event_type: str,
        event_data: dict[str, Any] | None = None,
    ) -> None:
        """Dispatches an event to both HA EventEntity listeners and the HA Event Bus."""
        cp_id = int(charge_point_id)
        payload = {
            "charge_point_id": cp_id,
            "type": event_type,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            **(event_data or {}),
        }

        if self.data and cp_id in self.data.get("charge_points", {}):
            self.data["charge_points"][cp_id]["last_event"] = payload

        # 1. Fire generic and specific events on the Home Assistant Event Bus
        self.hass.bus.async_fire(EVENT_BUS_NAME, payload)
        self.hass.bus.async_fire(f"{DOMAIN}_{event_type}", payload)

        # 2. Notify EventEntity instances for this charge point
        for listener in self._event_listeners.get(cp_id, []):
            try:
                listener(event_type, payload)
            except Exception as err:
                _LOGGER.error("Error in event listener for CP %s (%s): %s", cp_id, event_type, err, exc_info=True)

    def _check_and_emit_status_transitions(
        self,
        cp_id: int,
        new_status: str | None,
        error_code: str | None = None,
        error_charging: bool = False,
        extra: dict[str, Any] | None = None,
    ) -> None:
        """Evaluates status transitions and fires corresponding lifecycle events."""
        prev_status = self._previous_statuses.get(cp_id)
        events = evaluate_state_transitions(
            previous_status=prev_status,
            new_status=new_status,
            error_code=error_code,
            error_charging=error_charging,
        )
        if new_status:
            self._previous_statuses[cp_id] = new_status

        for evt in events:
            self._emit_event(
                cp_id,
                evt,
                {
                    "previous_status": prev_status,
                    "new_status": new_status,
                    **(extra or {}),
                },
            )

    async def _async_update_data(self) -> dict[str, Any]:
        """Fetches full state across REST endpoints."""
        try:
            user_info = await self.client.async_get_user_info()
        except NeoVacAuthError as err:
            raise ConfigEntryAuthFailed(f"Authentication failed: {err}") from err
        except (NeoVacApiError, Exception) as err:
            raise UpdateFailed(f"Error communicating with NeoVac API: {err}") from err

        # Fetch account-level resources (RFIDs, invoices, notification settings)
        rfids: list[dict[str, Any]] | None = None
        invoices: list[dict[str, Any]] | None = None
        notification_settings: dict[str, Any] | None = None

        results = await asyncio.gather(
            self.client.async_list_rfids(),
            self.client.async_list_invoices(),
            self.client.async_get_notification_settings(),
            return_exceptions=True,
        )
        if isinstance(results[0], Exception):
            _LOGGER.warning("Error fetching RFIDs: %s", results[0])
            rfids = None
        elif isinstance(results[0], list):
            rfids = results[0]

        if isinstance(results[1], Exception):
            _LOGGER.warning("Error fetching invoices: %s", results[1])
            invoices = None
        elif isinstance(results[1], list):
            invoices = results[1]

        if isinstance(results[2], Exception):
            _LOGGER.warning("Error fetching notification settings: %s", results[2])
            notification_settings = None
        elif isinstance(results[2], dict):
            notification_settings = results[2]

        charge_points: dict[int, dict[str, Any]] = {}
        sites = _get_ci(user_info, "sites", default=[]) or []

        for site in sites:
            site_id = _get_ci(site, "siteId", default="")
            site_name = _get_ci(site, "siteName", "name", default="")
            cps = _get_ci(site, "userChargePoints", default=[]) or []

            for cp in cps:
                raw_cp_id = _get_ci(cp, "chargePointId")
                if raw_cp_id is None:
                    continue
                cp_id = int(raw_cp_id)

                conn_num = int(_get_ci(cp, "connectorNumber", default=1) or 1)
                # Fetch per-station report, analytics, pricing, and guest invitations concurrently
                cp_tasks = await asyncio.gather(
                    self.client.async_get_charge_report(cp_id),
                    self.client.async_get_analytics(cp_id, resolution="Month"),
                    self.client.async_get_pricing(cp_id, conn_num),
                    self.client.async_get_guest_invitations(cp_id),
                    return_exceptions=True,
                )
                if isinstance(cp_tasks[0], Exception):
                    _LOGGER.warning("Error fetching charge report for station %s: %s", cp_id, cp_tasks[0])
                    report = None
                elif isinstance(cp_tasks[0], dict):
                    report = cp_tasks[0]
                else:
                    report = None

                if isinstance(cp_tasks[1], Exception):
                    _LOGGER.warning("Error fetching analytics for station %s: %s", cp_id, cp_tasks[1])
                    analytics = None
                elif isinstance(cp_tasks[1], dict):
                    analytics = cp_tasks[1]
                else:
                    analytics = None

                if isinstance(cp_tasks[2], Exception):
                    _LOGGER.warning("Error fetching pricing for station %s: %s", cp_id, cp_tasks[2])
                    pricing = None
                elif isinstance(cp_tasks[2], dict):
                    pricing = cp_tasks[2]
                else:
                    pricing = None

                if isinstance(cp_tasks[3], Exception):
                    _LOGGER.warning("Error fetching guest invitations for station %s: %s", cp_id, cp_tasks[3])
                    invitations = None
                elif isinstance(cp_tasks[3], list):
                    invitations = cp_tasks[3]
                else:
                    invitations = None

                status = _extract_station_status(cp)
                if status:
                    self._check_and_emit_status_transitions(cp_id, status)

                existing_cp = (
                    self.data.get("charge_points", {}).get(cp_id, {})
                    if self.data
                    else {}
                )

                # Check if station metadata contains active transaction details
                active_tx = _get_ci(cp, "activeTransaction", "transaction", "currentTransaction")
                if isinstance(active_tx, dict) and not self._live_transactions.get(cp_id):
                    self._live_transactions[cp_id] = active_tx

                charge_points[cp_id] = {
                    "info": {
                        **cp,
                        "siteId": site_id,
                        "siteName": site_name,
                    },
                    "live_transaction": self._live_transactions.get(cp_id, {}),
                    "report": report,
                    "analytics": analytics,
                    "pricing": pricing,
                    "guest_invitations": invitations,
                    "last_event": existing_cp.get("last_event"),
                    "signalr_updates": {
                        h: {s: ts.isoformat() for s, ts in streams.items()}
                        for h, streams in self._station_signalr_updates.get(cp_id, {}).items()
                    },
                }

        # Store latest sites and ensure background SignalR WebSocket tasks are running
        self._sites = sites
        if self.enable_websocket and charge_points:
            self.async_start_websocket_listeners(list(charge_points.keys()), sites=sites)

        return {
            "account_id": _get_ci(user_info, "accountId", default=""),
            "user_info": user_info,
            "charge_points": charge_points,
            "rfids": rfids,
            "invoices": invoices,
            "notification_settings": notification_settings,
            "signalr_updates": {
                "hubs": {h: ts.isoformat() for h, ts in self._signalr_hub_updates.items()},
                "streams": {
                    h: {s: ts.isoformat() for s, ts in streams.items()}
                    for h, streams in self._signalr_stream_updates.items()
                },
            },
        }

    # -------------------------------------------------------------------------
    # Real-Time SignalR WebSocket Push Management
    # -------------------------------------------------------------------------

    @callback
    def async_start_websocket_listeners(
        self,
        charge_point_ids: list[int],
        sites: list[dict[str, Any]] | None = None,
    ) -> None:
        """Starts background SignalR WebSocket tasks for StatusHub and ConnectorHub with auto-healing."""
        if sites:
            self._sites = sites
        # Prune finished tasks
        self._ws_tasks = [t for t in self._ws_tasks if not t.done()]
        running_hubs = {t.get_name().replace("neovac_signalr_", "") for t in self._ws_tasks}
        if len(running_hubs) >= 2:
            return
        self._stop_event.clear()
        for hub in (HUB_EVENTS, HUB_CONNECTOR):
            if hub not in running_hubs:
                task = self.entry.async_create_background_task(
                    self.hass,
                    self._async_hub_loop(hub, charge_point_ids),
                    name=f"neovac_signalr_{hub}",
                )
                self._ws_tasks.append(task)

    async def async_stop_websocket_listeners(self) -> None:
        """Stops all running SignalR WebSocket tasks."""
        self._stop_event.set()
        for task in self._ws_tasks:
            task.cancel()
        if self._ws_tasks:
            await asyncio.gather(*self._ws_tasks, return_exceptions=True)
        self._ws_tasks.clear()
        self._connected_hubs.clear()
        self._set_poll_interval(FALLBACK_SCAN_INTERVAL)

    async def _async_hub_loop(
        self, hub_name: str, charge_point_ids: list[int]
    ) -> None:
        """Persistent reconnect loop for a SignalR hub with limited exponential backoff."""
        backoff = 2.0
        max_backoff = 60.0
        consecutive_failures = 0
        was_connected_before = False

        @callback
        def _on_connected() -> None:
            nonlocal was_connected_before, backoff, consecutive_failures
            _LOGGER.info("SignalR hub '%s' connected successfully", hub_name)
            self._connected_hubs.add(hub_name)
            if HUB_EVENTS in self._connected_hubs:
                self._set_poll_interval(self._base_scan_interval)
            # If reconnecting after an outage, synchronize coordinator data with REST
            if was_connected_before:
                self.hass.async_create_task(self.async_request_refresh())
            was_connected_before = True

        async def _on_event(target: str, arguments: list[Any]) -> None:
            await self.async_handle_signalr_event(target, arguments, hub_name=hub_name)

        while not self._stop_event.is_set():
            connected_at = time.monotonic()
            current_sites = self._sites or (self.data.get("user_info", {}).get("sites", []) if self.data else [])
            try:
                await self.client.async_stream_signalr_hub(
                    hub_name=hub_name,
                    event_callback=_on_event,
                    charge_point_ids=charge_point_ids,
                    sites=current_sites,
                    stop_event=self._stop_event,
                    on_connected=_on_connected,
                )
                if self._stop_event.is_set():
                    break
                consecutive_failures += 1
                _LOGGER.warning(
                    "SignalR hub '%s' disconnected, reconnecting in %.1fs (attempt %d, max backoff %.0fs)",
                    hub_name,
                    backoff,
                    consecutive_failures,
                    max_backoff,
                )
            except asyncio.CancelledError:
                break
            except NeoVacAuthError as err:
                consecutive_failures += 1
                _LOGGER.warning(
                    "SignalR auth token expired on hub '%s' (%s), attempting refresh (attempt %d)",
                    hub_name,
                    err,
                    consecutive_failures,
                )
                try:
                    await self.client.async_refresh_access_token()
                except NeoVacAuthError as refresh_err:
                    _LOGGER.error(
                        "SignalR auth refresh failed permanently on hub '%s': %s. Stopping listener and triggering reauth.",
                        hub_name,
                        refresh_err,
                    )
                    if hasattr(self.entry, "async_start_reauth"):
                        self.entry.async_start_reauth(self.hass)
                    break
                except Exception as refresh_err:
                    _LOGGER.error(
                        "SignalR auth refresh failed on hub '%s': %s",
                        hub_name,
                        refresh_err,
                    )
            except Exception as err:
                consecutive_failures += 1
                _LOGGER.warning(
                    "SignalR hub '%s' connection failed (%s), reconnecting in %.1fs (attempt %d, max backoff %.0fs)",
                    hub_name,
                    err,
                    backoff,
                    consecutive_failures,
                    max_backoff,
                )
            finally:
                self._connected_hubs.discard(hub_name)
                if HUB_EVENTS not in self._connected_hubs and not self._stop_event.is_set():
                    self._set_poll_interval(FALLBACK_SCAN_INTERVAL)

            # If connection was active and stable for >=30 seconds, reset backoff
            duration = time.monotonic() - connected_at
            if duration >= 30.0:
                backoff = 2.0
                consecutive_failures = 0

            if not self._stop_event.is_set():
                jitter = random.uniform(0, backoff * 0.2)
                sleep_time = min(backoff + jitter, max_backoff)
                try:
                    await asyncio.sleep(sleep_time)
                except asyncio.CancelledError:
                    break
                backoff = min(backoff * 2.0, max_backoff)

    async def async_handle_signalr_event(
        self,
        target: str,
        arguments: list[Any],
        hub_name: str | None = None,
    ) -> None:
        """Processes incoming real-time SignalR invocation messages."""
        if not self.data:
            return

        resolved_hub = hub_name or self._infer_signalr_hub(target)
        now = datetime.now(timezone.utc)
        self._record_signalr_update(
            resolved_hub, target, timestamp=now, arguments=arguments
        )

        try:
            # Handle account-level push events that are not bound to a specific charge point
            if target == "UpdateRfid":
                _LOGGER.debug("Received UpdateRfid SignalR event, refreshing registered RFID badges")
                # If server passed the updated list directly in arguments, apply it immediately
                if arguments and isinstance(arguments[0], list):
                    self.data["rfids"] = arguments[0]
                    self.async_set_updated_data(self.data)
                    return
                if arguments and isinstance(arguments[0], dict) and isinstance(arguments[0].get("rfids"), list):
                    self.data["rfids"] = arguments[0]["rfids"]
                    self.async_set_updated_data(self.data)
                    return
                # Otherwise re-fetch via REST as the official mobile app does (UpdateRfid takes 0 arguments)
                try:
                    new_rfids = await self.client.async_list_rfids()
                    self.data["rfids"] = new_rfids
                    self.async_set_updated_data(self.data)
                except Exception as err:
                    _LOGGER.warning("Failed to refresh RFIDs after UpdateRfid event: %s", err)
                return

            if target == "UpdateUserNotificationSettings":
                _LOGGER.debug("Received UpdateUserNotificationSettings SignalR event, refreshing notification settings")
                if arguments and isinstance(arguments[0], dict):
                    self.data["notification_settings"] = {
                        **(self.data.get("notification_settings") or {}),
                        **arguments[0],
                    }
                    self.async_set_updated_data(self.data)
                    return
                try:
                    new_settings = await self.client.async_get_notification_settings()
                    self.data["notification_settings"] = new_settings
                    self.async_set_updated_data(self.data)
                except Exception as err:
                    _LOGGER.warning("Failed to refresh notification settings: %s", err)
                return

            if target in (
                "AddChargePoint",
                "RemoveChargePoint",
                "UserDefinedNameChanged",
                "SiteNameChanged",
                "SitesChanged",
            ):
                _LOGGER.debug("Received %s SignalR event, requesting coordinator refresh", target)
                if target == "UserDefinedNameChanged" and arguments and isinstance(arguments[0], dict):
                    arg = arguments[0]
                    raw_id = _get_ci(arg, "chargePointId", "id")
                    new_name = _get_ci(arg, "name", "userDefinedName", "newName", "chargePointName")
                    if raw_id is not None and new_name:
                        cp_id = int(raw_id)
                        if cp_id in self.data.get("charge_points", {}):
                            self.data["charge_points"][cp_id]["info"]["userDefinedName"] = str(new_name)
                            self.async_set_updated_data(self.data)
                self.hass.async_create_task(self.async_request_refresh())
                return

            if not arguments:
                return
            first_arg = arguments[0] if (arguments and isinstance(arguments[0], dict)) else {}
            charge_points = self.data.get("charge_points", {})
            if not charge_points:
                return

            # Both ReceiveChargePointSiteStatusUpdate and ReceiveChargePointSiteStatusFullUpdate
            # pass ConnectorState[] from the backend.
            if target in (
                "ReceiveChargePointSiteStatusUpdate",
                "ReceiveChargePointSiteStatusFullUpdate",
            ):
                items = arguments[0] if (arguments and isinstance(arguments[0], list)) else arguments
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    serial = item.get("chargePointSerialNo")
                    target_cp_id: int | None = None
                    if serial:
                        for cid, cb in charge_points.items():
                            if cb.get("info", {}).get("serialNumber") == serial:
                                target_cp_id = cid
                                break
                    if target_cp_id is None and len(charge_points) == 1:
                        target_cp_id = next(iter(charge_points.keys()))

                    if target_cp_id and target_cp_id in charge_points:
                        self._record_signalr_update(
                            resolved_hub, target, cp_id=target_cp_id, timestamp=now
                        )
                        cb_info = charge_points[target_cp_id]["info"]
                        is_online = item.get("isOnline")
                        if is_online is not None:
                            cb_info["isOnline"] = bool(is_online)
                        conn_id = item.get("connectorId")
                        new_st = _extract_station_status(item)
                        _LOGGER.debug(
                            "SignalR '%s' for station %s (connectorId=%s, serial=%s): status='%s' (prev_status='%s', prev_connectorZero='%s')",
                            target,
                            target_cp_id,
                            conn_id,
                            serial,
                            new_st,
                            cb_info.get("status"),
                            cb_info.get("connectorZeroStatus"),
                        )
                        if new_st:
                            if conn_id == 0:
                                cb_info["connectorZeroStatus"] = new_st
                            else:
                                cb_info["status"] = new_st
                                self._check_and_emit_status_transitions(
                                    target_cp_id,
                                    new_st,
                                    error_code=item.get("errorCode"),
                                    extra=item,
                                )
                self.async_set_updated_data(self.data)
                return

            # Resolve target charge_point_id from payload (or default to single station)
            raw_cp_id = _get_ci(first_arg, "chargePointId")
            serial = _get_ci(
                first_arg, "chargePointSerialNumber", "chargePointSerialNo", "serialNumber"
            )
            cp_id: int | None = int(raw_cp_id) if raw_cp_id is not None else None

            if cp_id is None and serial:
                for candidate_id, cp_bundle in charge_points.items():
                    if _get_ci(cp_bundle.get("info", {}), "serialNumber") == serial:
                        cp_id = candidate_id
                        break

            if cp_id is None and len(charge_points) == 1:
                cp_id = next(iter(charge_points.keys()))

            if cp_id is None or cp_id not in charge_points:
                return

            self._record_signalr_update(resolved_hub, target, cp_id=cp_id, timestamp=now)
            cp_bundle = charge_points[cp_id]
            cp_info = cp_bundle["info"]

            if target in ("OnTransactionReport", "ReceiveConnectorTransactionUpdate"):
                live_tx = {**self._live_transactions.get(cp_id, {}), **first_arg}
                has_end = bool(_get_ci(first_arg, "end", "hasEnd", "transactionEnded", default=False))
                tx_status = _extract_station_status(first_arg)

                if has_end:
                    self._live_transactions[cp_id] = live_tx
                    cp_bundle["live_transaction"] = live_tx
                    prev_st = self._previous_statuses.get(cp_id)
                    end_st = tx_status or STATUS_FINISHING
                    self._check_and_emit_status_transitions(
                        cp_id,
                        end_st,
                        extra={"transaction_id": _get_ci(first_arg, "transactionId")},
                    )
                    if prev_st == end_st:
                        self._emit_event(cp_id, EVENT_CHARGING_STOPPED, live_tx)
                    self.async_set_updated_data(self.data)
                    # Refresh historical reports so last session & 30-day totals update
                    self.hass.async_create_task(self.async_request_refresh())
                    return

                if tx_status:
                    cp_info["status"] = tx_status

                self._live_transactions[cp_id] = live_tx
                cp_bundle["live_transaction"] = live_tx

                self._check_and_emit_status_transitions(
                    cp_id,
                    cp_info.get("status"),
                    error_code=_get_ci(first_arg, "errorCode"),
                    error_charging=bool(_get_ci(first_arg, "errorCharging", default=False)),
                    extra=live_tx,
                )
                self.async_set_updated_data(self.data)

            elif target == "StartTransactionNotification":
                st = _extract_station_status(first_arg) or STATUS_CHARGING
                cp_info["status"] = st
                prev_st = self._previous_statuses.get(cp_id)
                self._check_and_emit_status_transitions(cp_id, st, extra=first_arg)
                if prev_st == st:
                    self._emit_event(cp_id, EVENT_CHARGING_STARTED, first_arg)
                self.async_set_updated_data(self.data)

            elif target == "StopTransactionNotification":
                st = _extract_station_status(first_arg) or STATUS_FINISHING
                cp_info["status"] = st
                prev_st = self._previous_statuses.get(cp_id)
                self._check_and_emit_status_transitions(cp_id, st, extra=first_arg)
                if prev_st == st:
                    self._emit_event(cp_id, EVENT_CHARGING_STOPPED, first_arg)
                self.async_set_updated_data(self.data)
                self.hass.async_create_task(self.async_request_refresh())

            elif target == "PriceUpdate":
                cp_bundle["pricing"] = {**cp_bundle.get("pricing", {}), **first_arg}
                self._emit_event(cp_id, EVENT_PRICE_UPDATED, first_arg)
                self.async_set_updated_data(self.data)

            elif target in (
                "ConnectorChanged",
                "StatusNotificationReceivedIntegrationEvent",
            ):
                new_status = _extract_station_status(first_arg)
                conn_id = first_arg.get("connectorId")
                is_online = first_arg.get("isOnline")
                if is_online is not None:
                    cp_info["isOnline"] = bool(is_online)
                neovac_id = _get_ci(first_arg, "neoVacId")
                if neovac_id:
                    cp_info["neoVacId"] = str(neovac_id)
                pos = _get_ci(first_arg, "position")
                if pos:
                    cp_info["position"] = str(pos)

                _LOGGER.debug(
                    "SignalR '%s' for station %s (connectorId=%s): status='%s' (prev_status='%s', prev_connectorZero='%s')",
                    target,
                    cp_id,
                    conn_id,
                    new_status,
                    cp_info.get("status"),
                    cp_info.get("connectorZeroStatus"),
                )

                if new_status:
                    if conn_id == 0:
                        cp_info["connectorZeroStatus"] = new_status
                    else:
                        cp_info["status"] = new_status

                if conn_id != 0 and new_status:
                    self._check_and_emit_status_transitions(
                        cp_id,
                        new_status,
                        error_code=first_arg.get("errorCode"),
                        error_charging=bool(first_arg.get("errorCharging", False)),
                        extra=first_arg,
                    )
                self.async_set_updated_data(self.data)

            elif target in (
                "ConnectorChangedPlugAndCharge",
                "ConnectorChangedNightCharging",
                "ConnectorChangedPermanentCableLock",
                "ChargePointChangedPermanentCableLock",
            ):
                settings = cp_info.setdefault("chargePointSettings", {})
                pnc = _get_ci(first_arg, "plugAndCharge", "plugAndChargeEnabled")
                if pnc is not None:
                    settings["plugAndChargeEnabled"] = bool(pnc)
                night = _get_ci(first_arg, "newNightCharging", "nightChargingEnabled")
                if night is not None:
                    settings["nightChargingEnabled"] = bool(night)
                lock = _get_ci(first_arg, "permanentCableLock", "permanentCableLockEnabled")
                if lock is not None:
                    settings["permanentCableLockEnabled"] = bool(lock)

                self._emit_event(cp_id, EVENT_SETTINGS_CHANGED, first_arg)
                self.async_set_updated_data(self.data)
        except Exception as err:
            _LOGGER.error(
                "Error processing SignalR event '%s' with arguments %s: %s",
                target,
                arguments,
                err,
                exc_info=True,
            )
