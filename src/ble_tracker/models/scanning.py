"""Individual iBeacon samples and per-window measurements."""

from collections import defaultdict, deque
from dataclasses import dataclass, field
from statistics import median
from time import monotonic
from typing import Any


@dataclass(frozen=True)
class Sample:
    beacon_id: str
    measured_power: int
    rssi: int
    received: float = field(default_factory=monotonic, compare=False)


class ScanRow(dict[str, Any]):
    """Keep monotonic sample times local, outside the serialized telemetry."""

    def __init__(self, samples: deque[Sample]):
        last = samples[-1]
        uuid, major, minor = last.beacon_id.split(":")
        signal = float(median(s.rssi for s in samples))
        super().__init__(
            beacon_id=last.beacon_id,
            uuid=uuid,
            major=int(major),
            minor=int(minor),
            measured_power=last.measured_power,
            rssi=last.rssi,
            median_rssi=signal,
            filtered_rssi=signal,
            sample_count=len(samples),
        )
        self.samples = samples


class Window:
    def __init__(self):
        self.addresses: set[str] = set()
        self.advertisements = 0
        self.values: dict[str, deque[Sample]] = defaultdict(lambda: deque(maxlen=512))

    def add(self, sample: Sample):
        if sample.beacon_id not in self.values and len(self.values) >= 512:
            return
        self.values[sample.beacon_id].append(sample)

    def rows(self) -> list[dict[str, Any]]:
        return [ScanRow(samples) for samples in self.values.values()]
