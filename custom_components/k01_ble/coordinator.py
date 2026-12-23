"""Short, serialized sessions using Home Assistant's connectable BLE devices."""

import asyncio
import logging
from collections import deque
from contextvars import ContextVar
from dataclasses import dataclass, field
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
ACCESS_CONFIRM_TIMEOUT = 6
WEAK_SIGNAL_DBM = -80
FRESH_ADV_SECONDS = 60
FAILED_PROXY_COOLDOWN = 20
IDLE_SECONDS = 12
WRITE_TIMEOUT = 15
STATUS_TIMEOUT = 10
PRE_WRITE_WAIT = 0.4
RESTORE_TIMEOUT = 30
RESTORE_BACKOFF = 2
REFRESH_GRACE = 0.5
RETRY_REFRESH_SECONDS = 90
SLOW_DISCONNECT_SECONDS = 3.0
ACCESS_REQUESTS = frozenset({("unlocked", True), ("auto_lock", False)})
LOCKING_REQUESTS = frozenset({("unlocked", False), ("auto_lock", True)})


@dataclass
class SessionTrace:
    """Per-session routing context and phase-timing telemetry."""

    title: str
    kind: str
    access: bool = False
    deadline: float | None = None
    avoid_proxies: frozenset[str] = frozenset()
    started: float = field(default_factory=monotonic)
    queue_wait: float = 0.0
    reused: bool = False
    proxy_name: str | None = None
    proxy_source: str | None = None
    proxy_rssi: int | None = None
    attempts: int = 0
    failed_proxies: set[str] = field(default_factory=set)
    opened_proxy: str | None = None
    phases: list[str] = field(default_factory=list)

    def on_phase(self, event: str, **details: object) -> None:
        elapsed = monotonic() - self.started
        duration = details.get("duration")
        if event == "gatt_open":
            self.phases.append(f"gatt={duration:.2f}s")
            _LOGGER.debug(
                "%s: K01 phase gatt_open +%.2fs (%.2fs, channel=%s, proxy=%s)",
                self.title,
                elapsed,
                duration,
                details.get("channel"),
                self.proxy_name or self.proxy_source or "local",
            )
        elif event == "notify":
            self.phases.append(f"notify={duration:.2f}s")
            _LOGGER.debug(
                "%s: K01 phase notify +%.2fs (%.2fs)",
                self.title,
                elapsed,
                duration,
            )
        elif event == "device_info":
            self.phases.append(f"info={duration:.2f}s")
            _LOGGER.debug(
                "%s: K01 phase device_info +%.2fs (%.2fs, ok=%s, fw=%s)",
                self.title,
                elapsed,
                duration,
                details.get("ok"),
                details.get("fw"),
            )
        elif event == "pair":
            self.phases.append(f"pair={duration:.2f}s")
            _LOGGER.debug(
                "%s: K01 phase pair +%.2fs (%.2fs, ok=%s)",
                self.title,
                elapsed,
                duration,
                details.get("ok"),
            )
        elif event == "tx":
            self.phases.append(f"tx@{elapsed:.2f}s")
            _LOGGER.debug(
                "%s: K01 phase tx +%.2fs (%s seq=%s packets=%s)",
                self.title,
                elapsed,
                details.get("code"),
                details.get("seq"),
                details.get("packets"),
            )
        elif event == "ack":
            self.phases.append(f"ack={duration:.2f}s")
            _LOGGER.debug(
                "%s: K01 phase ack +%.2fs (%.2fs, %s seq=%s ok=%s)",
                self.title,
                elapsed,
                duration,
                details.get("code"),
                details.get("seq"),
                details.get("ok"),
            )
        elif event == "disconnected":
            expected = details.get("expected")
            self.phases.append(f"disc({'exp' if expected else 'unexp'}@{elapsed:.2f}s)")
            _LOGGER.debug(
                "%s: K01 phase disconnected +%.2fs (expected=%s, proxy=%s)",
                self.title,
                elapsed,
                expected,
                self.proxy_name or self.proxy_source or "local",
            )

    def mark(self, label: str, detail: str | None = None) -> None:
        elapsed = monotonic() - self.started
        self.phases.append(label if detail is None else f"{label}={detail}")
        _LOGGER.debug(
            "%s: K01 phase %s +%.2fs%s",
            self.title,
            label,
            elapsed,
            "" if detail is None else f" ({detail})",
        )

    def summary(self) -> str:
        parts = [f"kind={self.kind}", "reused" if self.reused else "fresh"]
        if self.queue_wait >= 0.01:
            parts.append(f"queue={self.queue_wait:.2f}s")
        if self.proxy_name or self.proxy_source:
            proxy = self.proxy_name or self.proxy_source
            if self.proxy_rssi is not None:
                proxy = f"{proxy}({self.proxy_rssi}dBm)"
            parts.append(f"proxy={proxy}")
        if self.attempts:
            parts.append(f"attempts={self.attempts}")
        if self.phases:
            parts.append(" ".join(self.phases))
        return " ".join(parts)


