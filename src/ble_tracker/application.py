"""Gateway lifecycle and bounded communication between acquisition and delivery."""

import argparse
import asyncio
import json
import logging
import signal
import sys
from dataclasses import asdict, replace
from importlib.metadata import version
from pathlib import Path
from time import monotonic
from typing import Any

import psutil
from bleak.exc import BleakError

from .bluetooth import Scanner
from .commands import parse_command
from .config import Config, ConfigError, Policy, load_config
from .context import generate_trace_id, timestamp, trace_id_context
from .database import Store
from .logging import LogService
from .mqtt import Broker, envelope, log_topics
from .tracking import Tracker

log = logging.getLogger(__name__)


class Gateway:
    def __init__(self, config: Config, store: Store, broker: Broker | None):
        self.config = config
        self.store = store
        self.broker = broker
        self.policy = config.policy
        self.changed = asyncio.Event()
        self.policy_lock = asyncio.Lock()
        self.scanner = Scanner(config.source == "simulated", scan_top_n=config.logging.scan_top_n)
        self.tracker = Tracker()
        self.latest: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=1)
        self.latest_ready = asyncio.Event()
        self.outbox_ready = asyncio.Event()

    def apply_policy(self, policy: Policy):
        self.policy = policy
        self.scanner.set_exclusions(policy.excluded_uuids)
        for key in list(self.tracker.states):
            if key.partition(":")[0] in self.scanner.excluded_uuids:
                del self.tracker.states[key]
        self.changed.set()

    async def process(self, rows: list[dict[str, Any]]):
        now = timestamp()
        events = self.tracker.update(rows, self.policy, monotonic(), now)
        if events:
            packets = [
                envelope(self.config.client.gateway_id, self.config.client.site_id, "beacon.event", event)
                for event in events
            ]
            await self.store.call(self.store.record, packets)
            self.outbox_ready.set()
        if self.broker:
            if self.latest.full():
                self.latest.get_nowait()
                self.latest.task_done()
            self.latest.put_nowait(self.broker.message("beacon.telemetry", rows))
            self.latest_ready.set()

    async def acquisition(self):
        retry = 1
        while True:
            if self.policy.mode == "command":
                self.tracker.pause(monotonic())
                self.changed.clear()
                await self.changed.wait()
                continue
            window_trace = generate_trace_id()
            try:
                async with self.scanner.lease():
                    while self.policy.mode == "auto":
                        with trace_id_context.set(window_trace):
                            policy = self.policy
                            rows = await self.scanner.collect(policy.window_seconds)
                            async with self.policy_lock:
                                if self.policy != policy:
                                    self.tracker.pause(monotonic())
                                    window_trace = generate_trace_id()
                                    continue
                                await self.process(rows)
                            retry = 1
                            window_trace = generate_trace_id()
            except (OSError, BleakError, RuntimeError) as exc:
                self.tracker.pause(monotonic())
                with trace_id_context.set(window_trace):
                    reason = getattr(getattr(exc, "reason", None), "name", type(exc).__name__)
                    log.warning(
                        "Scanner unavailable (%s), retry in %s s",
                        reason,
                        retry,
                        extra={"error_type": type(exc).__name__},
                    )
                await asyncio.sleep(retry)
                retry = min(60, retry * 2)

    async def telemetry(self, broker: Broker):
        while True:
            await self.latest_ready.wait()
            await broker.connected.wait()
            if not broker.connected.is_set():
                continue
            self.latest_ready.clear()
            packet = self.latest.get_nowait()
            try:
                # A window may have been queued offline before a policy change.
                excluded = self.scanner.excluded_uuids
                if excluded:
                    packet["data"] = [
                        row for row in packet["data"] if row["beacon_id"].partition(":")[0] not in excluded
                    ]
                if not await broker.publish("telemetry", packet) and self.latest.empty():
                    self.latest.put_nowait(packet)
                    self.latest_ready.set()
                    await asyncio.sleep(1)
            finally:
                self.latest.task_done()

    async def drain(self, broker: Broker):
        delay = 1
        while True:
            await broker.connected.wait()
            self.outbox_ready.clear()
            item = await self.store.call(self.store.next_pending)
            if item is None:
                await self.outbox_ready.wait()
                continue
            with trace_id_context.set(item["trace_id"]):
                event_id = item["data"]["event_id"]
                await self.store.call(self.store.delivery, event_id, False)
                if await broker.publish("events", item):
                    await self.store.call(self.store.delivery, event_id, True)
                    delay = 1
                else:
                    await asyncio.sleep(delay)
                    delay = min(60, delay * 2)

    async def status(self) -> dict[str, Any]:
        return {
            "online": True,
            "scanner_active": self.scanner.healthy,
            "mode": self.policy.mode,
            "excluded_uuid_count": len(self.policy.excluded_uuids),
            "source": self.config.source,
            "cpu_percent": psutil.cpu_percent(),
            "memory_percent": psutil.virtual_memory().percent,
            "dropped_commands": self.broker.dropped if self.broker else 0,
            "pending_events": await self.store.call(self.store.pending_count),
        }

    async def heartbeat(self, broker: Broker):
        while True:
            await broker.connected.wait()
            broker.reconnected.clear()
            await broker.publish("status", broker.message("gateway.status", await self.status()))
            try:
                await asyncio.wait_for(broker.reconnected.wait(), 60)
            except TimeoutError:
                pass

    async def dispatch(self, broker: Broker, payload: bytes, correlation: bytes | None):
        try:
            command = parse_command(payload, self.policy, self.config.mqtt.command_timeout_seconds)
        except ValueError, TypeError, RecursionError, OverflowError:
            log.warning("Invalid or expired command")
            return
        with trace_id_context.set(command.trace_id):
            log.info("Command received", extra={"request_id": command.request_id})
            async with self.policy_lock:
                durations = self.tracker.durations(monotonic()) if command.policy else None
                claimed = await self.store.call(self.store.claim, command.request_id, command.policy, durations)
                if claimed and command.policy:
                    self.apply_policy(command.policy)
            data = None
            result = "ok"
            if not claimed:
                result = "duplicate"
            elif command.policy:
                data = asdict(self.policy)
            elif command.name == "status":
                data = await self.status()
            else:
                try:
                    data = await self.scanner.collect(command.duration)
                except BleakError, OSError, RuntimeError:
                    log.warning("Manual scan unavailable")
                    result = "unavailable"
            response = broker.message("command.response", data)
            response.update(request_id=command.request_id, command=command.name, result=result)
            await broker.publish("responses", response, correlation)

    async def commands(self, broker: Broker):
        while True:
            payload, correlation = await broker.receive()
            try:
                await self.dispatch(broker, payload, correlation)
            finally:
                broker.inbox.task_done()

    async def maintain_database(self):
        next_cleanup = 0.0
        try:
            while True:
                if monotonic() >= next_cleanup:
                    await self.store.call(self.store.cleanup)
                    next_cleanup = monotonic() + 86400
                await asyncio.sleep(60)
                await self.checkpoint()
        finally:
            await self.checkpoint()

    async def checkpoint(self):
        durations = self.tracker.durations(monotonic())
        if durations:
            await self.store.call(self.store.checkpoint, durations)

    async def serve(self, stop: asyncio.Event, logs: LogService):
        self.apply_policy(await self.store.call(self.store.policy))
        self.tracker.restore(await self.store.call(self.store.active_sessions), monotonic())
        log.info(
            "Scan mode=%s | window=%ds | top_n=%d | excluded_uuids=%d",
            self.policy.mode,
            self.policy.window_seconds,
            self.config.logging.scan_top_n,
            len(self.policy.excluded_uuids),
        )
        async with asyncio.TaskGroup() as group:
            tasks = [
                group.create_task(self.acquisition()),
                group.create_task(logs.maintain()),
                group.create_task(self.maintain_database()),
            ]
            if self.broker:
                tasks.extend(
                    [
                        group.create_task(self.telemetry(self.broker)),
                        group.create_task(self.drain(self.broker)),
                        group.create_task(self.heartbeat(self.broker)),
                        group.create_task(self.commands(self.broker)),
                    ]
                )
            await stop.wait()
            for task in tasks:
                task.cancel()


