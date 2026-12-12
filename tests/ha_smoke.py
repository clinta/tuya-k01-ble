"""Exercise the custom integration in an isolated Home Assistant Core instance."""

import asyncio
import base64
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import ClassVar
from unittest.mock import patch

from homeassistant import bootstrap, config_entries, loader
from homeassistant.components import bluetooth
from homeassistant.core import HomeAssistant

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

            with patch.object(coordinator, "UNLOCK_TIMEOUT", 0.05):
                async with runtime.mutex:
                    await expired()
                with patch.object(FakeKnob, "update", stall):
                    await expired()
                assert not FakeKnob.active and FakeKnob.writes == ["unlock", "lock"]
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
            await call(DOMAIN, "disable", member=2)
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
            from bleak.exc import BleakError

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
            await call("lock", "lock")
            assert FakeKnob.active
            assert await hass.config_entries.async_unload(entry.entry_id)
            assert not FakeKnob.active
            print("HA setup, entities, actions and unload passed")
        await hass.async_stop(force=True)


asyncio.run(main())
