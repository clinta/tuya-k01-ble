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
        _SESSION_TRACE,
        AccessClient,
        MultiProxyAccessClient,
        ProxyClient,
        SessionTrace,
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

    # Scoped avoid_proxies skips the avoided proxy when alternatives exist,
    # wraps back to it if all alternatives fail, and falls back immediately
    # when the avoided proxy is the only free one.
    alternate = "free"
    for mode, expected in (
        ("redirect", ["fallback"]),
        ("wrap", ["fallback", "third", "primary"]),
        ("only_free", ["primary"]),
    ):
        manager = Manager()
        set_manager(manager)
        attempts = []
        paths = []
        scanners = {}
        routes = (
            (("primary", -76),)
            if mode == "only_free"
            else (("primary", -76), ("fallback", -86), ("third", -92))
        )
        for source, signal in routes:
            scanner = Scanner(
                source,
                source,
                HaBluetoothConnector(Backend, source, lambda: True),
                True,
            )
            scanners[source] = scanner
            device = BLEDevice(ADDRESS, "Desk", {"source": source})
            adv = AdvertisementData("Desk", {}, {}, [], None, signal, ())
            paths.append(BluetoothScannerDevice(scanner, device, adv))
        trace = SessionTrace(
            "Desk", "auto-lock=on", avoid_proxies=frozenset({"primary"})
        )
        token = _SESSION_TRACE.set(trace)
        try:
            with (
                patch.object(ProxyClient, "attempt_timeout", 0.02),
                patch.object(ProxyClient, "weak_attempt_timeout", 0.02),
                patch.object(connector, "get_connected_devices", return_value=[]),
                patch.object(connector, "wait_for_disconnect", return_value=None),
            ):
                async with asyncio.timeout(1):
                    client = await connector.establish_connection(
                        ProxyClient,
                        paths[0].ble_device,
                        "Desk",
                        use_services_cache=False,
                    )
        finally:
            _SESSION_TRACE.reset(token)
        assert client.is_connected
        assert attempts == expected, (mode, attempts)
        assert trace.proxy_source == expected[-1]
        assert all(s.connections_in_progress() == 0 for s in scanners.values())

    # AccessClient boosts the per-attempt timeout when HA selects a weak
    # (<= -80 dBm) proxy with <= 2 active proxies, while keeping the shorter
    # timeout on a strong proxy or when >= 3 fresh proxies can rotate.
    class SlowBackend:
        def __init__(self, device, **kwargs):
            self.source = device.details["source"]
            self.is_connected = False

        async def connect(self, *args, **kwargs):
            attempts.append(self.source)
            await asyncio.sleep(0.06 if self.source in slow_sources else 0.01)
            self.is_connected = True

    for scenario, routes, slow_sources, penalize_primary, expected in (
        (
            "weak_boosted_2_proxies",
            (("primary", -75), ("fallback", -88)),
            {"fallback"},
            True,
            ["fallback"],
        ),
        (
            "weak_not_boosted_3_proxies",
            (("primary", -75), ("fallback", -88), ("third", -92)),
            {"fallback", "primary"},
            True,
            ["fallback", "primary", "third"],
        ),
        (
            "strong_not_boosted",
            (("primary", -75), ("fallback", -88)),
            {"primary"},
            False,
            ["primary", "fallback"],
        ),
    ):
        manager = Manager()
        set_manager(manager)
        attempts = []
        paths = []
        scanners = {}
        for source, signal in routes:
            scanner = Scanner(
                source,
                source,
                HaBluetoothConnector(SlowBackend, source, lambda: True),
                True,
            )
            if source == "primary" and penalize_primary:
                for _ in range(7):
                    scanner._add_connecting(ADDRESS)
                    scanner._finished_connecting(ADDRESS, False)
            scanners[source] = scanner
            device = BLEDevice(ADDRESS, "Desk", {"source": source})
            adv = AdvertisementData("Desk", {}, {}, [], None, signal, ())
            paths.append(BluetoothScannerDevice(scanner, device, adv))
        trace = SessionTrace(
            "Desk",
            "auto-lock=off",
            access=True,
            deadline=asyncio.get_running_loop().time() + 1.0,
        )
        token = _SESSION_TRACE.set(trace)
        try:
            with (
                patch.object(AccessClient, "attempt_timeout", 0.03),
                patch.object(AccessClient, "weak_attempt_timeout", 0.12),
                patch.object(connector, "get_connected_devices", return_value=[]),
                patch.object(connector, "wait_for_disconnect", return_value=None),
            ):
                async with asyncio.timeout(1):
                    client = await connector.establish_connection(
                        AccessClient,
                        paths[0].ble_device,
                        "Desk",
                        use_services_cache=False,
                    )
        finally:
            _SESSION_TRACE.reset(token)
        assert client.is_connected
        assert attempts == expected, (scenario, attempts)
        assert trace.opened_proxy == expected[-1]
        assert trace.failed_proxies == set(expected[:-1])
        assert all(s.connections_in_progress() == 0 for s in scanners.values())

    # Prefer fresh proxies (<= FRESH_ADV_SECONDS) over stale ghost routes even
    # when the stale route has a stronger RSSI, falling back to stale proxies
    # only after fresh proxies fail.
    class AgeScanner(BaseHaScanner):
        def __init__(self, age, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._age = age

        @property
        def discovered_device_timestamps(self):
            return {ADDRESS: monotonic() - self._age}

    manager = Manager()
    set_manager(manager)
    attempts = []
    expected = ["fresh1", "fresh2", "ghost"]
    paths = []
    scanners = {}
    for source, signal, age in (
        ("ghost", -82, 160),
        ("fresh1", -90, 3),
        ("fresh2", -95, 5),
    ):
        scanner = AgeScanner(
            age,
            source,
            source,
            HaBluetoothConnector(Backend, source, lambda: True),
            True,
        )
        scanners[source] = scanner
        device = BLEDevice(ADDRESS, "Desk", {"source": source})
        adv = AdvertisementData("Desk", {}, {}, [], None, signal, ())
        paths.append(BluetoothScannerDevice(scanner, device, adv))
    trace = SessionTrace("Desk", "auto-lock=off", access=True)
    token = _SESSION_TRACE.set(trace)
    try:
        with (
            patch.object(AccessClient, "attempt_timeout", 0.02),
            patch.object(AccessClient, "weak_attempt_timeout", 0.02),
            patch.object(connector, "get_connected_devices", return_value=[]),
            patch.object(connector, "wait_for_disconnect", return_value=None),
        ):
            async with asyncio.timeout(1):
                client = await connector.establish_connection(
                    AccessClient,
                    paths[0].ble_device,
                    "Desk",
                    use_services_cache=False,
                )
    finally:
        _SESSION_TRACE.reset(token)
    assert client.is_connected
    assert attempts == expected, attempts
    assert all(s.connections_in_progress() == 0 for s in scanners.values())

    print(
        "HA proxy retry, slot availability, signal recency, failure history, "
        "avoid_proxies, freshness preference and per-route weak timeout passed"
    )


if __name__ == "__main__":
    asyncio.run(main())