_SESSION_TRACE: ContextVar[SessionTrace | None] = ContextVar(
    "k01_session_trace", default=None
)


def _format_routes(paths, address, free, limit=6):
    """Format top connectable candidate proxies/adapters for debug logs."""
    now = monotonic()
    ranked = sorted(
        paths,
        key=lambda path: path.advertisement.rssi,
        reverse=True,
    )
    items = []
    for path in ranked[:limit]:
        scanner = path.scanner
        name = getattr(scanner, "name", None) or scanner.source
        meta = []
        if scanner.connector:
            if scanner.source not in free:
                meta.append("busy")
            get_alloc = getattr(scanner, "get_allocations", None)
            alloc = get_alloc() if callable(get_alloc) else None
            if alloc and alloc.slots:
                meta.append(f"{alloc.free}/{alloc.slots}")
        get_failures = getattr(scanner, "connection_failures", None)
        if callable(get_failures):
            failures = get_failures(address)
            if failures:
                meta.append(f"f={failures}")
        timestamps = getattr(scanner, "discovered_device_timestamps", None)
        if isinstance(timestamps, dict):
            heard = timestamps.get(address)
            if heard is not None:
                meta.append(f"{max(0.0, now - heard):.1f}s")
        suffix = f"({','.join(meta)})" if meta else ""
        items.append(f"{name}:{path.advertisement.rssi}{suffix}")
    return ", ".join(items)


def _is_fresh(scanner, address, now):
    """Return True if the scanner heard this lock recently (or lacks timestamps)."""
    timestamps = getattr(scanner, "discovered_device_timestamps", None)
    if not isinstance(timestamps, dict):
        return True
    heard = timestamps.get(address)
    return heard is not None and (now - heard) <= FRESH_ADV_SECONDS


def available_proxies(paths):
    """Return proxy sources with a free connection slot, excluding local adapters."""
    return {
        path.scanner.source
        for path in paths
        if path.scanner.connector and path.scanner.connector.can_connect()
    }


def fresh_proxies(paths, address, free, now=None):
    """Return free proxies that heard the lock within FRESH_ADV_SECONDS."""
    if now is None:
        now = monotonic()
    return {
        path.scanner.source
        for path in paths
        if path.scanner.source in free and _is_fresh(path.scanner, address, now)
    }


