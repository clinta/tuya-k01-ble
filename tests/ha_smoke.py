"""Exercise the custom integration in an isolated Home Assistant Core instance."""

import asyncio
import base64
import json
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import ClassVar
from unittest.mock import patch

from homeassistant import bootstrap, config_entries, loader
from homeassistant.components import bluetooth
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr

DOMAIN = "k01_ble"
PROFILE = {
    "address": "AA:BB:CC:DD:EE:FF",
    "device_id": "a" * 16,
    "local_key": "b" * 16,
    "uuid": "c" * 16,
    "product_id": "jy0o3mwz",
    "category": "jtmspro",
    "ble_unlock_check": base64.b64encode(bytes(19)).decode(),
}
proxy = object()


class FakeKnob:
    log_error = None
    device_version = "2.0"
    state: ClassVar[dict] = {
        8: 99,
        31: 1,
        32: True,
        33: True,
        36: 5,
        47: False,
        76: False,
    }
    writes: ClassVar[list] = []
    active = 0
    connected = True

    def __init__(self, profile, device, **kwargs):
        assert device is proxy
        self.record = kwargs["event_callback"]

    def register_callback(self, callback):
        assert getattr(self, "report", None) is None
        self.report = callback
        return lambda: setattr(self, "report", None)

    async def initialize(self):
        assert FakeKnob.active == 0
        FakeKnob.active += 1

    async def update(self):
        self.report([SimpleNamespace(id=k, value=v) for k, v in self.state.items()])
        self.record(1800000000, 12, 0, "device")

    async def command(self, action, value):
        self.writes.append(action)
        dp, setting = {
            "lock": (47, False),
            "unlock": (47, True),
            "delay": (36, value),
            "volume": (31, int(value == "normal")),
            "auto-lock": (33, value == "on"),
            "dnd": (76, value == "on"),
        }[action]
        self.state[dp] = setting
        await self.update()

    async def fingerprints(self):
        return {0: (1, True), 1: (2, True)}

    async def schedule(self, member, start, end, slots):
        self.writes.append((member, start, end))

    async def enroll(self, member, before, progress):
        progress(0, 6, 0)
        self.writes.append(("enroll", member))
        return 2

    async def revoke(self, member, slot, before):
        self.writes.append(("revoke", member, slot))

    async def stop(self):
        FakeKnob.active -= 1