async def run(config: Config, logs: LogService, *, once: bool, offline: bool, migrate_only: bool):
    simulated = config.source == "simulated"
    release = version("ble-beacon-tracking-system")
    log.info(
        "BLE Beacon Tracking System v%s | Gateway=%s | site=%s | source=%s | profile=%s",
        release,
        config.client.gateway_id,
        config.client.site_id,
        config.source,
        config.mqtt.profile,
        extra={
            "event": "gateway.starting",
            "version": release,
            "site_id": config.client.site_id,
            "source": config.source,
            "profile": config.mqtt.profile,
        },
    )
    reason = None
    if once:
        reason = "--once"
    elif migrate_only:
        reason = "--migrate-only"
    elif offline:
        reason = "--offline"
    if reason:
        log.info("MQTT disabled (%s)", reason, extra={"event": "mqtt.disabled"})
        prefix = f"{config.mqtt.topics.prefix}/{config.client.site_id}/{config.client.gateway_id}"
        log_topics(prefix, enabled=False)
    if once:
        scanner = Scanner(simulated, scan_top_n=config.logging.scan_top_n)
        policy = config.policy
        if (config.root / config.database.path).is_file():
            store = Store(config)
            try:
                await store.open()
                policy = await store.call(store.policy)
            finally:
                await store.close()
        scanner.set_exclusions(policy.excluded_uuids)
        with trace_id_context.set(generate_trace_id()):
            rows = await scanner.collect(policy.window_seconds)
            print(json.dumps(envelope(config.client.gateway_id, config.client.site_id, "beacon.telemetry", rows)))
        return
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    if sys.platform != "win32":
        loop.add_signal_handler(signal.SIGTERM, stop.set)
    store = Store(config)
    broker = None
    try:
        await store.open()
        if migrate_only:
            return
        if reason is None:
            broker = Broker(config)
            broker.start()
        await Gateway(config, store, broker).serve(stop, logs)
    finally:
        try:
            if broker:
                await broker.close()
        finally:
            await store.close()