class ProxyClient(BleakClientWithServiceCache):
    """Keep HA's first choice, then try other available proxies before repeating."""

    # Leave room for four connection attempts during a status request.
    attempt_timeout = 8
    weak_attempt_timeout = 11
    _tried_proxies = frozenset()
    _avoid_proxies = None
    _attempt_timeout_cm = None
    _attempt_started = 0.0
    _attempt_limit = 0.0
    _selected_proxy = None

    def _async_get_backend_for_ble_device(self, manager, scanner, ble_device):
        """Let HA try fresh, non-avoided free proxies before stale or repeated ones."""
        # habluetooth asks its client about each candidate in score order.
        # A new client is created per connection, so this preference applies
        # only to retries within one request. Keep HA's own slot checks.
        trace = _SESSION_TRACE.get()
        if self._avoid_proxies is None:
            self._avoid_proxies = (
                trace.avoid_proxies if trace is not None else frozenset()
            )
        pick = "ha_score"
        paths = None
        free = None
        active_proxy_count = None
        if scanner.connector:
            paths = manager.async_scanner_devices_by_address(ble_device.address, True)
            free = available_proxies(paths)
            now = monotonic()
            excluded = self._tried_proxies | self._avoid_proxies
            remaining = free - excluded
            if not remaining:
                if self._avoid_proxies and not self._tried_proxies:
                    pick = "avoid_fallback"
                elif self._tried_proxies or self._avoid_proxies:
                    pick = "wrap_around"
                self._tried_proxies = frozenset()
                self._avoid_proxies = frozenset()
                remaining = free
            elif scanner.source not in remaining:
                return None
            fresh_remaining = fresh_proxies(paths, ble_device.address, remaining, now)
            if fresh_remaining and scanner.source not in fresh_remaining:
                return None
            pool = fresh_remaining or remaining
            active_proxy_count = len(
                fresh_proxies(paths, ble_device.address, free, now) or free
            )
            if len(self._tried_proxies) == 1 and len(pool) > 1:
                # Old failure penalties can put the strongest proxy last for
                # many requests. Give it one chance if it still hears the knob.
                eligible = free - self._avoid_proxies
                if fresh_remaining:
                    eligible = fresh_proxies(paths, ble_device.address, eligible, now)
                strongest = max(
                    (p for p in paths if p.scanner.source in eligible),
                    key=lambda path: path.advertisement.rssi,
                ).scanner
                heard = strongest.discovered_device_timestamps.get(ble_device.address)
                if (
                    strongest.source in pool
                    and strongest.source != scanner.source
                    and not strongest.connections_in_progress()
                    and heard is not None
                    and now - heard <= UNLOCK_TIMEOUT
                ):
                    return None
                if (
                    strongest.source == scanner.source
                    and heard is not None
                    and now - heard <= UNLOCK_TIMEOUT
                ):
                    pick = "strongest_rescue"
            elif self._avoid_proxies and not self._tried_proxies and pick == "ha_score":
                pick = "avoid_redirect"
        else:
            paths = manager.async_scanner_devices_by_address(ble_device.address, True)
            free = available_proxies(paths)
            now = monotonic()
            if not _is_fresh(scanner, ble_device.address, now) and fresh_proxies(
                paths, ble_device.address, free, now
            ):
                return None
        backend = super()._async_get_backend_for_ble_device(
            manager, scanner, ble_device
        )
        if backend is not None:
            if scanner.connector:
                self._tried_proxies |= {scanner.source}
            if paths is None:
                paths = manager.async_scanner_devices_by_address(
                    ble_device.address, True
                )
            matched = next(
                (p for p in paths if p.scanner.source == scanner.source),
                None,
            )
            rssi = matched.advertisement.rssi if matched is not None else None
            timestamps = getattr(scanner, "discovered_device_timestamps", None)
            heard = (
                timestamps.get(ble_device.address)
                if isinstance(timestamps, dict)
                else None
            )
            adv_age = None if heard is None else max(0.0, monotonic() - heard)
            get_failures = getattr(scanner, "connection_failures", None)
            failures = (
                get_failures(ble_device.address) if callable(get_failures) else None
            )
            get_in_progress = getattr(scanner, "connections_in_progress", None)
            in_progress = get_in_progress() if callable(get_in_progress) else None
            get_alloc = getattr(scanner, "get_allocations", None)
            alloc = get_alloc() if callable(get_alloc) else None
            slots = f"{alloc.free}/{alloc.slots}" if alloc and alloc.slots else None
            boosted = False
            can_boost = (
                not trace.access
                or active_proxy_count is None
                or active_proxy_count <= 2
            ) if trace is not None else False
            if (
                self._attempt_timeout_cm is not None
                and can_boost
                and rssi is not None
                and rssi <= WEAK_SIGNAL_DBM
                and self.weak_attempt_timeout > self.attempt_timeout
            ):
                new_limit = self.weak_attempt_timeout
                if trace.deadline is not None:
                    new_limit = min(
                        new_limit,
                        max(0.0, trace.deadline - self._attempt_started),
                    )
                if new_limit > self._attempt_limit:
                    self._attempt_limit = new_limit
                    self._attempt_timeout_cm.reschedule(
                        self._attempt_started + new_limit
                    )
                    boosted = True
            self._selected_proxy = {
                "name": getattr(scanner, "name", None) or scanner.source,
                "source": scanner.source,
                "rssi": rssi,
                "adv_age": adv_age,
                "failures": failures,
                "in_progress": in_progress,
                "slots": slots,
                "pick": pick,
                "boosted": boosted,
            }
            if trace is not None:
                trace.proxy_name = self._selected_proxy["name"]
                trace.proxy_source = scanner.source
                trace.proxy_rssi = rssi
        return backend

    async def connect(self, **kwargs):
        # Bound only the GATT connection. HA records a failed path on
        # cancellation and scores the available paths again on each retry.
        loop = asyncio.get_running_loop()
        started = loop.time()
        trace = _SESSION_TRACE.get()
        limit = self.attempt_timeout
        if trace is not None and trace.deadline is not None:
            remaining = trace.deadline - started
            if remaining <= 0:
                raise TimeoutError()
            limit = min(limit, remaining)
        self._attempt_started = started
        self._attempt_limit = limit
        self._selected_proxy = None
        outcome = "opened"
        try:
            async with asyncio.timeout(limit) as attempt_cm:
                self._attempt_timeout_cm = attempt_cm
                await super().connect(**kwargs)
        except TimeoutError:
            outcome = "timeout"
            raise
        except asyncio.CancelledError:
            outcome = "cancelled"
            raise
        except Exception as exc:
            outcome = f"error({type(exc).__name__})"
            raise
        finally:
            self._attempt_timeout_cm = None
            elapsed = loop.time() - started
            selected = self._selected_proxy or {}
            source = selected.get("source")
            if trace is not None:
                trace.attempts += 1
                attempt_no = trace.attempts
                title = trace.title
                if source:
                    if outcome == "opened":
                        trace.opened_proxy = source
                        trace.failed_proxies.discard(source)
                    else:
                        trace.failed_proxies.add(source)
            else:
                attempt_no = len(self._tried_proxies)
                title = getattr(self, "address", "K01")
            if _LOGGER.isEnabledFor(logging.DEBUG):
                proxy = selected.get("name") or source or "unknown"
                proxy_label = (
                    f"{proxy} ({source})" if source and source not in proxy else proxy
                )
                boost = (
                    f", boosted from {self.attempt_timeout:.2f}s"
                    if selected.get("boosted")
                    else ""
                )
                details = []
                if selected.get("rssi") is not None:
                    details.append(f"rssi={selected['rssi']}dBm")
                if selected.get("adv_age") is not None:
                    details.append(f"adv_age={selected['adv_age']:.1f}s")
                if selected.get("failures") is not None:
                    details.append(f"failures={selected['failures']}")
                if selected.get("slots") is not None:
                    details.append(f"slots={selected['slots']}")
                if selected.get("in_progress") is not None:
                    details.append(f"in_progress={selected['in_progress']}")
                if selected.get("pick"):
                    details.append(f"pick={selected['pick']}")
                _LOGGER.debug(
                    "%s: K01 connect #%d %s in %.2fs (limit %.2fs%s) via %s%s",
                    title,
                    attempt_no,
                    outcome,
                    elapsed,
                    self._attempt_limit,
                    boost,
                    proxy_label,
                    f" {' '.join(details)}" if details else "",
                )


