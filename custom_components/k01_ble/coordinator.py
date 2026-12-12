"""Short, serialized sessions using Home Assistant's connectable BLE devices."""

import asyncio
import logging
from collections import deque
from datetime import UTC, datetime, timedelta

from bleak.exc import BleakError
from homeassistant.components import bluetooth
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt

from . import DOMAIN
from .driver import EVENTS, FIELDS, K01, Profile, status_points
from .tuya_ble.exceptions import TuyaBLEError

_LOGGER = logging.getLogger(__name__)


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
        self.mutex = asyncio.Lock()
        self.events = deque(maxlen=100)
        self.cancel_check = None

    def record(self, timestamp, dp, value, source):
        event = {
            "address": self.profile.address,
            "time": datetime.fromtimestamp(timestamp, UTC).isoformat(),
            "event": EVENTS[dp],
            "value": value,
            "source": source,
        }
        if event not in self.events:
            self.events.appendleft(event)
            self.hass.bus.async_fire("k01_ble_access", event)

    async def _async_update_data(self):
        async with self.mutex:
            try:
                reports, _ = await self.session()
                return reports
            except HomeAssistantError as exc:
                raise UpdateFailed(str(exc)) from exc

    async def execute(self, operation):
        async with self.mutex:
            try:
                reports, result = await self.session(operation)
            except HomeAssistantError as exc:
                self.async_set_update_error(exc)
                raise
            self.async_set_updated_data(reports)
            return result

    async def session(self, operation=None):
        address = self.profile.address
        for attempt in range(2):
            device = bluetooth.async_ble_device_from_address(
                self.hass, address, connectable=True
            )
            if device is None:
                raise HomeAssistantError(
                    "No connectable Bluetooth adapter sees this lock"
                )
            reports = {}
            snapshot = asyncio.Event()
            changed = asyncio.Event()

            def report(points, reports=reports, changed=changed, snapshot=snapshot):
                reports.update(status_points(points))
                changed.set()
                if len(reports) == len(FIELDS):
                    snapshot.set()

            lock = K01(
                self.profile,
                device,
                event_callback=self.record,
                timezone=dt.DEFAULT_TIME_ZONE,
            )
            lock.register_callback(report)
            operation_started = False
            try:
                async with asyncio.timeout(40):
                    await lock.initialize()
                    await lock.update()
                    try:
                        await asyncio.wait_for(snapshot.wait(), 10)
                    except TimeoutError:
                        if "unlocked" not in reports:
                            raise
                result = None
                if operation:
                    operation_started = True
                    result = await operation(lock, reports, changed)
                if lock.log_error:
                    raise HomeAssistantError("Invalid K01 report. Check lock state")
                return reports, result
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
                try:
                    async with asyncio.timeout(10):
                        await lock.stop()
                except (TimeoutError, BleakError):
                    _LOGGER.warning("K01 disconnect did not complete")

    async def set_value(self, action, value, key, target):
        async def write(lock, reports, changed):
            if reports.get(key) == target:
                return
            async with asyncio.timeout(15):
                changed.clear()
                await lock.command(action, value)
                while reports.get(key) != target:
                    await changed.wait()
                    changed.clear()

        await self.execute(write)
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
        await super().async_shutdown()
