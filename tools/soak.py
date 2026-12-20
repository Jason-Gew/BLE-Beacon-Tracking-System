"""Offline soak run. Exercise the scanner, tracker, logs and a disposable SQLite outbox."""

import argparse
import asyncio
import json
import tempfile
from dataclasses import replace
from pathlib import Path
from time import monotonic

import psutil

from ble_tracker.config import Config, Database, Logging, load_config
from ble_tracker.services.database import Store
from ble_tracker.services.gateway import Gateway
from ble_tracker.services.logging import LogService
from ble_tracker.utils.context import generate_trace_id, trace_id_context


class Probe(Gateway):
    def __init__(self, config: Config, store: Store):
        super().__init__(config, store, None)
        self.windows = 0
        self.nonempty = 0
        self.last_sample = monotonic()
        self.longest_gap = 0.0

    async def process(self, rows):
        await super().process(rows)
        now = monotonic()
        self.windows += 1
        self.nonempty += bool(rows)
        self.longest_gap = max(self.longest_gap, now - self.last_sample)
        self.last_sample = now


async def observe(probe: Probe, duration: int, stop: asyncio.Event):
    process = psutil.Process()
    process.cpu_percent()
    start = monotonic()
    while not stop.is_set():
        await asyncio.sleep(max(0, min(60, start + duration - monotonic())))
        elapsed = monotonic() - start
        print(
            json.dumps(
                {
                    "elapsed_seconds": round(elapsed, 1),
                    "windows": probe.windows,
                    "nonempty": probe.nonempty,
                    "longest_gap_seconds": round(max(probe.longest_gap, monotonic() - probe.last_sample), 1),
                    "rss_bytes": process.memory_info().rss,
                    "cpu_percent": process.cpu_percent(),
                    "pending_events": await probe.store.call(probe.store.pending_count),
                    "database_bytes": probe.store.path.stat().st_size,
                }
            ),
            flush=True,
        )
        if elapsed >= duration:
            stop.set()


async def exercise(config: Config, seconds: int) -> int:
    store = Store(config)
    logs = LogService(config.logging, config.root, config.client.gateway_id)
    stop = asyncio.Event()
    probe = Probe(config, store)
    try:
        await store.open()
        async with asyncio.TaskGroup() as group:
            group.create_task(observe(probe, seconds, stop))
            await probe.serve(stop, logs)
        gap = max(probe.longest_gap, monotonic() - probe.last_sample)
        return int(probe.nonempty == 0 or gap > max(30, config.policy.window_seconds * 3))
    finally:
        await store.close()
        logs.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seconds", type=int, default=72 * 3600)
    parser.add_argument("--source", choices=["simulated", "ble"], default="simulated")
    parser.add_argument("--config", type=Path, default=Path("config/private.example.toml"))
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="ble-") as temp, trace_id_context.set(generate_trace_id()):
        cfg = load_config(args.config)
        if cfg.mqtt.profile != "private" or cfg.policy.mode != "auto" or args.seconds <= cfg.policy.window_seconds:
            parser.error("Use a private auto profile and run for more than one window")
        cfg = replace(cfg, source=args.source, root=Path(temp), database=Database(), logging=Logging())
        return asyncio.run(exercise(cfg, args.seconds))


if __name__ == "__main__":
    raise SystemExit(main())
