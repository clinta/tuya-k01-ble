import argparse
import asyncio
import json
import logging
import os
import re
import sqlite3
import sys
import time
from contextlib import closing
from datetime import UTC, datetime
from getpass import getpass
from pathlib import Path

from bleak import BleakClient, BleakScanner
from bleak.exc import BleakError

from custom_components.k01_ble.driver import (
    EVENTS,
    K01,
    PERMANENT,
    VOLUME,
    Profile,
    expired_window,
    parse_window,
    status_points,
)
from custom_components.k01_ble.tuya_ble.const import (
    CHARACTERISTIC_NOTIFY_FD50,
    CHARACTERISTIC_WRITE_FD50,
)
from custom_components.k01_ble.tuya_ble.exceptions import TuyaBLEError

CONFIG = Path.home() / ".config/bt-doorknob"
FD50 = "0000fd50-0000-1000-8000-00805f9b34fb"


def history(path):
    path.touch(mode=0o600, exist_ok=True)
    if path.stat().st_mode & 0o077:
        raise ValueError("History file must be private")
    db = sqlite3.connect(path, isolation_level=None)
    db.execute(
        "CREATE TABLE IF NOT EXISTS events (stamp REAL, dp INTEGER, value INTEGER, source TEXT, PRIMARY KEY(stamp,dp,value))"
    )
    db.execute(
        "CREATE TABLE IF NOT EXISTS names (member INTEGER PRIMARY KEY, name TEXT)"
    )
    return db


def show_logs(db, limit):
    for stamp, dp, value, source in db.execute(
        "SELECT * FROM events ORDER BY stamp DESC LIMIT ?", (limit,)
    ):
        print(
            json.dumps(
                {
                    "time": datetime.fromtimestamp(stamp, UTC).isoformat(),
                    "event": EVENTS[dp],
                    "value": value,
                    "source": source,
                }
            )
        )


async def run(args):
    if args.command == "scan":
        devices = await BleakScanner.discover(timeout=8, return_adv=True)
        for address, (_, adv) in devices.items():
            if FD50 in adv.service_uuids or FD50 in adv.service_data:
                print(
                    json.dumps(
                        {"address": address, "rssi": adv.rssi, "name": adv.local_name}
                    )
                )
        return

    if args.command == "probe":
        address = args.address.upper()
    else:
        path = CONFIG / f"{args.name}.json"
        if args.command == "add":
            data = {
                field: input(field + ": ").strip()
                for field in ("address", "product_id", "category", "device_id", "uuid")
            }
            data["local_key"] = getpass("local_key: ")
            data["ble_unlock_check"] = getpass("ble_unlock_check (optional): ")
            Profile(data)
            CONFIG.mkdir(mode=0o700, parents=True, exist_ok=True)
            with os.fdopen(
                os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w"
            ) as f:
                json.dump(data, f)
            print(f"Added {args.name}")
            return
        if path.stat().st_mode & 0o077:
            raise ValueError(f"Profile must be private. Run chmod 600 {path}")
        profile = Profile(json.loads(path.read_text()))
        address = profile.address
        if args.command == "unlock" and not profile.credentials.ble_unlock_check:
            raise ValueError("Profile lacks ble_unlock_check")
    if args.command == "probe":
        await connect(args, address, None, None)
        return
    with closing(history(CONFIG / f"{profile.credentials.device_id}.sqlite3")) as db:
        if args.command == "logs" and args.local:
            show_logs(db, args.limit)
        elif args.command == "label":
            if args.label:
                db.execute(
                    "INSERT OR REPLACE INTO names VALUES (?,?)",
                    (args.member, args.label),
                )
            else:
                db.execute("DELETE FROM names WHERE member=?", (args.member,))
        else:
            await connect(args, address, profile, db)


