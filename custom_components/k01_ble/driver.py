import asyncio
import base64
import re
import sqlite3
import struct
import time
from contextlib import contextmanager
from datetime import datetime

from bleak.exc import BleakError

from .tuya_ble import TuyaBLEDevice, TuyaBLEDeviceCredentials
from .tuya_ble.const import (
    TuyaBLECode,
)
from .tuya_ble.exceptions import TuyaBLEError

VOLUME = ("mute", "normal")
FIELDS = {
    8: "battery_percent",
    31: "volume",
    33: "auto_lock",
    36: "delay_seconds",
    32: "reverse_lock",
    47: "unlocked",
    76: "do_not_disturb",
}


EVENTS = {12: "fingerprint", 19: "bluetooth", 21: "alarm", 62: "remote"}


class K01(TuyaBLEDevice):
    def __init__(self, profile, device, db=None, *, event_callback=None, timezone=None):
        super().__init__(profile, device)
        self.db = db
        self.event_callback = event_callback
        self.timezone = timezone
        self.replies = asyncio.Queue()
        self.write_number = 0
        self.last_event = 0
        self.log_error = None
        self.clock_sent = asyncio.Event()
        self.clock_time = None
        self._send_options = None

    @contextmanager
    def access_send(self, deadline, on_send=None):
        """Enforce a pre-send deadline without reconnecting during an access write."""
        previous = self._send_options
        self._send_options = (deadline, on_send)
        try:
            yield
        finally:
            self._send_options = previous

    @property
    def connected(self):
        return bool(self._client and self._client.is_connected and self._is_paired)

    async def _send_response(self, code, data, response_to):
        if code not in (
            TuyaBLECode.FUN_RECEIVE_TIME1_REQ,
            TuyaBLECode.FUN_RECEIVE_TIME2_REQ,
        ):
            return await super()._send_response(code, data, response_to)
        # Tuya encodes the current UTC offset in hundredths of an hour.
        # The upstream standard-time offset misses daylight saving time.
        now = datetime.now().astimezone(self.timezone)
        offset = int(now.utcoffset().total_seconds() / 36)
        data = data[:-2] + struct.pack(">h", offset)
        if not self._client or not self._client.is_connected:
            return
        try:
            sent = await self._send_packet_while_connected(
                code, data, response_to, False
            )
        except (BleakError, TimeoutError):
            # A disconnect can race the background reply. Keep schedule writes blocked.
            return
        if sent:
            self.clock_time = now
            self.clock_sent.set()

    def _handle_command_or_response(self, seq_num, response_to, code, data):
        # The upstream parser treats timestamped records as ordinary status
        # packets. K01 uses a Tuya time field following the V4 header.
        if code not in (
            TuyaBLECode.FUN_RECEIVE_DP_V4,
            TuyaBLECode.FUN_RECEIVE_TIME_DP_V4,
        ):
            return super()._handle_command_or_response(seq_num, response_to, code, data)
        timed = code == TuyaBLECode.FUN_RECEIVE_TIME_DP_V4
        try:
            if timed:
                timestamp, offset = self._parse_timestamp(data, 7)
                data = data[:7] + data[offset:]
            else:
                timestamp = time.time()
            decoded = self._decode_fd50_v4_report(data)
            if not decoded:
                if timed:
                    raise ValueError("Invalid timed report")
                return
            for dp, _, value in decoded:
                if dp in EVENTS and isinstance(value, int):
                    event = (timestamp, dp, value, "device" if timed else "live")
                    if self.event_callback:
                        self.event_callback(*event)
                    else:
                        self.db.execute(
                            "INSERT OR IGNORE INTO events VALUES (?, ?, ?, ?)", event
                        )
                    self.last_event = time.monotonic()
                if dp in (1, 2, 3, 54) and isinstance(value, bytes):
                    self.replies.put_nowait((dp, value))
            self._parse_datapoints_v4(data)
        except (ValueError, TuyaBLEError, sqlite3.Error) as error:
            self.log_error = error
            return
        if not data[5] & 0x80:
            asyncio.create_task(self._send_response(code, data[:7] + b"\x00", seq_num))

    async def raw(self, dp, value):
        self.write_number += 1
        payload = struct.pack(">BIBBH", 0, self.write_number, dp, 0, len(value)) + value
        await self._send_packet(TuyaBLECode.FUN_SENDER_DPS_V4, payload)

    async def schedule(self, member, start, end, slots):
        if not any(owner == member for owner, _ in slots.values()):
            raise ValueError("No fingerprint on this knob for that member")
        await asyncio.wait_for(self.clock_sent.wait(), 5)
        # K01 Smart Life DP 3 uses a 25-byte value, including 12 trailing zeros.
        header = bytes([0, 0, 0, member, 255])
        async with asyncio.timeout(15):
            await self.raw(3, header + struct.pack(">II12x", start, end))
            while True:
                dp, value = await self.replies.get()
                if dp == 3 and value[:5] == header and len(value) == 7:
                    if value[6] != 255:
                        raise ValueError(f"Schedule rejected (code {value[6]})")
                    return

    async def fingerprints(self):
        packets = {}
        async with asyncio.timeout(15):
            await self.raw(54, b"\x03")
            while True:
                dp, data = await self.replies.get()
                if dp != 54:
                    continue
                if len(data) < 2:
                    raise ValueError("Truncated fingerprint sync")
                stage, index = data[:2]
                if stage == 1:
                    if set(packets) != set(range(index)):
                        raise ValueError("Incomplete fingerprint sync")
                    break
                if stage != 0 or len(data[2:]) % 4:
                    raise ValueError("Unexpected fingerprint sync format")
                packets[index] = data[2:]
        slots = {}
        for packet in packets.values():
            for slot, kind, member, valid in struct.iter_unpack("BBBB", packet):
                if kind != 3 or valid not in (0, 1) or slot in slots:
                    raise ValueError("Unexpected fingerprint entry")
                slots[slot] = (member, bool(valid))
        return slots

    async def enroll(self, member, before, progress=None):
        # Permanent, ordinary member. The reader assigns the hardware slot.
        start = (
            bytes([3, 0, 0, member, 255])
            + bytes.fromhex("386cd30072bc9b7f")
            + bytes(13)
        )
        async with asyncio.timeout(15):
            await self.raw(1, start)
        try:
            async with asyncio.timeout(75):
                while True:
                    dp, data = await self.replies.get()
                    if dp != 1 or len(data) < 7 or data[0] != 3 or data[3] != member:
                        continue
                    stage, count, result = data[1], data[5], data[6]
                    if stage in (0, 252) and progress:
                        progress(stage, count, result)
                    elif stage in (253, 254):
                        raise ValueError(
                            f"Enrollment failed or canceled (code {result})"
                        )
                    elif stage == 255:
                        break
        except (TimeoutError, asyncio.CancelledError) as error:
            async with asyncio.timeout(5):
                await self.raw(1, start[:1] + b"\xfe" + start[2:])
            if isinstance(error, asyncio.CancelledError):
                raise
        after = await self.fingerprints()
        added = [
            slot
            for slot in after.keys() - before.keys()
            if after[slot] == (member, True)
        ]
        if len(added) != 1:
            raise ValueError("Enrollment unconfirmed. Check members before retrying.")
        return added[0]

    async def revoke(self, member, slot, before):
        if before.get(slot, (None,))[0] != member:
            raise ValueError("Fingerprint does not belong to this member")
        request = bytes([3, 0, 0, member, slot, 1])
        async with asyncio.timeout(15):
            await self.raw(2, request)
            while True:
                dp, data = await self.replies.get()
                if dp == 2 and data[:6] == request and len(data) >= 7:
                    if data[6] != 255:
                        raise ValueError(f"Deletion failed (code {data[6]})")
                    break
        if slot in await self.fingerprints():
            raise ValueError("Fingerprint still present")

    def _parse_datapoints_v4(self, data):
        self._parse_fd50_v4_report(data)

    async def command(self, action, value):
        if action == "unlock":
            payload = self._build_raykube_unlock_v4_data()
        else:
            dp, kind, number = {
                "lock": (46, 1, 1),
                "auto-lock": (33, 1, value == "on"),
                "delay": (36, 2, value),
                "volume": (31, 4, value == "normal"),
                "dnd": (76, 1, value == "on"),
            }[action]
            raw = number.to_bytes(4 if kind == 2 else 1, "big")
            payload = bytes([0, 0, 0, 0, 1, dp, kind, 0, len(raw)]) + raw
        if self._send_options is not None:
            deadline, on_send = self._send_options
            if not self.connected:
                raise BleakError("K01 disconnected before sending")
            ok = await self._send_packet_while_connected(
                TuyaBLECode.FUN_SENDER_DPS_V4,
                payload,
                0,
                True,
                deadline=deadline,
                on_send=on_send,
            )
            if not ok:
                raise TimeoutError("Timed out waiting for K01 command acknowledgement")
            return
        await self._send_packet(TuyaBLECode.FUN_SENDER_DPS_V4, payload)