async def main():
    with TemporaryDirectory() as tmp:
        Path(tmp, "custom_components").symlink_to(Path("custom_components").resolve())
        hass = HomeAssistant(tmp)
        hass.config.skip_pip = True
        loader.async_setup(hass)
        hass.config_entries = config_entries.ConfigEntries(hass, {})
        await loader.async_get_custom_components(hass)
        await bootstrap.async_load_base_functionality(hass)
        hass.config.components.update({"bluetooth_adapters", "bluetooth"})
        with (
            patch.object(
                bluetooth, "async_ble_device_from_address", return_value=proxy
            ) as lookup,
            patch.object(
                bluetooth, "async_scanner_devices_by_address", return_value=[]
            ) as paths,
            patch("custom_components.k01_ble.coordinator.K01", FakeKnob),
        ):
            flow = hass.config_entries.flow
            form = await flow.async_init(DOMAIN, context={"source": "user"})
            assert form["type"] == "menu"
            form = await flow.async_configure(
                form["flow_id"], {"next_step_id": "manual"}
            )
            data = {"name": "Desk", **PROFILE, "interval": 0}
            for bad in ({"product_id": "unsupported"}, {"ble_unlock_check": "bad"}):
                form = await flow.async_configure(form["flow_id"], {**data, **bad})
                assert form["errors"]["base"] == "invalid_profile"
            result = await flow.async_configure(form["flow_id"], data)
            await hass.async_block_till_done()
            entry = result["result"]
            assert entry.state == config_entries.ConfigEntryState.LOADED, entry.state
            lookup.assert_called_with(hass, PROFILE["address"], connectable=True)
            assert dict(entry.data) == {**PROFILE, "interval": 0}
            form = await flow.async_init(DOMAIN, context={"source": "user"})
            form = await flow.async_configure(
                form["flow_id"], {"next_step_id": "profile"}
            )
            imported = {"name": "Copy", "profile": "bad", "interval": 0}
            form = await flow.async_configure(form["flow_id"], imported)
            assert form["errors"]["base"] == "invalid_profile"
            imported["profile"] = json.dumps(PROFILE)
            duplicate = await flow.async_configure(form["flow_id"], imported)
            assert duplicate["reason"] == "already_configured"
            states = {s.entity_id: s.state for s in hass.states.async_all()}
            print(states)
            assert (
                states["lock.desk"] == "locked"
                and states["sensor.desk_battery"] == "99"
            )
            assert len(states) == 7

            async def call(domain, action, reply=False, **args):
                return await hass.services.async_call(
                    domain,
                    action,
                    {"entity_id": "lock.desk", **args},
                    blocking=True,
                    return_response=reply,
                )

            from homeassistant.helpers.service import async_get_all_descriptions

            services = await async_get_all_descriptions(hass)
            assert "schedule" in services[DOMAIN]
            from homeassistant.exceptions import HomeAssistantError

            from custom_components.k01_ble import coordinator

            runtime = entry.runtime_data

            async def motor_only(knob):
                knob.report([SimpleNamespace(id=47, value=knob.state[47])])

            # A command confirmation and an idle motor report can each
            # eliminate the next pre-read, but neither confirms a new write.
            async def report_command(knob, action, value):
                assert action in ("lock", "unlock", "auto-lock")
                dp, result = (
                    (33, value == "on")
                    if action == "auto-lock"
                    else (47, action == "unlock")
                )
                knob.report([SimpleNamespace(id=dp, value=result)])

            await runtime.execute()
            with (
                patch.object(
                    FakeKnob,
                    "update",
                    side_effect=AssertionError("Redundant status read"),
                ),
                patch.object(
                    FakeKnob, "command", autospec=True, side_effect=report_command
                ) as sent,
            ):
                await call("lock", "unlock")
                await call("lock", "lock")
                runtime.idle_lock.report([SimpleNamespace(id=33, value=True)])
                await runtime.set_value("auto-lock", "off", "auto_lock", False)
                await runtime.set_value("auto-lock", "on", "auto_lock", True)
                assert sent.await_count == 4 and runtime.data["auto_lock"] is True
            # A same-state request still checks the knob before skipping.
            with patch.object(FakeKnob, "command") as no_op:
                await runtime.set_value("auto-lock", "on", "auto_lock", True)
                no_op.assert_not_awaited()

            # No-op auto-lock on a reused connection keeps known motor state
            # without flashing unknown when the pre-read omits DP 47.
            observed = []

            def record_lock(event):
                if event.data.get("entity_id") == "lock.desk":
                    observed.append(event.data["new_state"].state)

            unsub_lock = hass.bus.async_listen("state_changed", record_lock)
            try:

                async def auto_lock_only(knob):
                    knob.report([SimpleNamespace(id=33, value=True)])

                with (
                    patch.object(coordinator, "PRE_WRITE_WAIT", 0.02),
                    patch.object(FakeKnob, "update", auto_lock_only),
                    patch.object(FakeKnob, "command") as no_op,
                ):
                    await runtime.set_value("auto-lock", "on", "auto_lock", True)
                    no_op.assert_not_awaited()
                await hass.async_block_till_done()
                assert hass.states.get("lock.desk").state == "locked"
                assert observed == [], observed

                # On a fresh connection where DP 47 arrives shortly after DP 33,
                # both a no-op and real auto-lock toggles avoid an unknown flash.
                await runtime.close_idle()
                loop = asyncio.get_running_loop()

                async def staggered_status(knob):
                    knob.report([SimpleNamespace(id=33, value=True)])
                    loop.call_later(
                        0.01,
                        lambda: (
                            knob.report
                            and knob.report([SimpleNamespace(id=47, value=False)])
                        ),
                    )

                with (
                    patch.object(coordinator, "PRE_WRITE_WAIT", 0.1),
                    patch.object(FakeKnob, "update", staggered_status),
                    patch.object(FakeKnob, "command") as no_op,
                ):
                    await runtime.set_value("auto-lock", "on", "auto_lock", True)
                    no_op.assert_not_awaited()
                await hass.async_block_till_done()
                assert hass.states.get("lock.desk").state == "locked"
                assert observed == [], observed

                async def staggered_auto_lock(knob, action, value):
                    assert action == "auto-lock"
                    enabled = value == "on"
                    knob.report([SimpleNamespace(id=33, value=enabled)])
                    loop.call_later(
                        0.01,
                        lambda: (
                            knob.report
                            and knob.report([SimpleNamespace(id=47, value=not enabled)])
                        ),
                    )

                with (
                    patch.object(coordinator, "PRE_WRITE_WAIT", 0.1),
                    patch.object(
                        FakeKnob,
                        "command",
                        autospec=True,
                        side_effect=staggered_auto_lock,
                    ),
                ):
                    await runtime.set_value("auto-lock", "off", "auto_lock", False)
                    await runtime.set_value("auto-lock", "on", "auto_lock", True)
                await hass.async_block_till_done()
                assert observed == ["unlocked", "locked"], observed
                assert hass.states.get("lock.desk").state == "locked"
            finally:
                unsub_lock()
            await runtime.close_idle()

            with (
                patch.object(FakeKnob, "update", motor_only),
                patch.object(coordinator, "UNLOCK_TIMEOUT", 1),
            ):
                await call("lock", "unlock")
                assert hass.states.get("lock.desk").state == "unlocked"
                assert hass.states.get("sensor.desk_battery").state == "99"
                first = runtime.idle_lock
                assert first and runtime.cancel_check
                await call("lock", "lock")
                assert runtime.idle_lock is first
                assert hass.states.get("lock.desk").state == "locked"
                assert FakeKnob.writes == ["unlock", "lock"]
            first.connected = False
            await call("lock", "lock")
            assert runtime.idle_lock is not first
            count = lookup.call_count
            await runtime.async_refresh()
            assert lookup.call_count == count and FakeKnob.active == 0

            async def expired():
                try:
                    await call("lock", "unlock")
                except HomeAssistantError as exc:
                    assert "expired before sending" in str(exc), exc
                else:
                    raise AssertionError("Expected expiry")

            async def stall(*args):
                await asyncio.Event().wait()

            # A stalled Refresh must yield to an access request without
            # publishing stale state or starting a second simultaneous session.
            entered = asyncio.Event()
            update = FakeKnob.update

            async def slow_first(knob):
                if not entered.is_set():
                    entered.set()
                    await stall()
                await update(knob)

            for refresh in (runtime.execute, runtime.async_refresh):
                entered.clear()
                prior = lookup.call_count
                with (
                    patch.object(coordinator, "UNLOCK_TIMEOUT", 1),
                    patch.object(coordinator, "REFRESH_GRACE", 0.03),
                    patch.object(FakeKnob, "update", slow_first),
                ):
                    async with asyncio.TaskGroup() as tasks:
                        tasks.create_task(refresh())
                        await entered.wait()
                        await call("lock", "unlock")
                assert runtime.data["unlocked"] and runtime.last_update_success
                assert lookup.call_count == prior + 2
                await call("lock", "lock")
                await runtime.close_idle()
            assert FakeKnob.writes == ["unlock", "lock"] * 3
            FakeKnob.writes.clear()

            # If the write fails before sending, resume the read and get
            # actual status instead of claiming success with the old value.
            entered.clear()
            old = runtime.data
            with (
                patch.object(coordinator, "REFRESH_GRACE", 0.03),
                patch.object(FakeKnob, "update", slow_first),
                patch.object(
                    bluetooth,
                    "async_ble_device_from_address",
                    side_effect=[proxy, None, proxy],
                ) as reconnect,
            ):
                async with asyncio.TaskGroup() as tasks:
                    tasks.create_task(runtime.execute())
                    await entered.wait()
                    try:
                        await call("lock", "unlock")
                    except HomeAssistantError as exc:
                        assert "No connectable" in str(exc)
                    else:
                        raise AssertionError("Missing proxy accepted")
            assert reconnect.call_count == 3 and runtime.data is not old
            assert not runtime.data["unlocked"] and not FakeKnob.writes
            await runtime.close_idle()

            with patch.object(coordinator, "UNLOCK_TIMEOUT", 0.05):
                async with runtime.mutex:
                    await expired()
                with patch.object(FakeKnob, "update", stall):
                    await expired()
                assert not FakeKnob.active and not FakeKnob.writes
                with patch.object(FakeKnob, "command", side_effect=stall) as write:
                    try:
                        await call("lock", "unlock")
                    except HomeAssistantError as exc:
                        assert "unconfirmed" in str(exc)
                    write.assert_awaited_once()
                assert not FakeKnob.active
            await runtime.async_refresh()

            with patch.object(coordinator, "IDLE_SECONDS", 0.01):
                await call("lock", "lock")
                await asyncio.sleep(0.05)
                assert not FakeKnob.active

            with patch.object(coordinator, "async_call_later") as later:
                await call("lock", "unlock")
                seconds, verify = later.call_args.args[1:]
                assert seconds == 7
                count = lookup.call_count
                FakeKnob.state[47] = False
                await verify(None)
                assert lookup.call_count == count and not FakeKnob.active
                assert hass.states.get("lock.desk").state == "locked"

            # A queued Unlock must use the link that just confirmed Mute.
            muted = asyncio.Event()
            release = asyncio.Event()
            original = FakeKnob.command

            async def slow_mute(knob, action, value):
                if action == "volume":
                    muted.set()
                    await release.wait()
                await original(knob, action, value)

            await hass.services.async_call(
                "button", "press", {"entity_id": "button.desk_refresh"}, blocking=True
            )
            warm = runtime.idle_lock
            assert warm
            count = lookup.call_count
            with patch.object(FakeKnob, "command", slow_mute):
                async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
                    tasks.create_task(
                        hass.services.async_call(
                            "select",
                            "select_option",
                            {"entity_id": "select.desk_volume", "option": "mute"},
                            blocking=True,
                        )
                    )
                    await muted.wait()
                    tasks.create_task(call("lock", "unlock"))
                    await asyncio.sleep(0)
                    release.set()
            assert FakeKnob.writes[-2:] == ["volume", "unlock"]
            assert runtime.idle_lock is warm and lookup.call_count == count
            assert hass.states.get("select.desk_volume").state == "mute"
            await call("lock", "lock")

            # The knob can acknowledge status and then send only DP 8. The
            # motor and auto-lock state must not survive a battery-only refresh.
            async def battery_only(knob):
                knob.report([SimpleNamespace(id=8, value=77)])

            async def just_confirm(knob, action, value):
                assert (action, value) == ("auto-lock", "on")
                knob.report([SimpleNamespace(id=33, value=True)])

            with (
                patch.object(coordinator, "STATUS_TIMEOUT", 0.02),
                patch.object(coordinator, "PRE_WRITE_WAIT", 0.02),
                patch.object(FakeKnob, "update", battery_only),
                patch.object(
                    FakeKnob, "command", autospec=True, side_effect=just_confirm
                ) as command,
            ):
                await runtime.execute()
                assert hass.states.get("lock.desk").state == "unknown"
                assert hass.states.get("switch.desk_auto_lock").state == "unknown"
                assert hass.states.get("sensor.desk_battery").state == "77"
                await hass.services.async_call(
                    "switch",
                    "turn_on",
                    {"entity_id": "switch.desk_auto_lock"},
                    blocking=True,
                )
                command.assert_awaited_once()
                assert hass.states.get("switch.desk_auto_lock").state == "on"
                assert hass.states.get("lock.desk").state == "unknown"
                runtime.idle_lock.report([SimpleNamespace(id=47, value=False)])
                assert hass.states.get("lock.desk").state == "locked"

            # A missing motor pre-read must not block a direct Unlock. Only
            # the subsequent motor report confirms it, never a cached value.
            async def confirm_motor(knob, action, value):
                assert action == "unlock"
                knob.report([SimpleNamespace(id=47, value=True)])

            with (
                patch.object(coordinator, "PRE_WRITE_WAIT", 0.01),
                patch.object(FakeKnob, "update", battery_only),
                patch.object(FakeKnob, "command", confirm_motor),
            ):
                await call("lock", "unlock")
                assert hass.states.get("lock.desk").state == "unlocked"
                runtime.idle_lock.report([SimpleNamespace(id=47, value=False)])
                assert not runtime.cancel_check

            with (
                patch.object(coordinator, "STATUS_TIMEOUT", 0.02),
                patch.object(FakeKnob, "update", return_value=None),
            ):
                try:
                    await runtime.execute()
                except HomeAssistantError as exc:
                    assert "no usable status" in str(exc)
                else:
                    raise AssertionError("Empty status accepted")
            await runtime.async_refresh()

            # Auto-lock restore can retry. Each attempt must receive its own
            # confirmation, even when HA previously showed auto-lock enabled.
            from homeassistant.components import persistent_notification

            with (
                patch.object(coordinator, "PRE_WRITE_WAIT", 0.01),
                patch.object(coordinator, "WRITE_TIMEOUT", 0.02),
                patch.object(coordinator, "RESTORE_BACKOFF", 0),
                patch.object(FakeKnob, "update", battery_only),
                patch.object(FakeKnob, "command", return_value=None) as command,
                patch.object(persistent_notification, "async_create") as notify,
                patch.object(persistent_notification, "async_dismiss") as dismiss,
            ):
                try:
                    await runtime.set_value("auto-lock", "on", "auto_lock", True)
                except HomeAssistantError as exc:
                    assert "Could not confirm auto-lock" in str(exc)
                else:
                    raise AssertionError("Accepted missing auto-lock confirmation")
                assert command.await_count == 2
                notify.assert_called_once()
                dismiss.assert_not_called()
                command.reset_mock()

                # The first write went through but confirmation was lost.
                async def read_back(knob):
                    if command.await_count:
                        knob.report([SimpleNamespace(id=33, value=True)])
                    else:
                        await battery_only(knob)

                with patch.object(FakeKnob, "update", read_back):
                    await runtime.set_value("auto-lock", "on", "auto_lock", True)
                command.assert_awaited_once()
                assert dismiss.call_args.args[-1] == notify.call_args.args[-1]
                assert runtime.data["auto_lock"] is True
            await runtime.async_refresh()

            # A burst of taps cannot queue more writes. An explicit restore
            # supersedes an unsent disable, and a stale disable expires too.
            disable = ("auto-lock", "off", "auto_lock", False)
            enable = ("auto-lock", "on", "auto_lock", True)
            with patch.object(FakeKnob, "command") as command:
                async with runtime.mutex:
                    pending = asyncio.create_task(runtime.set_value(*disable))
                    await asyncio.sleep(0)
                    try:
                        async with asyncio.timeout(0.2):
                            await runtime.set_value(*disable)
                    except HomeAssistantError as exc:
                        assert "already in progress" in str(exc)
                    else:
                        raise AssertionError("Duplicate disable accepted")
                    try:
                        async with asyncio.timeout(0.2):
                            await call("lock", "unlock")
                    except HomeAssistantError as exc:
                        assert "already in progress" in str(exc)
                    else:
                        raise AssertionError("Overlapping unlock accepted")
                    restore = asyncio.create_task(runtime.set_value(*enable))
                    await asyncio.sleep(0)
                try:
                    await pending
                except HomeAssistantError as exc:
                    assert "superseded" in str(exc)
                else:
                    raise AssertionError("Disable not superseded")
                await restore
                with patch.object(coordinator, "UNLOCK_TIMEOUT", 0.02):
                    async with runtime.mutex:
                        try:
                            await runtime.set_value(*disable)
                        except HomeAssistantError as exc:
                            assert "expired before sending" in str(exc)
                        else:
                            raise AssertionError("Stale disable accepted")
                assert not runtime.pending
                command.assert_not_awaited()

            # A failure before the write must leave the switch available
            # without an extra recovery connection. Retry immediately.
            await runtime.close_idle()
            count = lookup.call_count
            with (
                patch.object(coordinator, "UNLOCK_TIMEOUT", 0.03),
                patch.object(FakeKnob, "update", stall),
                patch.object(FakeKnob, "command") as command,
            ):
                try:
                    async with asyncio.timeout(0.3):
                        await runtime.set_value(*disable)
                except HomeAssistantError as exc:
                    assert "expired before sending" in str(exc)
                else:
                    raise AssertionError("Accepted stalled disable")
                command.assert_not_awaited()
                assert lookup.call_count == count + 1
            with patch.object(
                bluetooth, "async_ble_device_from_address", return_value=None
            ):
                try:
                    await runtime.set_value(*disable)
                except HomeAssistantError as exc:
                    assert "No connectable" in str(exc)
                else:
                    raise AssertionError("Accepted missing proxy")
            assert not runtime.pending and not FakeKnob.active
            assert hass.states.get("switch.desk_auto_lock").state == "on"

            def route(name, rssi, free=True, age=None):
                from time import monotonic

                attrs = {
                    "source": name,
                    "connector": SimpleNamespace(can_connect=lambda: free),
                }
                if age is not None:
                    attrs["discovered_device_timestamps"] = {
                        PROFILE["address"]: monotonic() - age
                    }
                return SimpleNamespace(
                    advertisement=SimpleNamespace(rssi=rssi),
                    scanner=SimpleNamespace(**attrs),
                )

            weak = route("first", -91)
            paths.return_value = [weak, route("second", -66)]
            await runtime.set_value(*disable)
            assert runtime.idle_lock.client_class is coordinator.AccessClient
            assert runtime.data["auto_lock"] is False
            await runtime.set_value(*enable)
            for routes, expected in (
                ([weak], coordinator.WeakSignalAccessClient),
                (
                    [weak, route("second", -66, False)],
                    coordinator.WeakSignalAccessClient,
                ),
                ([weak, route("second", -95)], coordinator.MultiProxyAccessClient),
                (
                    [weak, route("second", -95), route("third", -96)],
                    coordinator.AccessClient,
                ),
                (
                    [
                        route("ghost", -70, age=160),
                        route("fresh1", -91, age=3),
                        route("fresh2", -95, age=5),
                    ],
                    coordinator.MultiProxyAccessClient,
                ),
            ):
                await runtime.close_idle()
                paths.return_value = routes
                await call("lock", "unlock")
                assert runtime.idle_lock.client_class is expected
                await call("lock", "lock")
            await runtime.close_idle()
            await runtime.execute()
            assert runtime.idle_lock.client_class is coordinator.WeakSignalProxyClient
            await runtime.close_idle()
            await call("lock", "lock")
            assert runtime.idle_lock.client_class is coordinator.WeakSignalProxyClient
            await runtime.close_idle()
            paths.return_value = [weak, route("second", -66)]
            await runtime.execute()
            assert runtime.idle_lock.client_class is coordinator.ProxyClient
            await runtime.close_idle()
            await call("lock", "lock")
            assert runtime.idle_lock.client_class is coordinator.ProxyClient
            await runtime.close_idle()
            paths.return_value = []

            # Pre-write Bluetooth setup failures on non-access commands (such as
            # lock.lock) must not do a second outer BleakNotFoundError loop or
            # strand valid entities unavailable.
            from bleak_retry_connector import BleakNotFoundError

            async def fail_init(knob):
                FakeKnob.active += 1
                raise BleakNotFoundError("not found")

            with patch.object(
                FakeKnob, "initialize", autospec=True, side_effect=fail_init
            ) as init_fail:
                try:
                    await call("lock", "lock")
                except HomeAssistantError as exc:
                    assert "BleakNotFoundError" in str(exc)
                else:
                    raise AssertionError("Accepted failed lock setup")
                assert init_fail.await_count == 1
            assert hass.states.get("lock.desk").state == "locked"
            assert runtime.last_update_success

            # With polling enabled, a single transient refresh miss keeps the
            # previous state and schedules one quick retry; a second consecutive
            # miss marks the lock unavailable without a retry loop.
            runtime.update_interval = timedelta(minutes=30)
            try:
                with (
                    patch.object(coordinator, "async_call_later") as later,
                    patch.object(
                        bluetooth, "async_ble_device_from_address", return_value=None
                    ),
                ):
                    await runtime.async_refresh()
                    assert runtime.last_update_success
                    assert runtime.missed_refreshes == 1
                    assert hass.states.get("lock.desk").state == "locked"
                    assert later.call_count == 1
                    retry_delay, retry_cb = later.call_args.args[1:]
                    assert retry_delay == coordinator.RETRY_REFRESH_SECONDS

                # Retry succeeds before a second miss: stays available and clears.
                await retry_cb(None)
                assert runtime.last_update_success and runtime.missed_refreshes == 0
                assert runtime.cancel_retry is None

                # Two consecutive misses mark unavailable without another quick retry.
                with (
                    patch.object(coordinator, "async_call_later") as later,
                    patch.object(
                        bluetooth, "async_ble_device_from_address", return_value=None
                    ),
                ):
                    await runtime.async_refresh()
                    assert runtime.last_update_success and later.call_count == 1
                    _, retry_cb = later.call_args.args[1:]
                    await retry_cb(None)
                    assert not runtime.last_update_success
                    assert hass.states.get("lock.desk").state == "unavailable"
                    assert later.call_count == 1
                await runtime.async_refresh()
                assert runtime.last_update_success and runtime.missed_refreshes == 0

                # A successful command during the retry window cancels the retry.
                with (
                    patch.object(
                        bluetooth, "async_ble_device_from_address", return_value=None
                    ),
                ):
                    await runtime.async_refresh()
                    assert runtime.cancel_retry is not None
                await call("lock", "lock")
                assert runtime.cancel_retry is None and runtime.missed_refreshes == 0
                await runtime.close_idle()

                # Manual Refresh failure still marks unavailable and schedules one retry.
                with (
                    patch.object(coordinator, "async_call_later") as later,
                    patch.object(
                        bluetooth, "async_ble_device_from_address", return_value=None
                    ),
                ):
                    try:
                        await runtime.execute()
                    except HomeAssistantError:
                        pass
                    else:
                        raise AssertionError("Accepted failed manual refresh")
                    assert not runtime.last_update_success
                    assert hass.states.get("lock.desk").state == "unavailable"
                    assert later.call_count == 1
                await runtime.async_refresh()
                assert runtime.last_update_success
                runtime.clear_retry()
            finally:
                runtime.update_interval = None
                runtime.clear_retry()
                await runtime.async_refresh()

            # A disable that reached the knob but lost its reply needs a
            # confirmed restore, even after the access deadline expired.
            commands = []

            async def lost_ack(knob, action, value):
                commands.append(value)
                if value == "off":
                    knob.state[33] = False
                    await stall()
                await original(knob, action, value)

            with (
                patch.object(coordinator, "UNLOCK_TIMEOUT", 0.03),
                patch.object(FakeKnob, "command", lost_ack),
            ):
                try:
                    await runtime.set_value(*disable)
                except HomeAssistantError as exc:
                    assert "unconfirmed" in str(exc)
                else:
                    raise AssertionError("Accepted unconfirmed disable")
            assert commands == ["off", "on"]
            assert not runtime.pending and runtime.data["auto_lock"] is True
            assert hass.states.get("switch.desk_auto_lock").state == "on"

            # If recovery also times out, never leave the cached "on" visible.
            commands.clear()
            with (
                patch.object(coordinator, "UNLOCK_TIMEOUT", 0.03),
                patch.object(coordinator, "RESTORE_TIMEOUT", 0.03),
                patch.object(coordinator, "RESTORE_BACKOFF", 0),
                patch.object(FakeKnob, "command", lost_ack),
                patch.object(FakeKnob, "update", return_value=None),
                patch.object(coordinator, "PRE_WRITE_WAIT", 0.01),
                patch.object(persistent_notification, "async_create") as notify,
            ):
                try:
                    await runtime.set_value(*disable)
                except HomeAssistantError as exc:
                    assert "Could not confirm auto-lock" in str(exc)
                else:
                    raise AssertionError("Accepted an unconfirmed recovery")
                notify.assert_called_once()
            assert not runtime.pending and commands == ["off", "on", "on"]
            assert hass.states.get("switch.desk_auto_lock").state == "unknown"
            await runtime.async_refresh()

            # A late-connecting access write that transmits before UNLOCK_TIMEOUT
            # gets a bounded confirmation grace instead of being cancelled mid-write.
            await runtime.close_idle()

            async def slow_setup_update(knob):
                await asyncio.sleep(0.05)
                await update(knob)

            async def delayed_confirm_command(knob, action, value):
                await asyncio.sleep(0.05)
                knob.state[33] = value == "on"
                knob.report([SimpleNamespace(id=33, value=value == "on")])

            with (
                patch.object(coordinator, "UNLOCK_TIMEOUT", 0.08),
                patch.object(FakeKnob, "update", slow_setup_update),
                patch.object(FakeKnob, "command", delayed_confirm_command),
            ):
                await runtime.set_value(*disable)
            assert runtime.data["auto_lock"] is False
            assert hass.states.get("switch.desk_auto_lock").state == "off"
            await runtime.set_value(*enable)
            await runtime.close_idle()

            # When K01.access_send aborts before on_send (deadline expired or
            # link disconnected), treat the access write as unsent (no recovery).
            from contextlib import contextmanager

            from bleak.exc import BleakError

            class GatedKnob(FakeKnob):
                mode = "expire"

                @contextmanager
                def access_send(self, deadline, on_send=None):
                    self._gate = (deadline, on_send)
                    try:
                        yield
                    finally:
                        self._gate = None

                async def command(self, action, value):
                    if self.mode == "expire":
                        deadline, _ = self._gate
                        async with asyncio.timeout_at(deadline):
                            await stall()
                    if self.mode == "disconnect":
                        raise BleakError("dropped before tx")
                    await super().command(action, value)

            with patch("custom_components.k01_ble.coordinator.K01", GatedKnob):
                GatedKnob.mode = "expire"
                with patch.object(coordinator, "UNLOCK_TIMEOUT", 0.04):
                    try:
                        await runtime.set_value(*disable)
                    except HomeAssistantError as exc:
                        assert "expired before sending" in str(exc), exc
                    else:
                        raise AssertionError("Expected pre-send expiry")
                assert hass.states.get("switch.desk_auto_lock").state == "on"
                assert runtime.last_update_success

                GatedKnob.mode = "disconnect"
                try:
                    await runtime.set_value(*disable)
                except coordinator.BluetoothSetupError as exc:
                    assert "disconnected before sending" in str(exc), exc
                else:
                    raise AssertionError("Expected pre-send disconnect")
                assert hass.states.get("switch.desk_auto_lock").state == "on"
                assert runtime.last_update_success

            # Unconfirmed auto-lock disable passes the failed proxy to recovery
            # attempt 1 (and clears avoid_proxies on recovery attempt 2). Also
            # verify proxy attribution works when BLE connects during update(),
            # and survives across a reused idle connection.
            seen_avoid = []
            real_session = runtime.session

            async def spy_session(*args, **kwargs):
                seen_avoid.append((kwargs.get("request"), kwargs.get("avoid_proxies")))
                return await real_session(*args, **kwargs)

            async def record_proxy_update(knob):
                trace = coordinator._SESSION_TRACE.get()
                if trace is not None and trace.kind in ("refresh", "auto-lock=off"):
                    trace.proxy_source = "bedroom_left"
                    trace.proxy_name = "master-bedroom-left-light (bedroom_left)"
                if trace is not None and trace.kind == "refresh":
                    await update(knob)

            commands.clear()
            with (
                patch.object(FakeKnob, "update", record_proxy_update),
            ):
                await runtime.execute()
            assert runtime.idle_lock.proxy_source == "bedroom_left"
            assert runtime.idle_lock.proxy_name == "master-bedroom-left-light (bedroom_left)"

            with (
                patch.object(coordinator, "UNLOCK_TIMEOUT", 0.03),
                patch.object(coordinator, "RESTORE_TIMEOUT", 0.03),
                patch.object(coordinator, "RESTORE_BACKOFF", 0),
                patch.object(coordinator, "PRE_WRITE_WAIT", 0.01),
                patch.object(runtime, "session", side_effect=spy_session),
                patch.object(FakeKnob, "command", lost_ack),
                patch.object(FakeKnob, "update", record_proxy_update),
                patch.object(persistent_notification, "async_create"),
            ):
                try:
                    await runtime.set_value(*disable)
                except HomeAssistantError:
                    pass
            assert seen_avoid == [
                (("auto_lock", False), frozenset()),
                (("auto_lock", True), frozenset({"bedroom_left"})),
                (("auto_lock", True), frozenset()),
            ], seen_avoid

            # Recent proxy timeouts are cooled down across back-to-back
            # sessions and cleared once that proxy succeeds.
            seen_trace_avoid = []

            async def cooldown_update(knob):
                trace = coordinator._SESSION_TRACE.get()
                seen_trace_avoid.append(trace.avoid_proxies)
                if len(seen_trace_avoid) == 1:
                    trace.failed_proxies.add("stairs")
                else:
                    trace.opened_proxy = "stairs"
                await update(knob)

            await runtime.close_idle()
            with patch.object(FakeKnob, "update", cooldown_update):
                await runtime.async_refresh()
                assert "stairs" in runtime.recent_proxy_failures
                await runtime.async_refresh()
                assert "stairs" not in runtime.recent_proxy_failures
                await runtime.async_refresh()
            assert seen_trace_avoid == [
                frozenset(),
                frozenset({"stairs"}),
                frozenset(),
            ], seen_trace_avoid
            await runtime.async_refresh()

            for entity, service, args, expected in (
                ("switch.desk_auto_lock", "turn_off", {}, "off"),
                ("switch.desk_do_not_disturb", "turn_on", {}, "on"),
                ("select.desk_volume", "select_option", {"option": "normal"}, "normal"),
                ("number.desk_auto_lock_delay", "set_value", {"value": 10}, "10"),
            ):
                await hass.services.async_call(
                    entity.split(".")[0],
                    service,
                    {"entity_id": entity, **args},
                    blocking=True,
                )
                assert hass.states.get(entity).state == expected
            assert (
                len((await call(DOMAIN, "members", True))["lock.desk"]["fingerprints"])
                == 2
            )
            assert (
                len((await call(DOMAIN, "access_log", True))["lock.desk"]["events"])
                == 1
            )
            options = hass.config_entries.options

            async def menu(step):
                start = await options.async_init(entry.entry_id)
                assert start["type"] == "menu", start
                return await options.async_configure(
                    start["flow_id"], {"next_step_id": step}
                )

            async def manage(action):
                form = await menu("manage")
                assert form["step_id"] == "manage", form
                confirm = await options.async_configure(
                    form["flow_id"], {"slot": "0", "action": action}
                )
                assert confirm["step_id"] == "confirm"
                return confirm["flow_id"]

            with patch.object(FakeKnob, "fingerprints", return_value={}):
                assert (await menu("manage"))["reason"] == "empty"
            rename = await manage("rename")
            done = await options.async_configure(rename, {"name": "Left thumb"})
            assert done["type"] == "create_entry", done
            assert entry.options["fingerprints"]["0"] == {
                "member": 1,
                "name": "Left thumb",
            }
            assert await hass.config_entries.async_reload(entry.entry_id)
            runtime = entry.runtime_data
            named = (await call(DOMAIN, "members", True))["lock.desk"]["fingerprints"]
            assert named[0]["name"] == "Left thumb" and not named[1]["name"]
            runtime.record(1800000001, 12, 0, "live")
            assert runtime.events[0]["name"] == "Left thumb"
            await call(DOMAIN, "rename", member=1, slot=0, name="Right index")
            assert runtime.events[0]["name"] == "Left thumb"
            runtime.record(1800000001, 12, 0, "live")
            assert runtime.events[0]["name"] == "Left thumb"
            clear = await manage("rename")
            assert (await options.async_configure(clear, {}))["type"] == "create_entry"
            assert not entry.options["fingerprints"]
            await call(DOMAIN, "rename", member=1, slot=0, name="Index")
            with patch.object(FakeKnob, "fingerprints", return_value={0: (2, True)}):
                assert not (await call(DOMAIN, "members", True))["lock.desk"][
                    "fingerprints"
                ][0]["name"]
                assert not entry.options["fingerprints"]
            try:
                await call(DOMAIN, "rename", member=2, slot=0, name="Wrong")
            except HomeAssistantError:
                pass
            else:
                raise AssertionError("Wrong owner accepted")
            assert not entry.options["fingerprints"]
            await runtime.async_refresh()
            disabled = await manage("disable")
            n = len(FakeKnob.writes)
            refused = await options.async_configure(disabled, {"confirm": False})
            assert refused["errors"] and len(FakeKnob.writes) == n
            done = await options.async_configure(disabled, {"confirm": True})
            assert done["type"] == "create_entry" and FakeKnob.writes[-1][0] == 1
            window = await manage("schedule")
            n = len(FakeKnob.writes)
            rejected = await options.async_configure(
                window, {"start": "invalid", "end": "2030-02-01", "confirm": True}
            )
            assert rejected["errors"] and len(FakeKnob.writes) == n
            done = await options.async_configure(
                window,
                {
                    "start": "2030-01-01T00:00:00Z",
                    "end": "2030-01-02T00:00:00Z",
                    "confirm": True,
                },
            )
            assert done["type"] == "create_entry" and FakeKnob.writes[-1] == (
                1,
                1893456000,
                1893542400,
            )
            await call(DOMAIN, "rename", member=1, slot=0, name="Test")
            delete = await manage("revoke")
            done = await options.async_configure(delete, {"confirm": True})
            assert done["type"] == "create_entry" and FakeKnob.writes[-1] == (
                "revoke",
                1,
                0,
            )
            assert not entry.options["fingerprints"]
            add = await menu("enroll")
            done = await options.async_configure(
                add["flow_id"], {"member": 2, "name": "Index", "confirm": True}
            )
            assert (
                done["type"] == "create_entry"
                and entry.options["fingerprints"]["2"]["name"] == "Index"
            ), done
            await call(DOMAIN, "disable", member=2)
            assert not entry.options["fingerprints"]
            assert FakeKnob.writes[-1][0] == 2
            await call(DOMAIN, "permanent", member=2)
            assert FakeKnob.writes[-1] == (2, 0x386CD300, 0x72BC9B7F)
            await call(
                DOMAIN,
                "schedule",
                member=2,
                start="2030-01-01T00:00:00Z",
                end="2030-01-02T00:00:00Z",
            )
            assert FakeKnob.writes[-1] == (2, 1893456000, 1893542400)
            assert (await call(DOMAIN, "enroll", True, member=2))["lock.desk"][
                "slot"
            ] == 2
            await call(DOMAIN, "revoke", member=2, slot=2, confirm=True)
            assert FakeKnob.writes[-1] == ("revoke", 2, 2)

            with patch.object(FakeKnob, "command", side_effect=BleakError()) as write:
                try:
                    await call("lock", "unlock")
                except HomeAssistantError:
                    pass
                write.assert_awaited_once()
            assert hass.states.get("lock.desk").state == "unavailable"
            await hass.services.async_call(
                "button", "press", {"entity_id": "button.desk_refresh"}, blocking=True
            )
            assert hass.states.get("lock.desk").state == "locked"

            # OptionsFlow polling step updates update_interval live while
            # preserving saved fingerprint names.
            await call(DOMAIN, "rename", member=1, slot=0, name="Keep me")
            poll_form = await menu("polling")
            assert poll_form["step_id"] == "polling"
            poll_done = await options.async_configure(
                poll_form["flow_id"], {"interval": 45}
            )
            assert poll_done["type"] == "create_entry"
            await hass.async_block_till_done()
            assert runtime.update_interval == timedelta(minutes=45)
            assert entry.options["fingerprints"]["0"]["name"] == "Keep me"
            poll_form = await menu("polling")
            await options.async_configure(poll_form["flow_id"], {"interval": 0})
            await hass.async_block_till_done()
            assert runtime.update_interval is None
            assert entry.options["fingerprints"]["0"]["name"] == "Keep me"
            await call(DOMAIN, "rename", member=1, slot=0, name="")

            # Multi-entry: routine background refreshes serialize through the
            # shared domain refresh_lock, stagger across the polling interval,
            # and never block interactive commands on another lock.
            other_profile = {
                **PROFILE,
                "address": "AA:BB:CC:DD:EE:01",
                "device_id": "d" * 16,
            }
            poll_form = await menu("polling")
            await options.async_configure(poll_form["flow_id"], {"interval": 30})
            await hass.async_block_till_done()
            form = await flow.async_init(DOMAIN, context={"source": "user"})
            form = await flow.async_configure(
                form["flow_id"], {"next_step_id": "manual"}
            )
            with patch.object(coordinator, "async_call_later") as stagger_later:
                second_result = await flow.async_configure(
                    form["flow_id"], {"name": "Hall", **other_profile, "interval": 30}
                )
                await hass.async_block_till_done()
            second_entry = second_result["result"]
            second_runtime = second_entry.runtime_data
            assert runtime.refresh_lock is second_runtime.refresh_lock
            assert runtime.refresh_lock is hass.data[DOMAIN]["refresh_lock"]
            ordered = sorted([entry, second_entry], key=lambda e: e.entry_id)
            if second_entry is ordered[0]:
                assert stagger_later.call_count == 1
                assert stagger_later.call_args.args[1] == 900.0
            else:
                assert stagger_later.call_count == 0
                with patch.object(coordinator, "async_call_later") as first_later:
                    runtime.schedule_stagger()
                    assert first_later.call_count == 1
                    assert first_later.call_args.args[1] == 900.0
            runtime.clear_stagger()
            second_runtime.clear_stagger()

            active_sessions = 0
            max_active_sessions = 0
            first_started = asyncio.Event()
            release_first = asyncio.Event()
            hall_reads = 0

            class MultiKnob(FakeKnob):
                def __init__(self, profile, device, **kwargs):
                    super().__init__(profile, device, **kwargs)
                    self.addr = profile.address
                    self.state = dict(FakeKnob.state)

                async def initialize(self):
                    pass

                async def stop(self):
                    pass

                async def update(self):
                    nonlocal active_sessions, max_active_sessions, hall_reads
                    active_sessions += 1
                    max_active_sessions = max(max_active_sessions, active_sessions)
                    try:
                        if self.addr == PROFILE["address"]:
                            first_started.set()
                            await release_first.wait()
                        else:
                            hall_reads += 1
                        await super().update()
                    finally:
                        active_sessions -= 1

            with patch("custom_components.k01_ble.coordinator.K01", MultiKnob):
                t1 = asyncio.create_task(runtime.async_refresh())
                await first_started.wait()
                # Queue a background refresh on Hall behind Desk's refresh_lock.
                t2 = asyncio.create_task(second_runtime.async_refresh())
                await asyncio.sleep(0.02)
                assert hall_reads == 0
                # Interactive unlock on Hall must proceed immediately without
                # waiting for Desk's background refresh.
                async with asyncio.timeout(1):
                    await hass.services.async_call(
                        "lock",
                        "unlock",
                        {"entity_id": "lock.hall"},
                        blocking=True,
                    )
                assert hass.states.get("lock.hall").state == "unlocked"
                assert max_active_sessions == 2
                reads_after_unlock = hall_reads
                release_first.set()
                await asyncio.gather(t1, t2)
                # Hall's queued background refresh saw fresh data from the
                # interactive unlock and skipped a redundant Bluetooth poll.
                assert hall_reads == reads_after_unlock
                await second_runtime.close_idle()

            # Concurrent routine refreshes without an intervening command must
            # strictly serialize (never overlap).
            first_started.clear()
            release_first.clear()
            hall_reads = 0
            max_active_sessions = 0
            with patch("custom_components.k01_ble.coordinator.K01", MultiKnob):
                t1 = asyncio.create_task(runtime.async_refresh())
                await first_started.wait()
                t2 = asyncio.create_task(second_runtime.async_refresh())
                await asyncio.sleep(0.02)
                assert hall_reads == 0
                release_first.set()
                await asyncio.gather(t1, t2)
                assert hall_reads == 1 and max_active_sessions == 1

            assert await hass.config_entries.async_remove(second_entry.entry_id)
            poll_form = await menu("polling")
            await options.async_configure(poll_form["flow_id"], {"interval": 0})
            await hass.async_block_till_done()

            await call("lock", "lock")
            assert FakeKnob.active
            assert await hass.config_entries.async_unload(entry.entry_id)
            assert not FakeKnob.active
            # a0wnqgxs sends no resting motor or volume value. An auto-lock
            # setting is not proof that the motor is locked.
            hass.config_entries.async_update_entry(
                entry, data={**entry.data, "product_id": "a0wnqgxs"}
            )
            with (
                patch.object(FakeKnob, "state", {8: 0, 33: True, 36: 5, 76: False}),
                patch.object(FakeKnob, "device_version", "1.7"),
            ):
                async with asyncio.timeout(3):
                    await hass.config_entries.async_setup(entry.entry_id)
                    await hass.async_block_till_done()
                    assert hass.states.get("lock.desk").state == "unknown"
                    device = dr.async_get(hass).async_get_device_by_identifier(
                        (DOMAIN, PROFILE["address"]), entry.entry_id
                    )
                    assert device.sw_version == "1.7"
                    # The registry preserves a previously discovered battery
                    # entity as unavailable. Neither 0 nor 100 should reach it.
                    assert hass.states.get("sensor.desk_battery").state == "unavailable"
                    FakeKnob.state[8] = 100
                    await entry.runtime_data.async_refresh()
                    assert hass.states.get("sensor.desk_battery").state == "unavailable"
                    assert hass.states.get("select.desk_volume").state == "unknown"
                    assert hass.states.get("switch.desk_auto_lock").state == "on"
                    entry.runtime_data.data["unlocked"] = True
                    await hass.services.async_call(
                        "button",
                        "press",
                        {"entity_id": "button.desk_refresh"},
                        blocking=True,
                    )
                    assert hass.states.get("lock.desk").state == "unknown"
                    runtime = entry.runtime_data
                    warm = runtime.idle_lock
                    with patch.object(
                        FakeKnob,
                        "update",
                        side_effect=AssertionError("Redundant request"),
                    ):

                        async def motor_command(knob, action, value):
                            assert action == "unlock"
                            knob.report([SimpleNamespace(id=47, value=True)])

                        with patch.object(FakeKnob, "command", motor_command):
                            await call("lock", "unlock")
                    assert runtime.idle_lock is warm and runtime.cancel_check
                    assert hass.states.get("lock.desk").state == "unlocked"
                    warm.report([SimpleNamespace(id=8, value=0)])
                    assert hass.states.get("lock.desk").state == "unlocked"
                    warm.report([SimpleNamespace(id=47, value=False)])
                    assert hass.states.get("lock.desk").state == "locked"
                    assert runtime.cancel_check is None
                    await runtime.close_idle()
                    assert warm.report is None
                    assert hass.states.get("lock.desk").state == "locked"
                    with (
                        patch.object(coordinator, "WRITE_TIMEOUT", 0.05),
                        patch.object(
                            FakeKnob, "command", return_value=None
                        ) as no_motor,
                    ):
                        try:
                            await call("lock", "lock")
                        except coordinator.MotorUnconfirmed:
                            pass
                        else:
                            raise AssertionError("Missing motor report accepted")
                        no_motor.assert_awaited_once()
                        assert hass.states.get("switch.desk_auto_lock").state == "on"
                        assert hass.states.get("lock.desk").state == "unknown"
                    await runtime.async_refresh()
                    assert hass.states.get("lock.desk").state == "unknown"
                    assert await hass.config_entries.async_unload(entry.entry_id)
            # Same product, different firmware. A real zero must still be visible.
            with patch.object(FakeKnob, "state", {8: 0, 33: True, 36: 5, 76: False}):
                await hass.config_entries.async_setup(entry.entry_id)
                await hass.async_block_till_done()
                assert dr.async_get(hass).async_get(device.id).sw_version == "2.0"
                assert hass.states.get("sensor.desk_battery").state == "0"
                with patch.object(FakeKnob, "device_version", "1.7"):
                    await entry.runtime_data.async_refresh()
                    assert hass.states.get("sensor.desk_battery").state == "unknown"
                assert await hass.config_entries.async_unload(entry.entry_id)
            print("HA setup, entities, actions and unload passed")
        await hass.async_stop(force=True)


asyncio.run(main())