async def connect(args, address, profile, db):
    started = time.monotonic()

    async def discover():
        device = await BleakScanner.find_device_by_address(address, timeout=60)
        if not device:
            raise ValueError(
                "No advertisement in 60s. Check range and close Smart Life."
            )
        if args.verbose:
            print(
                f"Discovered after {time.monotonic() - started:.1f}s", file=sys.stderr
            )
        return device

    if args.command == "probe":
        async with BleakClient(await discover()) as client:
            service = client.services.get_service(FD50)
            if not service or not all(
                service.get_characteristic(c)
                for c in (CHARACTERISTIC_WRITE_FD50, CHARACTERISTIC_NOTIFY_FD50)
            ):
                raise ValueError("Tuya FD50 characteristics missing")
            print(
                json.dumps(
                    {"address": address, "service": FD50, "transport": "Tuya BLE"}
                )
            )
        return

    reports = {}
    snapshot = asyncio.Event()
    confirmed = asyncio.Event()
    expected = {
        "unlock": ("unlocked", True),
        "lock": ("unlocked", False),
        "auto-lock": ("auto_lock", args.value == "on"),
        "delay": ("delay_seconds", args.value),
        "volume": ("volume", args.value),
        "dnd": ("do_not_disturb", args.value == "on"),
    }.get(args.command)

    def report(points):
        previous = reports.copy()
        for point in points:
            if (
                args.command == "watch"
                and point.id in EVENTS
                and isinstance(point.value, int)
            ):
                print(
                    json.dumps({"event": EVENTS[point.id], "value": point.value}),
                    flush=True,
                )
        for key, value in status_points(points):
            reports[key] = value
            if expected == (key, value):
                confirmed.set()
        if profile.status_fields <= reports.keys():
            snapshot.set()
        if args.command == "watch" and reports != previous:
            print(json.dumps(reports), flush=True)

    # Only retry discovery and the initial status exchange. A write may
    # have taken effect even if its response was lost.
    for attempt in range(2):
        lock = K01(profile, await discover(), db)
        lock.register_callback(report)
        try:
            await lock.initialize()
            async with asyncio.timeout(30):
                await lock.update()
            break
        except (BleakError, TimeoutError) as error:
            await lock.stop()
            if attempt or lock.log_error:
                raise
            print(
                f"Initial connection failed ({type(error).__name__}). Scanning again.",
                file=sys.stderr,
            )
            reports.clear()
            snapshot.clear()
            confirmed.clear()
        except BaseException:
            await lock.stop()
            raise
    try:
        if args.verbose:
            print(
                f"Authenticated after {time.monotonic() - started:.1f}s",
                file=sys.stderr,
            )
        if args.command == "clock":
            try:
                await asyncio.wait_for(lock.clock_sent.wait(), 5)
            except TimeoutError:
                raise ValueError("No clock reply sent on this connection") from None
            print(
                json.dumps({"sent": lock.clock_time.isoformat(timespec="milliseconds")})
            )
            return
        if args.command in ("members", "enroll", "schedule", "revoke"):
            slots = await lock.fingerprints()
            if args.command == "members":
                names = dict(db.execute("SELECT member,name FROM names"))
                members = {m: [] for m in names}
                for slot, (member, valid) in sorted(slots.items()):
                    members.setdefault(member, []).append(
                        {"slot": slot, "valid": valid}
                    )
                print(
                    json.dumps(
                        [
                            {
                                "member": m,
                                "name": names.get(m),
                                "fingerprints": members[m],
                            }
                            for m in sorted(members)
                        ]
                    )
                )
            elif args.command == "schedule":
                await lock.schedule(args.member, *args.window, slots)
                print(json.dumps({"member": args.member, "acknowledged": True}))
            elif args.command == "enroll":

                def progress(stage, count, result):
                    if stage == 0:
                        message = f"Touch and lift the same finger {count} times."
                    else:
                        message = (
                            "Incomplete scan, try again." if result else f"Scan {count}"
                        )
                    print(message, file=sys.stderr, flush=True)

                slot = await lock.enroll(args.member, slots, progress)
                print(json.dumps({"member": args.member, "enrolled": slot}))
            else:
                await lock.revoke(args.member, args.slot, slots)
                print(json.dumps({"member": args.member, "revoked": args.slot}))
            await asyncio.sleep(0.5)
            return
        if args.command == "logs":
            async with asyncio.timeout(90):
                await asyncio.sleep(5)
                while time.monotonic() - lock.last_event < 4:
                    await asyncio.sleep(1)
            show_logs(db, args.limit)
            return
        if args.command == "status":
            try:
                await asyncio.wait_for(snapshot.wait(), 10)
            except TimeoutError:
                missing = sorted(profile.status_fields - reports.keys())
                print("Missing reports: " + ", ".join(missing), file=sys.stderr)
            await asyncio.sleep(0.4)
        elif expected:
            await asyncio.sleep(1)
            confirmed.clear()
            async with asyncio.timeout(15):
                await lock.command(args.command, args.value)
                await confirmed.wait()
                await asyncio.sleep(0.5)
                if reports[expected[0]] != expected[1]:
                    raise ValueError(
                        "Knob state changed during confirmation. Check status."
                    )
        elif args.command == "watch":
            await asyncio.sleep(args.seconds)

        if not reports:
            raise ValueError("No recognized status reported")
        if args.command != "watch":
            print(
                json.dumps({expected[0]: reports[expected[0]]} if expected else reports)
            )
    finally:
        await lock.stop()
        if lock.log_error:
            raise ValueError(f"Failed to save a device report: {lock.log_error}")


