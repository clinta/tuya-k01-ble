"""Short, serialized sessions using Home Assistant's connectable BLE devices."""

import asyncio
import logging
from collections import deque
from datetime import UTC, datetime, timedelta
from time import monotonic

from bleak.exc import BleakError
from bleak_retry_connector import BleakClientWithServiceCache, BleakNotFoundError
from homeassistant.components import bluetooth, persistent_notification
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt

from . import DOMAIN
from .driver import EVENTS, K01, Profile, status_points
from .tuya_ble.exceptions import TuyaBLEError

_LOGGER = logging.getLogger(__name__)
UNLOCK_TIMEOUT = 10
WEAK_SIGNAL_DBM = -80
IDLE_SECONDS = 12
WRITE_TIMEOUT = 15
STATUS_TIMEOUT = 10
PRE_WRITE_WAIT = 0.4
RESTORE_TIMEOUT = 30
RESTORE_BACKOFF = 2
REFRESH_GRACE = 0.5
RETRY_REFRESH_SECONDS = 90


def available_proxies(paths):
    """Return proxy sources with a free connection slot, excluding local adapters."""
    return {
        path.scanner.source
        for path in paths
        if path.scanner.connector and path.scanner.connector.can_connect()
    }


class ProxyClient(BleakClientWithServiceCache):
    """Keep HA's first choice, then try other available proxies before repeating."""

    # Leave room for four connection attempts during a status request.
    attempt_timeout = 8
    _tried_proxies = frozenset()

    def _async_get_backend_for_ble_device(self, manager, scanner, ble_device):
        """Let HA try a different free proxy after a failed connection."""
        # habluetooth asks its client about each candidate in score order.
        # A new client is created per connection, so this preference applies
        # only to retries within one request. Keep HA's own slot checks.
        if scanner.connector and self._tried_proxies:
            paths = manager.async_scanner_devices_by_address(ble_device.address, True)
            free = available_proxies(paths)
            remaining = free - self._tried_proxies
            if not remaining:
                self._tried_proxies = frozenset()
            elif scanner.source not in remaining:
                return None
            elif len(self._tried_proxies) == 1 and len(remaining) > 1:
                # Old failure penalties can put the strongest proxy last for
                # many requests. Give it one chance if it still hears the knob.
                strongest = max(
                    (p for p in paths if p.scanner.source in free),
                    key=lambda path: path.advertisement.rssi,
                ).scanner
                heard = strongest.discovered_device_timestamps.get(ble_device.address)
                if (
                    strongest.source in remaining
                    and strongest.source != scanner.source
                    and not strongest.connections_in_progress()
                    and heard is not None
                    and monotonic() - heard <= UNLOCK_TIMEOUT
                ):
                    return None
        backend = super()._async_get_backend_for_ble_device(
            manager, scanner, ble_device
        )
        if backend is not None and scanner.connector:
            self._tried_proxies |= {scanner.source}
        return backend

    async def connect(self, **kwargs):
        # Bound only the GATT connection. HA records a failed path on
        # cancellation and scores the available paths again on each retry.
        async with asyncio.timeout(self.attempt_timeout):
            await super().connect(**kwargs)


class WeakSignalProxyClient(ProxyClient):
    """Allow a slower weak-signal connection on non-access sessions while rotating."""

    attempt_timeout = 11


class AccessClient(ProxyClient):
    """Allow three useful attempts with the connector's 250 ms retry delay."""

    attempt_timeout = 3.25


class WeakSignalAccessClient(AccessClient):
    """Allow a slow connection when even the strongest route is weak."""

    # A weak proxy took 6.9 s to connect. Short retries kept interrupting it.
    # The outer access deadline still includes setup, the write and confirmation.
    attempt_timeout = 7


class MultiProxyAccessClient(AccessClient):
    """Share the deadline between two weak proxies, including retry backoff."""

    attempt_timeout = 4.9


class MotorUnconfirmed(HomeAssistantError):
    """The command returned but the knob never reported the motor position."""


class BluetoothSetupError(HomeAssistantError):
    """Bluetooth setup failed before any state-changing write began."""


class EmptyStatusError(HomeAssistantError):
    """The knob acknowledged status without sending any usable fields."""


