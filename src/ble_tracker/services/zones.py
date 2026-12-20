"""Estimate zones from time-ordered gateway telemetry."""

from collections.abc import Iterable, Iterator
from datetime import UTC, datetime
from itertools import groupby
from typing import Any


def estimates(
    packets: Iterable[dict[str, Any]],
    zones: dict[str, str],
    window_seconds: int = 5,
    margin_db: int = 4,
    exit_rssi: int = -78,
) -> Iterator[dict[str, Any]]:
    """Compare only simultaneous evidence. A missing gateway cannot keep winning on stale RSSI."""
    previous: dict[tuple[str, str], str] = {}
    last_bucket = None

    def bucket(packet: dict[str, Any]) -> int:
        stamp = datetime.fromisoformat(packet["timestamp"])
        if stamp.tzinfo is None:
            raise ValueError("UTC offset required")
        return int(stamp.timestamp() // window_seconds)

    telemetry = (p for p in packets if p["type"] == "beacon.telemetry")
    for index, group in groupby(telemetry, bucket):
        if last_bucket is not None and index < last_bucket:
            raise ValueError("Telemetry must be ordered by timestamp")
        if last_bucket != index - 1:
            previous.clear()
        last_bucket = index
        latest: dict[tuple[str, str], list[dict[str, Any]]] = {
            (p["site_id"], p["gateway_id"]): p["data"] for p in group
        }
        scores: dict[tuple[str, str], dict[str, float]] = {}
        for (site, gateway), rows in latest.items():
            zone = zones.get(f"{site}/{gateway}", gateway)
            for row in rows:
                if not row["present"] or row["median_rssi"] < exit_rssi:
                    continue
                choices = scores.setdefault((site, row["beacon_id"]), {})
                choices[zone] = max(choices.get(zone, -128), row["filtered_rssi"])

        winners = {}
        for key, choices in sorted(scores.items()):
            ranked = sorted(choices, key=choices.__getitem__, reverse=True)
            best = ranked[0]
            close = len(ranked) > 1 and choices[best] - choices[ranked[1]] < margin_db
            incumbent = previous.get(key)
            if close:
                winner = incumbent if incumbent in choices and choices[best] - choices[incumbent] < margin_db else None
            else:
                winner = best
            if winner is not None:
                winners[key] = winner
            yield {
                "timestamp": datetime.fromtimestamp(index * window_seconds, UTC).isoformat(),
                "site_id": key[0],
                "beacon_id": key[1],
                "zone": winner,
            }
        previous = winners