def main():
    parser = argparse.ArgumentParser(
        prog="knob", description="Direct Tuya FD50 Bluetooth control"
    )
    parser.add_argument("-n", "--name", default="desk", type=str)
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="show BLE connection timing on stderr",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("add", help="save credentials for a new profile")
    sub.add_parser("scan")
    sub.add_parser("probe").add_argument("address")
    parser.set_defaults(value=None)
    sub.add_parser("status")
    sub.add_parser("clock", help="connect and verify that a time reply was sent")
    sub.add_parser("members", help="sync fingerprint slots and show local names")
    disable = sub.add_parser(
        "disable",
        help="replace member access with an expired window, keeping fingerprints",
        description="Set an expired access window. Restore with schedule MEMBER_ID --permanent or a new window.",
    )
    disable.add_argument("member", type=int, metavar="MEMBER_ID")
    for name in ("label", "enroll", "schedule", "revoke"):
        command = sub.add_parser(name)
        command.add_argument("member", type=int, metavar="MEMBER_ID")
        if name == "schedule":
            group = command.add_mutually_exclusive_group(required=True)
            group.add_argument("--permanent", action="store_true")
            group.add_argument(
                "--window",
                nargs=2,
                metavar=("START", "END"),
                help="ISO 8601 timestamps with UTC offsets",
            )
        if name == "label":
            command.add_argument("label", help="local name, empty string to clear")
        if name == "revoke":
            command.add_argument("slot", type=int)
            command.add_argument(
                "--confirm",
                required=True,
                action="store_true",
                help="permanently remove this fingerprint",
            )
    logs = sub.add_parser("logs", help="collect pending events and show newest first")
    logs.add_argument("--local", action="store_true", help="skip Bluetooth sync")
    logs.add_argument("--limit", type=int, default=100)
    sub.add_parser("lock")
    sub.add_parser("unlock")
    for action in ("auto-lock", "dnd"):
        sub.add_parser(action).add_argument("value", choices=["on", "off"])
    sub.add_parser("volume").add_argument("value", choices=VOLUME)
    sub.add_parser("delay").add_argument("value", type=int, metavar="SECONDS")
    sub.add_parser("watch").add_argument("--seconds", type=int, default=60)
    args = parser.parse_args()
    if hasattr(args, "member") and not 1 <= args.member <= 100:
        parser.error("Member ID must be 1–100")
    if args.command == "disable":
        args.command = "schedule"
        args.window = expired_window()
    elif args.command == "schedule":
        if args.permanent:
            args.window = PERMANENT
        else:
            try:
                args.window = parse_window(*args.window)
            except (ValueError, OverflowError, OSError):
                parser.error(
                    "Use increasing ISO timestamps with offsets, whole seconds and a future end"
                )
    if args.command == "revoke" and not 0 <= args.slot <= 254:
        parser.error("Fingerprint slot must be 0–254")
    if args.command == "logs" and args.limit < 1:
        parser.error("Limit must be positive")
    if args.command == "delay" and not 1 <= args.value <= 1800:
        parser.error("Delay must be 1–1800 seconds")
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", args.name):
        parser.error("Invalid profile name")
    if args.command == "watch" and args.seconds <= 0:
        parser.error("Watch duration must be positive")
    logging.getLogger("custom_components.k01_ble.tuya_ble.tuya_ble").setLevel(
        logging.CRITICAL
    )
    try:
        asyncio.run(run(args))
    except TimeoutError:
        sys.exit("Timed out waiting for the knob. Check device state before retrying.")
    except (BleakError, TuyaBLEError) as error:
        sys.exit(
            f"Bluetooth operation failed ({type(error).__name__}). Check state before retrying."
        )
    except (OSError, ValueError, KeyError, sqlite3.Error) as error:
        sys.exit(str(error))
    except EOFError:
        sys.exit("Incomplete profile")
    except KeyboardInterrupt:
        sys.exit(130)


if __name__ == "__main__":
    main()
