"""Exercise the actual Home Assistant proxy selector without a Bluetooth radio."""

import asyncio
from time import monotonic
from unittest.mock import patch

import bleak_retry_connector as connector
from bleak.backends.device import BLEDevice
from bleak.backends.scanner import AdvertisementData
from habluetooth.base_scanner import BaseHaScanner
from habluetooth.central_manager import set_manager
from habluetooth.manager import BluetoothManager
from habluetooth.models import HaBluetoothConnector
from habluetooth.scanner_device import BluetoothScannerDevice
from habluetooth.usage import install_multiple_bleak_catcher

ADDRESS = "AA:BB:CC:DD:EE:FF"


async def main():
    # HA wraps the Bleak client before loading integrations. Use the same
    # order so that the test exercises HA's real backend and slot selection.
    install_multiple_bleak_catcher()
    from custom_components.k01_ble.coordinator import (
        AccessClient,
        MultiProxyAccessClient,
        ProxyClient,
        WeakSignalAccessClient,
        WeakSignalProxyClient,
    )

    class Manager(BluetoothManager):
        def _discover_service_info(self, service_info):
            raise AssertionError("Test must not scan for devices")

        def async_scanner_devices_by_address(self, address, connectable):
            assert address == ADDRESS and connectable
            return paths

        def async_scanner_by_source(self, source):
            return scanners[source]

    class Backend:
        def __init__(self, device, **kwargs):
            self.source = device.details["source"]
            self.is_connected = False

        async def connect(self, *args, **kwargs):
            attempts.append(self.source)
            if len(attempts) < len(expected):
                await asyncio.Event().wait()
            self.is_connected = True

    class Scanner(BaseHaScanner):
        @property
        def discovered_device_timestamps(self):
            return {ADDRESS: monotonic() - (60 if alternate == "stale" else 2)}

    for client_class in (
        AccessClient,
        WeakSignalAccessClient,
        MultiProxyAccessClient,
        ProxyClient,
        WeakSignalProxyClient,
    ):
        for alternate, expected in (
            ("free", ["primary", "fallback"]),
            ("busy", ["primary", "primary"]),
            ("absent", ["primary", "primary"]),
            ("third", ["primary", "fallback", "third"]),
            ("penalized", ["fallback", "primary"]),
            ("stale", ["fallback", "third"]),
            ("occupied", ["fallback", "third"]),
        ):
            manager = Manager()
            set_manager(manager)
            attempts = []
            paths = []
            scanners = {}
            for source, signal in (("primary", -82), ("fallback", -92), ("third", -96)):
                if source == "third" and alternate in ("free", "busy", "absent"):
                    continue
                if source == "fallback" and alternate == "absent":
                    continue
                available = not (
                    (source == "fallback" and alternate == "busy")
                    or (source == "primary" and alternate == "occupied")
                )
                scanner = Scanner(
                    source,
                    source,
                    HaBluetoothConnector(Backend, source, lambda free=available: free),
                    True,
                )
                if source == "primary" and alternate in (
                    "penalized",
                    "stale",
                    "occupied",
                ):
                    # Reproduce HA ranking a formerly unreliable but strong
                    # proxy below two weaker routes.
                    for _ in range(7):
                        scanner._add_connecting(ADDRESS)
                        scanner._finished_connecting(ADDRESS, False)
                scanners[source] = scanner
                device = BLEDevice(ADDRESS, "Desk", {"source": source})
                adv = AdvertisementData("Desk", {}, {}, [], None, signal, ())
                paths.append(BluetoothScannerDevice(scanner, device, adv))

            with (
                patch.object(client_class, "attempt_timeout", 0.02),
                patch.object(connector, "get_connected_devices", return_value=[]),
                patch.object(connector, "wait_for_disconnect", return_value=None),
            ):
                async with asyncio.timeout(1):
                    client = await connector.establish_connection(
                        client_class,
                        paths[0].ble_device,
                        "Desk",
                        use_services_cache=False,
                    )
            assert client.is_connected
            assert attempts == expected, attempts
            assert all(s.connections_in_progress() == 0 for s in scanners.values())
    print(
        "HA proxy retry, slot availability, signal recency and failure history passed"
    )


if __name__ == "__main__":
    asyncio.run(main())
