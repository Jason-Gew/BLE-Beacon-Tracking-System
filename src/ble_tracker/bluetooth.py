"""Single-loop BLE acquisition with shared automatic and on-demand windows."""

import asyncio
import logging
import struct
from collections import defaultdict, deque
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from statistics import median
from time import monotonic
from typing import Any
from uuid import UUID

from bleak import BleakScanner
from bleak.backends.device import BLEDevice
from bleak.backends.scanner import AdvertisementData

from .config import DEMO_BEACON

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Sample:
    beacon_id: str
    measured_power: int
    rssi: int


def parse_ibeacon(manufacturer_data: dict[int, bytes], rssi: int) -> Sample | None:
    data = manufacturer_data.get(0x004C)
    if data is None or len(data) != 23 or not data.startswith(b"\x02\x15") or not -127 <= rssi <= 20:
        return None
    raw_uuid, major, minor, power = struct.unpack_from(">16sHHb", data, 2)
    return Sample(f"{UUID(bytes=raw_uuid)}:{major}:{minor}", power, rssi)


class Window:
    def __init__(self):
        self.addresses: set[str] = set()
        self.advertisements = 0
        self.values: dict[str, deque[int]] = defaultdict(lambda: deque(maxlen=512))
        self.last: dict[str, Sample] = {}

    def add(self, sample: Sample):
        if sample.beacon_id not in self.last and len(self.last) >= 512:
            return
        self.values[sample.beacon_id].append(sample.rssi)
        self.last[sample.beacon_id] = sample

    def rows(self) -> list[dict[str, Any]]:
        rows = []
        for key, sample in self.last.items():
            uuid, major, minor = key.split(":")
            rows.append(
                {
                    "beacon_id": key,
                    "uuid": uuid,
                    "major": int(major),
                    "minor": int(minor),
                    "measured_power": sample.measured_power,
                    "rssi": sample.rssi,
                    "filtered_rssi": float(median(self.values[key])),
                    "sample_count": len(self.values[key]),
                }
            )
        return rows

    def log_summary(self, rows: list[dict[str, Any]], duration_ms: int, top_n: int):
        if not log.isEnabledFor(logging.INFO):
            return
        # Snapshot only requested fields before the tracker updates the filtered values.
        fields = ("uuid", "major", "minor", "rssi", "sample_count")
        ranked = sorted(rows, key=lambda r: (-r["rssi"], r["beacon_id"]))[:top_n] if top_n else []
        top = [{key: row[key] for key in fields} for row in ranked]
        log.info(
            "Scan completed | BLE devices=%d | advertisements=%d | iBeacons=%d | %d ms",
            len(self.addresses),
            self.advertisements,
            len(rows),
            duration_ms,
            extra={
                "event": "scan.completed",
                "device_count": len(self.addresses),
                "advertisement_count": self.advertisements,
                "beacon_count": len(rows),
                "duration_ms": duration_ms,
                "top_beacons": top,
            },
        )


class Scanner:
    def __init__(self, simulated: bool, factory: Callable = BleakScanner, *, scan_top_n: int = 20):
        self.simulated = simulated
        self.scan_top_n = scan_top_n
        self.excluded_uuids: frozenset[str] = frozenset()
        self.factory = factory
        self._lock = asyncio.Lock()
        self._users = 0
        self._radio: BleakScanner | None = None
        self._demo: asyncio.Task | None = None
        self._windows: set[Window] = set()
        self.healthy = False

    def set_exclusions(self, uuids: tuple[str, ...]):
        self.excluded_uuids = frozenset(uuids)
        for window in self._windows:
            for key in list(window.last):
                if key.partition(":")[0] in self.excluded_uuids:
                    del window.last[key]
                    del window.values[key]

    def _discovered(self, device: BLEDevice, adv: AdvertisementData):
        sample = parse_ibeacon(adv.manufacturer_data, adv.rssi)
        self._receive(device.address, sample)

    def _receive(self, address: str, sample: Sample | None):
        for window in self._windows:
            window.addresses.add(address)
            window.advertisements += 1
            if sample and sample.beacon_id.partition(":")[0] not in self.excluded_uuids:
                window.add(sample)

    async def _simulate(self):
        n = 0
        while True:
            # Generate one repeatable arrival and departure every 50 seconds.
            if n % 100 < 48:
                self._receive("simulated", Sample(DEMO_BEACON, -65, -57 + n % 5))
            n += 1
            await asyncio.sleep(0.5)

    async def _start(self):
        if self.simulated:
            self._demo = asyncio.create_task(self._simulate())
        else:
            radio: BleakScanner = self.factory(detection_callback=self._discovered)
            async with asyncio.timeout(12):
                await radio.start()
            self._radio = radio
        self.healthy = True

    async def _stop(self):
        self.healthy = False
        if self._demo:
            self._demo.cancel()
            await asyncio.gather(self._demo, return_exceptions=True)
            self._demo = None
        if self._radio:
            radio, self._radio = self._radio, None
            async with asyncio.timeout(8):
                await radio.stop()

    @asynccontextmanager
    async def lease(self) -> AsyncIterator[None]:
        async with self._lock:
            if not self.healthy:
                await self._start()
            self._users += 1
        try:
            yield
        finally:
            async with self._lock:
                self._users -= 1
                if self._users == 0:
                    await self._stop()

    async def collect(self, seconds: float) -> list[dict[str, Any]]:
        async with self.lease():
            window = Window()
            self._windows.add(window)
            started = monotonic()
            try:
                await asyncio.sleep(seconds)
            finally:
                self._windows.remove(window)
            elapsed = round((monotonic() - started) * 1000)
            if not self.simulated and not window.advertisements:
                # A disconnected adapter may silently stop delivering advertisements.
                # Verify a fresh start before interpreting an empty window as absence.
                async with self._lock:
                    await self._stop()
                    await self._start()
            if not self.healthy:
                raise RuntimeError("Scanner unavailable")
            rows = window.rows()
            window.log_summary(rows, elapsed, self.scan_top_n)
            return rows