class WeakSignalProxyClient(ProxyClient):
    """Allow a slower weak-signal connection on non-access sessions while rotating."""

    attempt_timeout = 11
    weak_attempt_timeout = 11


class AccessClient(ProxyClient):
    """Allow three useful attempts with the connector's 250 ms retry delay."""

    attempt_timeout = 3.25
    weak_attempt_timeout = 4.9


class WeakSignalAccessClient(AccessClient):
    """Allow a slow connection when even the strongest route is weak."""

    # A weak proxy took 6.9 s to connect. Short retries kept interrupting it.
    # The access deadline still bounds setup and transmission.
    attempt_timeout = 7
    weak_attempt_timeout = 7


class MultiProxyAccessClient(AccessClient):
    """Share the deadline between two weak proxies, including retry backoff."""

    attempt_timeout = 4.9
    weak_attempt_timeout = 4.9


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
        self.recent_proxy_failures: dict[str, float] = {}

    def _active_cooldown_proxies(self):
        now = monotonic()
        expired = [
            source
            for source, failed_at in self.recent_proxy_failures.items()
            if now - failed_at >= FAILED_PROXY_COOLDOWN
        ]
        for source in expired:
            self.recent_proxy_failures.pop(source, None)
        return frozenset(self.recent_proxy_failures)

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

    async def execute(
        self,
        operation=None,
        *,
        request=None,
        access=False,
        deadline=None,
        avoid_proxies=frozenset(),
        trace=None,
    ):
        try:
            if operation is None:
                reports = await self.read_status(keep_open=True)
                result = None
            else:
                loop = asyncio.get_running_loop()
                queue_started = loop.time()
                acquired = False
                try:
                    if deadline is not None:
                        async with asyncio.timeout_at(deadline):
                            await self.mutex.acquire()
                            acquired = True
                    else:
                        await self.mutex.acquire()
                        acquired = True
                    if trace is not None:
                        trace.queue_wait = loop.time() - queue_started
                    if deadline is not None and loop.time() >= deadline:
                        raise TimeoutError()
                    reports, result = await self.session(
                        operation,
                        request=request,
                        keep_open=request is not None,
                        access=access,
                        deadline=deadline,
                        avoid_proxies=avoid_proxies,
                        trace=trace,
                    )
                finally:
                    if acquired:
                        self.mutex.release()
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
        started = monotonic()
        proxy = getattr(lock, "proxy_name", None) or getattr(
            lock, "proxy_source", None
        )
        suffix = f" via {proxy}" if proxy else ""
        try:
            async with asyncio.timeout(10):
                await lock.stop()
        except (TimeoutError, BleakError) as exc:
            _LOGGER.warning(
                "%s: K01 disconnect did not complete after %.2fs (%s)%s",
                self.config_entry.title,
                monotonic() - started,
                type(exc).__name__,
                suffix,
            )
            return
        elapsed = monotonic() - started
        if elapsed >= SLOW_DISCONNECT_SECONDS:
            _LOGGER.warning(
                "%s: K01 disconnect slow (%.2fs)%s",
                self.config_entry.title,
                elapsed,
                suffix,
            )
        else:
            _LOGGER.debug(
                "%s: K01 disconnect completed in %.2fs%s",
                self.config_entry.title,
                elapsed,
                suffix,
            )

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
        self,
        operation=None,
        *,
        request=None,
        keep_open=False,
        access=False,
        deadline=None,
        avoid_proxies=frozenset(),
        trace=None,
    ):
        address = self.profile.address
        key, target = request or (None, None)
        partial = "unlocked" not in self.profile.status_fields
        effective_avoid = avoid_proxies | self._active_cooldown_proxies()
        if trace is None:
            kind = (
                "refresh"
                if operation is None
                else (f"{key}={target}" if key is not None else "operation")
            )
            trace = SessionTrace(
                self.config_entry.title,
                kind,
                access=access,
                deadline=deadline,
                avoid_proxies=effective_avoid,
            )
        else:
            trace.access = access
            trace.deadline = deadline
            trace.avoid_proxies = effective_avoid
        loop = asyncio.get_running_loop()
        for attempt in range(2):
            if deadline is not None and loop.time() >= deadline:
                raise TimeoutError()
            lock = self.take_idle()
            # A second status request on V1.7 only returns battery reports.
            # Reconnect for refreshes, reuse a live session for writes.
            if lock is not None and (
                not lock.connected or (key is None and (operation or partial))
            ):
                await self.disconnect(lock)
                lock = None
            fresh = lock is None
            trace.reused = not fresh
            device = None
            if fresh:
                trace.proxy_name = None
                trace.proxy_source = None
                trace.proxy_rssi = None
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
                now = monotonic()
                fresh_free = fresh_proxies(paths, address, free, now)
                active_proxies = fresh_free or free
                usable_paths = [
                    path
                    for path in paths
                    if (
                        not path.scanner.connector
                        or path.scanner.source in active_proxies
                    )
                ]
                fresh_usable = [
                    path
                    for path in usable_paths
                    if _is_fresh(path.scanner, address, now)
                ]
                best = max(
                    (path.advertisement.rssi for path in (fresh_usable or usable_paths)),
                    default=None,
                )
                weak = best is not None and best <= WEAK_SIGNAL_DBM
                if access:
                    lock.client_class = AccessClient
                    if weak:
                        if len(active_proxies) == 2:
                            lock.client_class = MultiProxyAccessClient
                        elif len(active_proxies) < 2:
                            lock.client_class = WeakSignalAccessClient
                elif len(free) > 1:
                    lock.client_class = WeakSignalProxyClient if weak else ProxyClient
                if _LOGGER.isEnabledFor(logging.DEBUG):
                    routes = _format_routes(paths, address, free) if paths else "none"
                    limit = getattr(
                        getattr(lock, "client_class", None), "attempt_timeout", None
                    )
                    limit_text = f"{limit:.2f}s" if limit is not None else "default"
                    avoid_text = (
                        f", avoid={sorted(effective_avoid)}"
                        if effective_avoid
                        else ""
                    )
                    _LOGGER.debug(
                        "%s: K01 session (%s, new, strongest %s dBm, limit %s, free=%d, fresh=%d%s, routes=[%s])",
                        self.config_entry.title,
                        trace.kind,
                        best,
                        limit_text,
                        len(free),
                        len(fresh_free),
                        avoid_text,
                        routes,
                    )
            else:
                trace.proxy_name = getattr(lock, "proxy_name", None)
                trace.proxy_source = getattr(lock, "proxy_source", None)
                trace.proxy_rssi = getattr(lock, "proxy_rssi", None)
                _LOGGER.debug(
                    "%s: K01 session (%s, existing via %s)",
                    self.config_entry.title,
                    trace.kind,
                    trace.proxy_name or trace.proxy_source or "unknown",
                )
            lock._phase_callback = trace.on_phase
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
            started = loop.time()
            phase = "Bluetooth setup and status request"
            setup_timeout = (
                55
                if getattr(lock, "client_class", None) is WeakSignalProxyClient
                else 40
            )
            setup_deadline = (
                min(started + setup_timeout, deadline)
                if deadline is not None
                else started + setup_timeout
            )
            trace_token = _SESSION_TRACE.set(trace)
            try:
                async with asyncio.timeout_at(setup_deadline):
                    if fresh:
                        await lock.initialize()
                    if read_status:
                        await lock.update()
                        self.firmware = lock.device_version
                if fresh and trace.proxy_source is None:
                    details = getattr(device, "details", None)
                    if isinstance(details, dict) and details.get("source"):
                        trace.proxy_source = details["source"]
                if trace.proxy_name or trace.proxy_source:
                    lock.proxy_name = trace.proxy_name
                    lock.proxy_source = trace.proxy_source
                    lock.proxy_rssi = trace.proxy_rssi
                if deadline is not None and loop.time() >= deadline:
                    raise TimeoutError()
                phase = "status report"
                if read_status:
                    # After an authenticated status ACK, some knobs send only
                    # battery until a write or motor transition. A pre-read is
                    # useful for skipping no-ops, but isn't write confirmation.
                    wait = (
                        STATUS_TIMEOUT
                        if key is None
                        else (
                            PRE_WRITE_WAIT
                            if deadline is None
                            else min(
                                PRE_WRITE_WAIT,
                                max(0.0, deadline - loop.time() - 0.25),
                            )
                        )
                    )
                    if not snapshot.is_set() and wait > 0:
                        try:
                            await asyncio.wait_for(snapshot.wait(), wait)
                        except TimeoutError:
                            pass
                    if snapshot.is_set():
                        trace.mark("status_dp", ",".join(sorted(reports)))
                    elif key is None and not reports:
                        raise EmptyStatusError(
                            "K01 acknowledged the status request but returned "
                            "no usable status. Refresh to try again."
                        )
                    else:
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
                _LOGGER.debug(
                    "%s: K01 session ok in %.2fs (%s)",
                    self.config_entry.title,
                    loop.time() - started,
                    trace.summary(),
                )
                return reports, result
            except asyncio.CancelledError:
                _LOGGER.info(
                    "%s: K01 cancelled during %s after %.2fs on %s connection (%s)",
                    self.config_entry.title,
                    phase,
                    loop.time() - started,
                    "new" if fresh else "reused",
                    trace.summary(),
                )
                raise
            except (BleakError, TuyaBLEError, TimeoutError, ValueError) as exc:
                err_text = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
                _LOGGER.debug(
                    "%s: K01 session error during %s after %.2fs (%s; %s)",
                    self.config_entry.title,
                    phase,
                    loop.time() - started,
                    err_text,
                    trace.summary(),
                )
                if operation_started:
                    if deadline is not None and isinstance(exc, TimeoutError):
                        raise
                    raise HomeAssistantError(
                        "K01 operation unconfirmed. Refresh before retrying"
                    ) from exc
                if deadline is not None and loop.time() >= deadline:
                    raise TimeoutError() from exc
                # The retry connector already exhausted its connection attempts.
                if attempt or (fresh and isinstance(exc, BleakNotFoundError)):
                    raise BluetoothSetupError(
                        f"K01 Bluetooth setup failed ({type(exc).__name__}). "
                        "Close Smart Life and check adapter or proxy range."
                    ) from exc
            finally:
                _SESSION_TRACE.reset(trace_token)
                now = monotonic()
                for failed_source in trace.failed_proxies:
                    self.recent_proxy_failures[failed_source] = now
                if trace.opened_proxy:
                    self.recent_proxy_failures.pop(trace.opened_proxy, None)
                if trace.proxy_name or trace.proxy_source:
                    lock.proxy_name = trace.proxy_name
                    lock.proxy_source = trace.proxy_source
                    lock.proxy_rssi = trace.proxy_rssi
                unregister()
                if self.idle_lock is lock:
                    lock._phase_callback = None
                    self.stop_listening = lock.register_callback(self.idle_report)
                if self.idle_lock is not lock:
                    await self.disconnect(lock)
                    lock._phase_callback = None

    async def set_value(
        self, action, value, key, target, *, avoid_proxies=frozenset()
    ):
        request = (key, target)
        if request in self.pending:
            raise ServiceValidationError("This K01 command is already in progress")
        deadline = None
        if request in ACCESS_REQUESTS:
            if self.pending & ACCESS_REQUESTS:
                raise ServiceValidationError(
                    "A K01 access command is already in progress"
                )
            if self.pending & LOCKING_REQUESTS:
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
                return await self._write_value(
                    action,
                    value,
                    key,
                    target,
                    deadline,
                    avoid_proxies=avoid_proxies,
                )

            # Enabling auto-lock is idempotent. Retry only this operation,
            # checking a new connection for confirmation before another write.
            notification_id = f"{DOMAIN}_auto_lock_{self.config_entry.entry_id}"
            for attempt in range(2):
                try:
                    async with asyncio.timeout(RESTORE_TIMEOUT):
                        await self._write_value(
                            action,
                            value,
                            key,
                            target,
                            deadline,
                            avoid_proxies=avoid_proxies if not attempt else frozenset(),
                        )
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

    async def _write_value(
        self,
        action,
        value,
        key,
        target,
        deadline,
        *,
        avoid_proxies=frozenset(),
    ):
        description = "Unlock" if action == "unlock" else "Disabling auto-lock"
        action_label = action if value is None else f"{action}={value}"
        attempted = False
        trace = SessionTrace(
            self.config_entry.title,
            action_label,
            access=deadline is not None,
            deadline=deadline,
            avoid_proxies=avoid_proxies,
        )

        async def wait_for_motor(lock, reports, changed, limit=None):
            if (
                key != "auto_lock"
                or "unlocked" in reports
                or "unlocked" not in self.profile.status_fields
                or not lock.connected
            ):
                return
            if limit is None:
                remaining = (
                    PRE_WRITE_WAIT
                    if deadline is None
                    else min(
                        PRE_WRITE_WAIT,
                        deadline - asyncio.get_running_loop().time() - 0.5,
                    )
                )
            else:
                remaining = min(PRE_WRITE_WAIT, limit)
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
            if "unlocked" in reports:
                trace.mark("motor_dp", f"unlocked={reports['unlocked']}")

        async def write(lock, reports, changed):
            nonlocal attempted
            if reports.get(key) == target:
                trace.mark("noop", f"{key}={target}")
                await wait_for_motor(lock, reports, changed)
                return False
            changed.clear()
            loop = asyncio.get_running_loop()
            if deadline is not None:
                if self.pending & LOCKING_REQUESTS:
                    raise ServiceValidationError(
                        f"{description} superseded before sending"
                    )
                if loop.time() >= deadline:
                    raise HomeAssistantError(f"{description} expired before sending")
            confirm_timeout = (
                min(WRITE_TIMEOUT, ACCESS_CONFIRM_TIMEOUT, UNLOCK_TIMEOUT)
                if deadline is not None
                else WRITE_TIMEOUT
            )
            confirm_cm = (
                asyncio.timeout_at(deadline)
                if deadline is not None
                else asyncio.timeout(WRITE_TIMEOUT)
            )
            tx_started = None

            def on_send():
                nonlocal attempted, tx_started
                now = loop.time()
                if deadline is not None:
                    if self.pending & LOCKING_REQUESTS:
                        raise ServiceValidationError(
                            f"{description} superseded before sending"
                        )
                    if now >= deadline:
                        raise TimeoutError()
                attempted = True
                tx_started = monotonic()
                if key == "auto_lock":
                    reports.pop("unlocked", None)
                if deadline is not None:
                    confirm_cm.reschedule(now + confirm_timeout)
                trace.mark(
                    "send",
                    f"{action_label} grace={confirm_timeout:.2f}s"
                    if deadline is not None
                    else action_label,
                )

            sent = False
            try:
                async with confirm_cm:
                    if deadline is not None and hasattr(lock, "access_send"):
                        with lock.access_send(deadline, on_send):
                            await lock.command(action, value)
                    else:
                        on_send()
                        await lock.command(action, value)
                    sent = True
                    while reports.get(key) != target:
                        await changed.wait()
                        changed.clear()
            except BleakError as exc:
                if not attempted:
                    raise BluetoothSetupError(
                        "K01 disconnected before sending"
                    ) from exc
                raise
            except TimeoutError as exc:
                if sent and key == "unlocked" and lock.connected:
                    self.async_set_updated_data(
                        {**(self.data or {}), **reports, "unlocked": None}
                    )
                    raise MotorUnconfirmed(
                        "No motor report from this K01. Check the physical lock."
                    ) from exc
                raise
            if tx_started is not None:
                trace.mark(
                    "write_dp",
                    f"{key}={target} in {monotonic() - tx_started:.2f}s",
                )
            confirm_when = confirm_cm.when()
            motor_limit = (
                None if confirm_when is None else confirm_when - loop.time()
            )
            await wait_for_motor(lock, reports, changed, limit=motor_limit)
            return True

        try:
            await self.execute(
                write,
                request=(key, target),
                access=deadline is not None,
                deadline=deadline,
                avoid_proxies=avoid_proxies,
                trace=trace,
            )
        except (Exception, asyncio.CancelledError) as exc:
            if deadline is None or isinstance(exc, MotorUnconfirmed):
                raise
            if not attempted:
                _LOGGER.info(
                    "%s: %s not sent (%s)",
                    self.config_entry.title,
                    description,
                    trace.summary(),
                )
                if isinstance(exc, TimeoutError):
                    raise HomeAssistantError(
                        f"{description} expired before sending"
                    ) from exc
                raise
            # A lost acknowledgement can leave the door in passage mode.
            # Recover only after a possible write, outside the expired deadline
            # and the session mutex. Never replay an unlock or a disable.
            err_text = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
            _LOGGER.warning(
                "%s: %s unconfirmed (%s; %s)",
                self.config_entry.title,
                description,
                err_text,
                trace.summary(),
            )
            if action == "auto-lock":
                self.async_set_updated_data(
                    {**(self.data or {}), "auto_lock": None, "unlocked": None}
                )
                avoid = (
                    frozenset({trace.proxy_source})
                    if trace.proxy_source
                    else frozenset()
                )
                if (key, True) not in self.pending:
                    await self.set_value(
                        "auto-lock", "on", key, True, avoid_proxies=avoid
                    )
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