def main() -> int:
    parser = argparse.ArgumentParser(prog="ble-tracker")
    parser.add_argument("--config", type=Path, default=Path("config/app-config.toml"))
    parser.add_argument("--root", type=Path, help="Base for certificate, database and log paths")
    parser.add_argument("--source", choices=("ble", "simulated"))
    parser.add_argument("--offline", action="store_true", help="Disable the MQTT connection")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="Print one local window without connecting to MQTT")
    mode.add_argument("--migrate-only", action="store_true", help="Upgrade the SQLite database and exit")
    args = parser.parse_args()
    with trace_id_context.set(generate_trace_id()):
        try:
            config = load_config(args.config, args.root)
            if args.source:
                config = replace(config, source=args.source)
            logs = LogService(config.logging, config.root, config.client.gateway_id)
        except ConfigError as exc:
            print(f"Cannot load configuration ({args.config}). {exc}", file=sys.stderr)
            return 2
        except (OSError, ValueError, TypeError) as exc:
            print(
                f"Cannot load configuration ({type(exc).__name__}). Check TOML, paths and permissions.", file=sys.stderr
            )
            return 2
        try:
            asyncio.run(run(config, logs, once=args.once, offline=args.offline, migrate_only=args.migrate_only))
        except KeyboardInterrupt:
            pass
        except BleakError as exc:
            reason = getattr(getattr(exc, "reason", None), "name", type(exc).__name__)
            log.error("Bluetooth scan failed (%s)", reason)
            return 1
        except Exception as exc:  # noqa: BLE001 - never expose credentials from third-party exception text
            log.error("Gateway stopped due to %s", type(exc).__name__, extra={"error_type": type(exc).__name__})
            return 1
        finally:
            log.info("Gateway stopped")
            logs.close()
    return 0