def poll_interval(entry):
    return entry.options.get("interval", entry.data["interval"])


def domain_refresh_lock(hass):
    return hass.data.setdefault(DOMAIN, {}).setdefault("refresh_lock", asyncio.Lock())


class KnobCoordinator(DataUpdateCoordinator):
    def __init__(self, hass, entry):
        minutes = poll_interval(entry)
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
        self.refresh_lock = domain_refresh_lock(hass)
        self.refresh_timeout = None
        self.pending = set()
        self.idle_lock = None
        self.link_reports = {}
        self.cancel_idle = None
        self.stop_listening = None
        self.events = deque(maxlen=100)
        self.cancel_check = None
        self.cancel_retry = None
        self.cancel_stagger = None
        self.missed_refreshes = 0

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

    async def read_status(self, *, keep_open=False):
        """Yield a slow refresh to a queued lock command, never interrupt a write."""
        previous = self.data
        while True:
            async with self.mutex:
                # A command or another refresh may have obtained a new report
                # while we waited. Never treat the old snapshot as a new read.
                if self.last_update_success and self.data is not previous:
                    return self.data
                grace = REFRESH_GRACE if self.pending else None
                try:
                    async with asyncio.timeout(grace) as self.refresh_timeout:
                        reports, _ = await self.session(keep_open=keep_open)
                        return reports
                except TimeoutError:
                    if not self.refresh_timeout.expired():
                        raise
                    # Rejoin the queue behind the waiting command. Resume
                    # the read if it failed before obtaining a report.
                    previous = self.data
                finally:
                    self.refresh_timeout = None

    def clear_retry(self, *, reset_misses=True):
        if self.cancel_retry:
            self.cancel_retry()
            self.cancel_retry = None
        if reset_misses:
            self.missed_refreshes = 0

    async def _retry_refresh(self, _now=None):
        self.cancel_retry = None
        await self.async_refresh()

    def schedule_retry(self):
        if (
            self.update_interval is None
            or self.update_interval.total_seconds() <= RETRY_REFRESH_SECONDS
        ):
            return
        if self.cancel_retry:
            self.cancel_retry()
        self.cancel_retry = async_call_later(
            self.hass, RETRY_REFRESH_SECONDS, self._retry_refresh
        )

    def clear_stagger(self):
        if self.cancel_stagger:
            self.cancel_stagger()
            self.cancel_stagger = None

    async def _staggered_refresh(self, _now=None):
        self.cancel_stagger = None
        await self.async_refresh()

    def schedule_stagger(self):
        self.clear_stagger()
        if self.update_interval is None:
            return
        entries = sorted(
            (
                entry
                for entry in self.hass.config_entries.async_entries(DOMAIN)
                if entry.disabled_by is None and poll_interval(entry) > 0
            ),
            key=lambda entry: entry.entry_id,
        )
        if len(entries) <= 1 or self.config_entry not in entries:
            return
        index = entries.index(self.config_entry)
        interval_seconds = self.update_interval.total_seconds()
        offset = interval_seconds * (index + 1) / len(entries)
        if 0 < offset < interval_seconds:
            self.cancel_stagger = async_call_later(
                self.hass, offset, self._staggered_refresh
            )

    def apply_options(self):
        minutes = poll_interval(self.config_entry)
        interval = timedelta(minutes=minutes) if minutes else None
        if interval == self.update_interval:
            return
        self.clear_stagger()
        self.clear_retry()
        self.update_interval = interval
        if interval is None:
            self._async_unsub_refresh()
        elif self._listeners:
            self._schedule_refresh()
            self.schedule_stagger()

    async def _async_update_data(self):
        self.clear_stagger()
        previous = self.data
        try:
            if previous is None:
                reports = await self.read_status()
            else:
                async with self.refresh_lock:
                    if self.last_update_success and self.data is not previous:
                        self.clear_retry()
                        return self.data
                    reports = await self.read_status()
        except HomeAssistantError as exc:
            if (
                self.data is not None
                and self.last_update_success
                and self.update_interval is not None
                and self.missed_refreshes == 0
                and isinstance(exc, (BluetoothSetupError, EmptyStatusError))
            ):
                self.missed_refreshes = 1
                self.schedule_retry()
                delay = min(
                    RETRY_REFRESH_SECONDS, int(self.update_interval.total_seconds())
                )
                _LOGGER.warning(
                    "%s: K01 refresh failed (%s); keeping previous state and "
                    "retrying in %ds",
                    self.config_entry.title,
                    exc,
                    delay,
                )
                return self.data
            self.clear_retry(reset_misses=False)
            raise UpdateFailed(str(exc)) from exc
        self.clear_retry()
        return reports

    async def execute(self, operation=None, *, request=None, access=False):
        try:
            if operation is None:
                reports = await self.read_status(keep_open=True)
                result = None
            else:
                async with self.mutex:
                    reports, result = await self.session(
                        operation,
                        request=request,
                        keep_open=request is not None,
                        access=access,
                    )
        except (ServiceValidationError, MotorUnconfirmed):
            raise
        except HomeAssistantError as exc:
            # For access requests the writer knows whether the command
            # could have changed state. Keep unsent requests retryable.
            # Unsent non-access commands also leave lock state unchanged.
            if not access and (
                operation is None or not isinstance(exc, BluetoothSetupError)
            ):
                was_available = self.last_update_success
                self.async_set_update_error(exc)
                if operation is None and was_available:
                    self.schedule_retry()
            raise
        self.clear_stagger()
        self.clear_retry()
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
        # Settings can arrive after command confirmation. The motor can also
        # change while idle, e.g. when the knob relocks on its own.
        updates = dict(status_points(points))
        if not updates:
            return
        self.link_reports.update(updates)
        self.clear_retry()
        self.async_set_updated_data({**self.data, **updates})
        if updates.get("unlocked") is False and self.cancel_check:
            self.cancel_check()
            self.cancel_check = None

    async def close_idle(self, _now=None):
        timer = self.cancel_idle
        async with self.mutex:
            if _now is not None and timer is not self.cancel_idle:
                return
            if lock := self.take_idle():
                await self.disconnect(lock)

    async def session(
        self, operation=None, *, request=None, keep_open=False, access=False
    ):
        address = self.profile.address
        key, target = request or (None, None)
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
                "%s: K01 session using %s connection",
                self.config_entry.title,
                "new" if fresh else "existing",
            )
            if fresh:
                self.link_reports.clear()
                device = bluetooth.async_ble_device_from_address(
                    self.hass, address, connectable=True
                )
                if device is None:
                    raise BluetoothSetupError(
                        "No connectable Bluetooth adapter sees this lock"
                    )
                lock = K01(
                    self.profile,
                    device,
                    event_callback=self.record,
                    timezone=dt.DEFAULT_TIME_ZONE,
                )
                paths = bluetooth.async_scanner_devices_by_address(
                    self.hass, address, connectable=True
                )
                free = available_proxies(paths)
                best = max(
                    (
                        path.advertisement.rssi
                        for path in paths
                        if not path.scanner.connector or path.scanner.source in free
                    ),
                    default=None,
                )
                weak = best is not None and best <= WEAK_SIGNAL_DBM
                if access:
                    lock.client_class = AccessClient
                    if weak:
                        lock.client_class = (
                            MultiProxyAccessClient
                            if len(free) > 1
                            else WeakSignalAccessClient
                        )
                elif len(free) > 1:
                    lock.client_class = WeakSignalProxyClient if weak else ProxyClient
                if access or len(free) > 1:
                    _LOGGER.debug(
                        "%s: strongest signal %s dBm, connect attempt limit %.2fs",
                        self.config_entry.title,
                        best,
                        lock.client_class.attempt_timeout,
                    )
            # Repeated status requests often return battery alone. On a live
            # link an opposite motor/auto-lock report makes a pre-read redundant.
            # The new command still needs its own matching report.
            changing = (
                key in ("unlocked", "auto_lock")
                and key in self.link_reports
                and self.link_reports[key] != target
            )
            read_status = fresh or (not partial and not changing)
            reports = {}
            snapshot = asyncio.Event()
            changed = asyncio.Event()

            def report(points, reports=reports, changed=changed, snapshot=snapshot):
                reports.update(status_points(points))
                changed.set()
                if self.profile.status_fields <= reports.keys() or key in reports:
                    snapshot.set()

            unregister = lock.register_callback(report)
            operation_started = False
            started = asyncio.get_running_loop().time()
            phase = "Bluetooth setup and status request"
            setup_timeout = (
                55
                if getattr(lock, "client_class", None) is WeakSignalProxyClient
                else 40
            )
            try:
                async with asyncio.timeout(setup_timeout):
                    if fresh:
                        await lock.initialize()
                    if read_status:
                        await lock.update()
                        self.firmware = lock.device_version
                phase = "status report"
                if read_status:
                    # After an authenticated status ACK, some knobs send only
                    # battery until a write or motor transition. A pre-read is
                    # useful for skipping no-ops, but isn't write confirmation.
                    wait = PRE_WRITE_WAIT if key is not None else STATUS_TIMEOUT
                    try:
                        await asyncio.wait_for(snapshot.wait(), wait)
                    except TimeoutError:
                        if key is None and not reports:
                            raise EmptyStatusError(
                                "K01 acknowledged the status request but returned "
                                "no usable status. Refresh to try again."
                            ) from None
                        _LOGGER.debug(
                            "%s: incomplete K01 status, received %s",
                            self.config_entry.title,
                            sorted(reports),
                        )
                result = None
                if lock.log_error:
                    raise HomeAssistantError("Invalid K01 report. Check lock state")
                if operation:
                    if not lock.connected:
                        raise BleakError("K01 disconnected before the operation")
                    phase = "operation and confirmation"
                    operation_started = True
                    result = await operation(lock, reports, changed)
                    if lock.log_error:
                        raise HomeAssistantError("Invalid K01 report. Check lock state")
                if keep_open or (operation is None and self.pending):
                    self.link_reports = reports.copy()
                    # A refresh replaces the snapshot, including missing fields.
                    # Writes may defer unrelated settings until the idle period.
                    if key is not None:
                        prior = dict(self.data or {})
                        if fresh or (key == "auto_lock" and result is not False):
                            prior.pop("unlocked", None)
                        reports = {**prior, **reports}
                    self.cancel_idle = async_call_later(
                        self.hass, IDLE_SECONDS, self.close_idle
                    )
                    self.idle_lock = lock
                return reports, result
            except asyncio.CancelledError:
                _LOGGER.info(
                    "%s: K01 cancelled during %s after %.2fs on %s connection",
                    self.config_entry.title,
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
                # The retry connector already exhausted its connection attempts.
                if attempt or (fresh and isinstance(exc, BleakNotFoundError)):
                    raise BluetoothSetupError(
                        f"K01 Bluetooth setup failed ({type(exc).__name__}). "
                        "Close Smart Life and check adapter or proxy range."
                    ) from exc
            finally:
                unregister()
                if self.idle_lock is lock:
                    self.stop_listening = lock.register_callback(self.idle_report)
                if self.idle_lock is not lock:
                    await self.disconnect(lock)

    async def set_value(self, action, value, key, target):
        request = (key, target)
        if request in self.pending:
            raise ServiceValidationError("This K01 command is already in progress")
        deadline = None
        if action == "unlock" or (action == "auto-lock" and not target):
            if (key, not target) in self.pending:
                raise ServiceValidationError("A K01 locking command is in progress")
            deadline = asyncio.get_running_loop().time() + UNLOCK_TIMEOUT
        self.pending.add(request)
        try:
            if (
                key in ("unlocked", "auto_lock")
                and self.refresh_timeout is not None
                and self.refresh_timeout.when() is None
            ):
                # Give an almost-complete read a chance to supply a live link.
                self.refresh_timeout.reschedule(
                    asyncio.get_running_loop().time() + REFRESH_GRACE
                )
            if action != "auto-lock" or not target:
                return await self._write_value(action, value, key, target, deadline)

            # Enabling auto-lock is idempotent. Retry only this operation,
            # checking a new connection for confirmation before another write.
            notification_id = f"{DOMAIN}_auto_lock_{self.config_entry.entry_id}"
            for attempt in range(2):
                try:
                    async with asyncio.timeout(RESTORE_TIMEOUT):
                        await self._write_value(action, value, key, target, deadline)
                except (HomeAssistantError, TimeoutError) as exc:
                    if not attempt:
                        await asyncio.sleep(RESTORE_BACKOFF)
                        continue
                    message = (
                        f"Could not confirm auto-lock on {self.config_entry.title}. "
                        "The door may remain unlocked. Check the knob and re-enable "
                        "auto-lock."
                    )
                    persistent_notification.async_create(
                        self.hass,
                        message,
                        "K01 auto-lock needs attention",
                        notification_id,
                    )
                    raise HomeAssistantError(message) from exc
                persistent_notification.async_dismiss(self.hass, notification_id)
                return
        finally:
            self.pending.remove(request)

    async def _write_value(self, action, value, key, target, deadline):
        description = "Unlock" if action == "unlock" else "Disabling auto-lock"
        attempted = False

        async def wait_for_motor(lock, reports, changed):
            if (
                key != "auto_lock"
                or "unlocked" in reports
                or "unlocked" not in self.profile.status_fields
                or not lock.connected
            ):
                return
            remaining = (
                PRE_WRITE_WAIT
                if deadline is None
                else min(
                    PRE_WRITE_WAIT,
                    deadline - asyncio.get_running_loop().time() - 0.5,
                )
            )
            if remaining <= 0:
                return
            changed.clear()
            try:
                async with asyncio.timeout(remaining):
                    while "unlocked" not in reports:
                        await changed.wait()
                        changed.clear()
            except TimeoutError:
                pass

        async def write(lock, reports, changed):
            nonlocal attempted
            if reports.get(key) == target:
                await wait_for_motor(lock, reports, changed)
                return False
            changed.clear()
            if deadline is not None:
                if (key, not target) in self.pending:
                    raise ServiceValidationError(
                        f"{description} superseded before sending"
                    )
                if asyncio.get_running_loop().time() >= deadline:
                    raise HomeAssistantError(f"{description} expired before sending")
            attempted = True
            sent = False
            if key == "auto_lock":
                reports.pop("unlocked", None)
            try:
                async with asyncio.timeout(WRITE_TIMEOUT):
                    await lock.command(action, value)
                    sent = True
                    while reports.get(key) != target:
                        await changed.wait()
                        changed.clear()
            except TimeoutError as exc:
                if sent and key == "unlocked" and lock.connected:
                    self.async_set_updated_data(
                        {**(self.data or {}), **reports, "unlocked": None}
                    )
                    raise MotorUnconfirmed(
                        "No motor report from this K01. Check the physical lock."
                    ) from exc
                raise
            await wait_for_motor(lock, reports, changed)
            return True

        try:
            async with asyncio.timeout_at(deadline):
                await self.execute(
                    write, request=(key, target), access=deadline is not None
                )
        except (Exception, asyncio.CancelledError) as exc:
            if deadline is None or isinstance(exc, MotorUnconfirmed):
                raise
            if not attempted:
                _LOGGER.info("%s: %s not sent", self.config_entry.title, description)
                if isinstance(exc, TimeoutError):
                    raise HomeAssistantError(
                        f"{description} expired before sending"
                    ) from exc
                raise
            # A lost acknowledgement can leave the door in passage mode.
            # Recover only after a possible write, outside the expired deadline
            # and the session mutex. Never replay an unlock or a disable.
            if action == "auto-lock":
                self.async_set_updated_data(
                    {**(self.data or {}), "auto_lock": None, "unlocked": None}
                )
                if (key, True) not in self.pending:
                    await self.set_value("auto-lock", "on", key, True)
                if isinstance(exc, asyncio.CancelledError):
                    raise
                raise HomeAssistantError(
                    "Disabling auto-lock was unconfirmed. Check auto-lock before retrying."
                ) from exc
            error = HomeAssistantError("Unlock unconfirmed. Check lock before retrying")
            self.async_set_update_error(error)
            if isinstance(exc, TimeoutError):
                raise error from exc
            raise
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
        self.clear_stagger()
        self.clear_retry()
        await self.close_idle()
        await super().async_shutdown()
