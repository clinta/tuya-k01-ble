import asyncio
import struct
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from bleak.backends.device import BLEDevice
from bleak.exc import BleakError

from custom_components.k01_ble.tuya_ble.const import TuyaBLECode
from knob import K01, Profile, connect, history, main


class CommandTests(unittest.TestCase):
    def test_disable_uses_expired_schedule(self):
        with (
            patch("sys.argv", ["knob", "disable", "2"]),
            patch("knob.time.time", return_value=1800000000),
            patch("knob.run") as run,
        ):
            main()
        args = run.await_args.args[0]
        self.assertEqual((args.command, args.member), ("schedule", 2))
        self.assertEqual(args.window, (1800000000 - 90000, 1800000000 - 86400))


class KnobTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.data = {
            "address": "00:11:22:33:44:55",
            "product_id": "jy0o3mwz",
            "category": "jtmspro",
            "device_id": "a" * 16,
            "local_key": "b" * 16,
            "uuid": "c" * 16,
        }
        profile = Profile(self.data)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = history(Path(directory.name) / "test.sqlite3")
        self.addCleanup(self.db.close)
        self.lock = K01(profile, BLEDevice(profile.address, "TY", None), self.db)

    def test_device_info_cipher_compatibility(self):
        # Frame produced by 0.1.1 with a synthetic key and fixed IV.
        self.lock._uses_fd50_channel = True
        self.lock._login_key = bytes(range(16))
        code = TuyaBLECode.FUN_SENDER_DEVICE_INFO
        data = bytes.fromhex("00f3")
        frame = bytes.fromhex(
            "00212004101112131415161718191a1b1c1d1e1f002ac6a5ef0ac6842afb01293d9b07ae"
        )
        with patch("secrets.token_bytes", return_value=bytes(range(16, 32))):
            self.assertEqual(self.lock._build_packets(1, code, data), [frame])
        self.lock._handle_command_or_response = Mock()
        self.lock._input_buffer = bytearray(frame[3:])
        self.lock._parse_input()
        self.lock._handle_command_or_response.assert_called_once_with(1, 0, code, data)

    async def test_settings(self):
        self.lock._send_packet = AsyncMock()
        for action, value, frame in [
            ("delay", 1800, "2402000400000708"),
            ("volume", "normal", "1f04000101"),
            ("dnd", "off", "4c01000100"),
            ("auto-lock", "on", "2101000101"),
            ("lock", None, "2e01000101"),
        ]:
            with self.subTest(action=action):
                await self.lock.command(action, value)
                self.lock._send_packet.assert_awaited_with(
                    TuyaBLECode.FUN_SENDER_DPS_V4, bytes.fromhex("0000000001" + frame)
                )

    def test_reports(self):
        for frame, dp, value in [
            ("000000002180002402000400000005", 36, 5),
            ("000000000880002f01000100", 47, False),
            ("000000000880000802000400000064", 8, 100),
        ]:
            self.lock._parse_datapoints_v4(bytes.fromhex(frame))
            self.assertEqual(self.lock.datapoints[dp].value, value)

    def test_k01_variants(self):
        for product in ("jy0o3mwz", "a0wnqgxs", "cckgvpnn"):
            profile = Profile({**self.data, "product_id": product})
            self.assertEqual(
                "reverse_lock" in profile.status_fields, product != "a0wnqgxs"
            )
            self.assertEqual("unlocked" in profile.status_fields, product != "a0wnqgxs")
            with self.assertRaises(ValueError):
                Profile({**self.data, "product_id": product, "category": "unknown"})

    def test_bad_profile(self):
        for field in ("address", "local_key", "product_id", "ble_unlock_check"):
            with self.subTest(field=field), self.assertRaises(ValueError):
                Profile({**self.data, field: "invalid"})

    async def test_wrong_device(self):
        with self.assertRaises(ValueError):
            await Profile(self.data).get_device_credentials("11:22:33:44:55:66")

    async def test_cache(self):
        self.lock._send_response = AsyncMock()
        frame = bytes.fromhex("000000000c0000016b1cc2130c02000400000000")
        code = TuyaBLECode.FUN_RECEIVE_TIME_DP_V4
        for seq in (1, 2):
            self.lock._handle_command_or_response(seq, 0, code, frame)
        await asyncio.sleep(0)
        self.assertEqual(
            self.db.execute("SELECT * FROM events").fetchall(),
            [(0x6B1CC213, 12, 0, "device")],
        )
        self.lock._send_response.assert_awaited_with(code, frame[:7] + bytes(1), 2)

    async def test_bad_time_report_is_not_acknowledged(self):
        self.lock._send_response = AsyncMock()
        self.lock._handle_command_or_response(
            1, 0, TuyaBLECode.FUN_RECEIVE_TIME_DP_V4, bytes(8)
        )
        await asyncio.sleep(0)
        self.assertIsNotNone(self.lock.log_error)
        self.lock._send_response.assert_not_awaited()

    async def test_members(self):
        self.lock.raw = AsyncMock()
        for reply in ("000000030201", "000105030300", "0102"):
            self.lock.replies.put_nowait((54, bytes.fromhex(reply)))
        self.assertEqual(await self.lock.fingerprints(), {0: (2, True), 5: (3, False)})
        self.lock.raw.assert_awaited_once_with(54, b"\x03")

    async def test_incomplete_sync(self):
        self.lock.raw = AsyncMock()
        self.lock.replies.put_nowait((54, b"\x01\x01"))
        with self.assertRaisesRegex(ValueError, "Incomplete"):
            await self.lock.fingerprints()

    async def test_enrollment_requires_new_valid_slot(self):
        self.lock.raw = AsyncMock()
        self.lock.fingerprints = AsyncMock(return_value={0: (2, True)})
        for dp in ("03ff0002000000", "03ff0002000000"):
            self.lock.replies.put_nowait((1, bytes.fromhex(dp)))
        self.assertEqual(await self.lock.enroll(2, {}), 0)
        with self.assertRaisesRegex(ValueError, "unconfirmed"):
            await self.lock.enroll(2, {0: (2, True)})

    async def test_scoped_deletion(self):
        self.lock.raw = AsyncMock()
        self.lock.fingerprints = AsyncMock(return_value={})
        before = {0: (2, True)}
        with self.assertRaises(ValueError):
            await self.lock.revoke(3, 0, before)
        self.lock.raw.assert_not_called()
        request = bytes.fromhex("030000020001")
        self.lock.replies.put_nowait((2, request + b"\xff"))
        await self.lock.revoke(2, 0, before)
        self.lock.raw.assert_awaited_once_with(2, request)

    async def test_clock_reply(self):

        self.lock._client = Mock(is_connected=True)
        self.lock._send_packet_while_connected = AsyncMock(return_value=True)
        code = TuyaBLECode.FUN_RECEIVE_TIME1_REQ
        stamp = b"1797040000000"
        summer = datetime(2026, 7, 1, tzinfo=timezone(timedelta(hours=-4)))
        with patch("custom_components.k01_ble.driver.datetime") as clock:
            clock.now.return_value.astimezone.return_value = summer
            await self.lock._send_response(code, stamp + struct.pack(">h", -500), 42)
        self.lock._send_packet_while_connected.assert_awaited_once_with(
            code, stamp + struct.pack(">h", -400), 42, False
        )
        self.assertTrue(self.lock.clock_sent.is_set())

    async def test_disconnected_clock_request(self):
        self.lock._send_packet_while_connected = AsyncMock()
        await self.lock._send_response(TuyaBLECode.FUN_RECEIVE_TIME1_REQ, bytes(15), 42)
        self.lock._send_packet_while_connected.assert_not_called()
        self.assertFalse(self.lock.clock_sent.is_set())

    async def test_disconnect_during_clock_reply(self):
        self.lock._client = Mock(is_connected=True)
        self.lock._send_packet_while_connected = AsyncMock(side_effect=BleakError())
        await self.lock._send_response(TuyaBLECode.FUN_RECEIVE_TIME1_REQ, bytes(15), 42)
        self.assertFalse(self.lock.clock_sent.is_set())

    async def test_failed_handshake_releases_proxy_slot(self):
        client = AsyncMock(is_connected=True)
        self.lock._select_characteristics = Mock()
        self.lock._send_packet_while_connected = AsyncMock(side_effect=BleakError())
        with patch(
            "custom_components.k01_ble.tuya_ble.tuya_ble.establish_connection",
            return_value=client,
        ) as connect_once:
            with self.assertRaises(BleakError):
                await self.lock._ensure_connected()
            await self.lock.stop()
        connect_once.assert_awaited_once()
        client.disconnect.assert_awaited_once()

    async def test_slow_proxy_does_not_block_other_knobs(self):
        profile = Profile({**self.data, "address": "00:11:22:33:44:66"})
        other = K01(profile, BLEDevice(profile.address, "TY", None), self.db)
        waiting = asyncio.Event()
        release = asyncio.Event()

        async def connect_proxy(_, device, *args, **kwargs):
            if device.address == self.lock.address:
                waiting.set()
                await release.wait()
            raise BleakError("End simulated connection")

        with patch(
            "custom_components.k01_ble.tuya_ble.tuya_ble.establish_connection",
            side_effect=connect_proxy,
        ):
            slow = asyncio.create_task(self.lock._ensure_connected())
            try:
                await asyncio.wait_for(waiting.wait(), 1)
                with self.assertRaises(BleakError):
                    await asyncio.wait_for(other._ensure_connected(), 1)
            finally:
                release.set()
                with self.assertRaises(BleakError):
                    await slow

    async def test_initial_connection_retries_with_new_scan(self):
        args = Mock(command="members", verbose=False, value=None)
        first = AsyncMock(log_error=None)
        first.update.side_effect = BleakError("lost during setup")
        second = AsyncMock(log_error=None)
        second.fingerprints.return_value = {}
        for lock in (first, second):
            lock.register_callback = Mock()
        with (
            patch(
                "knob.BleakScanner.find_device_by_address", side_effect=["old", "new"]
            ) as scan,
            patch("knob.K01", side_effect=[first, second]) as make,
            patch("builtins.print"),
        ):
            await connect(args, "address", None, self.db)
        self.assertEqual(scan.await_count, 2)
        self.assertEqual(make.call_args.args[1], "new")
        first.stop.assert_awaited_once()
        second.stop.assert_awaited_once()
        second.fingerprints.assert_awaited_once()

    async def test_no_retry_after_write(self):
        args = Mock(command="revoke", member=99, slot=1, verbose=False, value=None)
        lock = AsyncMock(log_error=None)
        lock.register_callback = Mock()
        lock.revoke.side_effect = BleakError("lost after write")
        with (
            patch(
                "knob.BleakScanner.find_device_by_address", return_value="device"
            ) as scan,
            patch("knob.K01", return_value=lock),
            self.assertRaises(BleakError),
        ):
            await connect(args, "address", None, self.db)
        scan.assert_awaited_once()
        lock.revoke.assert_awaited_once()
        lock.stop.assert_awaited_once()

    async def test_schedule_matches_smart_life(self):
        self.lock._send_packet = AsyncMock()
        self.lock.clock_sent.set()
        # Two writes preceded the schedule in the phone session.
        self.lock.write_number = 2
        for start, end, hex_frame in [
            (
                int(datetime.fromisoformat("2026-12-12T23:26:00-05:00").timestamp()),
                int(datetime.fromisoformat("2026-12-13T00:26:00-05:00").timestamp()),
                "00000000030300001900000002ff6b1e1e586b1e2c68000000000000000000000000",
            ),
            (
                0x386CD300,
                0x72BC9B7F,
                "00000000040300001900000002ff386cd30072bc9b7f000000000000000000000000",
            ),
        ]:
            self.lock.replies.put_nowait((3, bytes.fromhex("00000002ff00ff")))
            await self.lock.schedule(2, start, end, {1: (2, True)})
            self.lock._send_packet.assert_awaited_with(
                TuyaBLECode.FUN_SENDER_DPS_V4, bytes.fromhex(hex_frame)
            )

    async def test_schedule_rejection(self):
        self.lock.raw = AsyncMock()
        self.lock.clock_sent.set()
        with self.assertRaisesRegex(ValueError, "No fingerprint"):
            await self.lock.schedule(2, 10, 20, {0: (1, True)})
        self.lock.raw.assert_not_awaited()
        self.lock.replies.put_nowait((3, bytes.fromhex("00000002ff0000")))
        with self.assertRaisesRegex(ValueError, "rejected"):
            await self.lock.schedule(2, 10, 20, {1: (2, True)})

    async def test_access_send_enforces_boundary_without_reconnect(self):
        phases = []
        self.lock._phase_callback = lambda event, **details: phases.append(
            (event, details)
        )
        self.lock._ensure_connected = AsyncMock(
            side_effect=AssertionError("access_send must not reconnect")
        )
        on_send = Mock()

        # Disconnected link fails before sending and never tries to reconnect.
        with (
            self.lock.access_send(asyncio.get_running_loop().time() + 1, on_send),
            self.assertRaises(BleakError),
        ):
            await self.lock.command("auto-lock", "off")
        self.lock._ensure_connected.assert_not_awaited()
        on_send.assert_not_called()

        # Setup connected + paired lock.
        client = AsyncMock(is_connected=True)
        self.lock._client = client
        self.lock._is_paired = True
        self.lock._session_key = bytes(range(16))
        self.lock._characteristic_write = "write-uuid"

        # Expired deadline while waiting on _operation_lock aborts before on_send
        # and does not leak the lock.
        await self.lock._operation_lock.acquire()
        try:
            with (
                self.lock.access_send(
                    asyncio.get_running_loop().time() + 0.02, on_send
                ),
                self.assertRaises(TimeoutError),
            ):
                await self.lock.command("auto-lock", "off")
        finally:
            self.lock._operation_lock.release()
        self.assertFalse(self.lock._operation_lock.locked())
        on_send.assert_not_called()
        client.write_gatt_char.assert_not_awaited()

        # Already-expired deadline before GATT write aborts cleanly.
        with (
            self.lock.access_send(asyncio.get_running_loop().time() - 0.01, on_send),
            self.assertRaises(TimeoutError),
        ):
            await self.lock.command("auto-lock", "off")
        on_send.assert_not_called()
        client.write_gatt_char.assert_not_awaited()

        # Successful send invokes on_send before write_gatt_char and emits tx/ack.
        order = []

        def mark_send():
            order.append("on_send")

        async def fake_write(*args):
            order.append("write")
            for fut in list(self.lock._input_expected_responses.values()):
                if not fut.done():
                    fut.set_result(True)

        client.write_gatt_char.side_effect = fake_write
        with self.lock.access_send(asyncio.get_running_loop().time() + 1, mark_send):
            await self.lock.command("auto-lock", "off")
        self.assertEqual(order[:2], ["on_send", "write"])
        names = [event for event, _ in phases]
        self.assertIn("tx", names)
        self.assertIn("ack", names)

        # Unacknowledged access command raises TimeoutError.
        with (
            patch.object(
                self.lock, "_send_packet_while_connected", AsyncMock(return_value=False)
            ),
            self.lock.access_send(asyncio.get_running_loop().time() + 1, on_send),
            self.assertRaises(TimeoutError),
        ):
            await self.lock.command("auto-lock", "off")

        # Unexpected disconnect emits a phase event.
        self.lock._disconnected(client)
        self.assertEqual(phases[-1][0], "disconnected")
        self.assertFalse(phases[-1][1]["expected"])
