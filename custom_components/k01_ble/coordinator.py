"""Short, serialized sessions using Home Assistant's connectable BLE devices."""

import asyncio
import logging
from collections import deque
from datetime import UTC, datetime, timedelta

from bleak.exc import BleakError
from homeassistant.components import bluetooth
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt

from . import DOMAIN
from .driver import EVENTS, K01, Profile, status_points
from .tuya_ble.exceptions import TuyaBLEError

_LOGGER = logging.getLogger(__name__)
UNLOCK_TIMEOUT = 10
IDLE_SECONDS = 12
WRITE_TIMEOUT = 15


class MotorUnconfirmed(HomeAssistantError):
    """The command returned but the knob never reported the motor position."""


class KnobCoordinator(DataUpdateCoordinator):
    def __init__(self, hass, entry):
        minutes = entry.data["interval"]
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            config_entry=entry,
            update_interval=timedelta(minutes=minutes) if minutes else None,
        )
        self.profile = Profile(entry.data)
        self.firmware = None
        self.mutex = asyncio.Lock()
        self.idle_lock = None
        self.cancel_idle = None
        self.stop_listening = None
        self.events = deque(maxlen=100)
        self.cancel_check = None

    @property
    def supports_battery(self):
        # Firmware 1.7 alternates between 0 and 100 on a fresh battery.
        return self.firmware != "1.7"

    def record(self, timestamp, dp, value, source):
        event = {
            "address": self.profile.address,
            "time": datetime.fromtimestamp(timestamp, UTC).isoformat(),
            "event": EVENTS[dp],
            "value": value,
            "source": source,
        }
        if any(event.items() <= previous.items() for previous in self.events):
            return
        # Keep names in the admin log only. Do not publish them on the event bus.
        label = {}
        if dp == 12:
            label = self.config_entry.options.get("fingerprints", {}).get(
                str(value), {}
            )
        self.events.appendleft({**event, **label})
        self.hass.bus.async_fire("k01_ble_access", event)

    async def _async_update_data(self):
        async with self.mutex:
            try:
                reports, _ = await self.session()
                return reports
            except HomeAssistantError as exc:
                raise UpdateFailed(str(exc)) from exc

    async def execute(self, operation=None, *, key=None):
        async with self.mutex:
            try:
                reports, result = await self.session(
                    operation, key=key, keep_open=operation is None or key is not None
                )
            except (ServiceValidationError, MotorUnconfirmed):
                raise
            except HomeAssistantError as exc:
                self.async_set_update_error(exc)
                raise
            self.async_set_updated_data(reports)
            return result

    async def disconnect(self, lock):
        try:
            async with asyncio.timeout(10):
                await lock.stop()
        except (TimeoutError, BleakError):
            _LOGGER.warning("K01 disconnect did not complete")

    def take_idle(self):
        lock = self.idle_lock
        if lock is not None:
            self.idle_lock = None
            self.cancel_idle()
            self.cancel_idle = None
            if self.stop_listening:
                self.stop_listening()
                self.stop_listening = None
        return lock

    def idle_report(self, points):
        # V1.7 only sends DP 47 when the motor changes, including while idle.
        motor = dict(status_points(points)).get("unlocked")
        if motor is None:
            return
        self.async_set_updated_data({**self.data, "unlocked": motor})
        if not motor and self.cancel_check:
            self.cancel_check()
            self.cancel_check = None

    async def close_idle(self, _now=None):
        timer = self.cancel_idle
        async with self.mutex:
            if _now is not None and timer is not self.cancel_idle:
                return
            if lock := self.take_idle():
                await self.disconnect(lock)

    async def session(self, operation=None, *, key=None, keep_open=False):
        address = self.profile.address
        partial = "unlocked" not in self.profile.status_fields
        for attempt in range(2):
            lock = self.take_idle()
            # A second status request on V1.7 only returns battery reports.
            # Reconnect for refreshes, reuse a live session for writes.
            if lock is not None and (
                not lock.connected or (key is None and (operation or partial))
            ):
                await self.disconnect(lock)
                lock = None
            fresh = lock is None
            _LOGGER.debug(
                "K01 session using %s connection", "new" if fresh else "existing"
            )
            if fresh:
                device = bluetooth.async_ble_device_from_address(
                    self.hass, address, connectable=True
                )
                if device is None:
                    raise HomeAssistantError(
                        "No connectable Bluetooth adapter sees this lock"
                    )
                lock = K01(
                    self.profile,
                    device,
                    event_callback=self.record,
                    timezone=dt.DEFAULT_TIME_ZONE,
                )
            reports = {}
            snapshot = asyncio.Event()
            changed = asyncio.Event()

            def report(points, reports=reports, changed=changed, snapshot=snapshot):
                reports.update(status_points(points))
                changed.set()
                if self.profile.status_fields <= reports.keys() or (
                    key in reports and "unlocked" in reports
                ):
                    snapshot.set()

            unregister = lock.register_callback(report)
            operation_started = False
            started = asyncio.get_running_loop().time()
            phase = "Bluetooth setup and status request"
            try:
                async with asyncio.timeout(40):
                    if fresh:
                        await lock.initialize()
                    if fresh or not partial:
                        await lock.update()
                        self.firmware = lock.device_version
                        phase = "status report"
                        try:
                            await asyncio.wait_for(snapshot.wait(), 10)
                        except TimeoutError:
                            if "unlocked" not in reports:
                                raise
                result = None
                if lock.log_error:
                    raise HomeAssistantError("Invalid K01 report. Check lock state")
                if operation:
                    phase = "operation and confirmation"
                    operation_started = True
                    result = await operation(lock, reports, changed)
                    if lock.log_error:
                        raise HomeAssistantError("Invalid K01 report. Check lock state")
                if keep_open:
                    # Only fresh reports can authorize a write or confirm its result.
                    # Preserve unrelated settings when the knob reports them later.
                    if not partial or not fresh:
                        reports = {**(self.data or {}), **reports}
                    self.cancel_idle = async_call_later(
                        self.hass, IDLE_SECONDS, self.close_idle
                    )
                    self.idle_lock = lock
                return reports, result
            except asyncio.CancelledError:
                _LOGGER.info(
                    "K01 cancelled during %s after %.2fs on %s connection",
                    phase,
                    asyncio.get_running_loop().time() - started,
                    "new" if fresh else "reused",
                )
                raise
            except (BleakError, TuyaBLEError, TimeoutError, ValueError) as exc:
                if operation_started:
                    raise HomeAssistantError(
                        "K01 operation unconfirmed. Refresh before retrying"
                    ) from exc
                if attempt:
                    raise HomeAssistantError(
                        f"K01 Bluetooth setup failed ({type(exc).__name__}). "
                        "Close Smart Life and check adapter or proxy range. "
                        "Home Assistant will retry automatically."
                    ) from exc
            finally:
                unregister()
                if partial and self.idle_lock is lock:
                    self.stop_listening = lock.register_callback(self.idle_report)
                if self.idle_lock is not lock:
                    await self.disconnect(lock)

    async def set_value(self, action, value, key, target):
        deadline = None
        if action == "unlock":
            deadline = asyncio.get_running_loop().time() + UNLOCK_TIMEOUT
        attempted = False

        async def write(lock, reports, changed):
            nonlocal attempted
            if reports.get(key) == target:
                return
            changed.clear()
            if deadline is not None and asyncio.get_running_loop().time() >= deadline:
                raise HomeAssistantError("Unlock expired before sending")
            attempted = True
            sent = False
            try:
                async with asyncio.timeout(WRITE_TIMEOUT):
                    await lock.command(action, value)
                    sent = True
                    while reports.get(key) != target:
                        await changed.wait()
                        changed.clear()
            except TimeoutError as exc:
                if (
                    sent
                    and key == "unlocked"
                    and key not in self.profile.status_fields
                    and lock.connected
                ):
                    self.async_set_updated_data(
                        {**self.data, **reports, "unlocked": None}
                    )
                    raise MotorUnconfirmed(
                        "No motor report from this K01. Check the physical lock."
                    ) from exc
                raise

        try:
            async with asyncio.timeout_at(deadline):
                await self.execute(write, key=key)
        except TimeoutError as exc:
            if attempted:
                error = HomeAssistantError(
                    "Unlock unconfirmed. Check lock before retrying"
                )
                self.async_set_update_error(error)
                raise error from exc
            raise HomeAssistantError("Unlock expired before sending") from exc
        if self.cancel_check:
            self.cancel_check()
            self.cancel_check = None
        if self.data.get("unlocked") and self.data.get("auto_lock"):

            async def verify(_now):
                self.cancel_check = None
                await self.async_refresh()

            self.cancel_check = async_call_later(
                self.hass, self.data.get("delay_seconds", 5) + 2, verify
            )

    async def async_shutdown(self):
        if self.cancel_check:
            self.cancel_check()
        await self.close_idle()
        await super().async_shutdown()