class Profile:
    def __init__(self, data):
        if (
            data["product_id"] not in {"jy0o3mwz", "a0wnqgxs", "cckgvpnn"}
            or data["category"] != "jtmspro"
        ):
            raise ValueError("Unsupported K01 product or category.")
        if not re.fullmatch(r"[A-Za-z0-9]{16}", data["device_id"]):
            raise ValueError("Invalid device ID")
        self.status_fields = set(FIELDS.values())
        if data["product_id"] == "a0wnqgxs":
            # Its routine status reply omits motor state and volume, even
            # though Tuya lists both in the cloud schema.
            self.status_fields = {
                "battery_percent",
                "auto_lock",
                "delay_seconds",
                "do_not_disturb",
            }
        self.address = data["address"].upper()
        if not re.fullmatch(r"(?:[0-9A-F]{2}:){5}[0-9A-F]{2}", self.address):
            raise ValueError("Invalid Bluetooth address")
        if not all(
            isinstance(data[key], str) and len(data[key]) == 16
            for key in ("uuid", "local_key", "device_id")
        ):
            raise ValueError("Expected 16-character UUID, local key and device ID")
        if (
            data.get("ble_unlock_check")
            and len(base64.b64decode(data["ble_unlock_check"], validate=True)) != 19
        ):
            raise ValueError("Invalid ble_unlock_check")
        self.credentials = TuyaBLEDeviceCredentials(
            data["uuid"],
            data["local_key"],
            data["device_id"],
            data["category"],
            data["product_id"],
            None,
            None,
            None,
            data.get("ble_unlock_check"),
            data.get("sec_key"),
        )

    async def get_device_credentials(
        self, address, force_update=False, save_data=False
    ):
        if address.upper() != self.address:
            raise ValueError("Bluetooth address does not match profile")
        return self.credentials


PERMANENT = (0x386CD300, 0x72BC9B7F)


def expired_window():
    end = int(time.time()) - 86400
    return end - 3600, end


def status_points(points):
    for point in points:
        if point.id in FIELDS and isinstance(point.value, int):
            value = point.value
            if point.id == 31 and value in (0, 1):
                value = VOLUME[value]
            yield FIELDS[point.id], value


def parse_window(start, end):
    dates = [datetime.fromisoformat(v) for v in (start, end)]
    if any(d.tzinfo is None or d.microsecond for d in dates):
        raise ValueError("Use whole seconds with an explicit UTC offset")
    window = tuple(int(d.timestamp()) for d in dates)
    if (
        not 0 < window[0] < window[1] <= 0xFFFFFFFF
        or window[1] <= time.time()
        or window == PERMANENT
    ):
        raise ValueError("Invalid access window")
    return window
