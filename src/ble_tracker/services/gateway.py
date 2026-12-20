"""Coordinate acquisition, tracking, persistence and MQTT delivery."""

import asyncio
import logging
from dataclasses import asdict
from time import monotonic
from typing import Any

import psutil
from bleak.exc import BleakError

from ..config import Config, Policy
from ..utils.context import generate_trace_id, timestamp, trace_id_context
from .bluetooth import Scanner
from .commands import parse_command
from .database import Store
from .logging import LogService
from .mqtt import Broker, envelope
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
        self.scanner.set_exclusions(self.policy.excluded_uuids)
        self.tracker = Tracker()
        self.latest: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=1)
        self.latest_ready = asyncio.Event()
        self.outbox_ready = asyncio.Event()

    def apply_policy(self, policy: Policy):
        if self.policy != policy:
            self.tracker.pause(monotonic())
        self.policy = policy
        self.scanner.set_exclusions(policy.excluded_uuids)
        for key in list(self.tracker.states):
            if not policy.allows(key):
                del self.tracker.states[key]
        self.changed.set()

    async def process(self, rows: list[dict[str, Any]]):
        now = monotonic()
        events = self.tracker.update(rows, self.policy, now, timestamp())
        snapshots = self.tracker.snapshots(now)
        if events or snapshots:
            packets = [
                envelope(self.config.client.gateway_id, self.config.client.site_id, "beacon.event", event)
                for event in events
            ]
            await self.store.call(self.store.record, packets, snapshots)
            if events:
                self.outbox_ready.set()
        if self.broker:
            for row in rows:
                state = self.tracker.states.get(row["beacon_id"])
                row["present"] = bool(state and state.session_id)
            if self.latest.full():
                self.latest.get_nowait()
                self.latest.task_done()
            # Release per-packet samples even if the network is unavailable.
            self.latest.put_nowait(self.broker.message("beacon.telemetry", [dict(row) for row in rows]))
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
            window_start = monotonic()
            try:
                async with self.scanner.lease():
                    while self.policy.mode == "auto":
                        with trace_id_context.set(window_trace):
                            policy = self.policy
                            window_start = monotonic()
                            rows = await self.scanner.collect(policy.window_seconds)
                            async with self.policy_lock:
                                if self.policy != policy:
                                    self.tracker.pause(monotonic())
                                    window_trace = generate_trace_id()
                                    continue
                                if policy.tracking_strategy == "adaptive":
                                    self.tracker.resume(window_start, policy)
                                await self.process(rows)
                            retry = 1
                            window_trace = generate_trace_id()
            except (OSError, BleakError, RuntimeError) as exc:
                self.tracker.pause(window_start)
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
                packet["data"] = [row for row in packet["data"] if self.policy.allows(row["beacon_id"])]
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
            "tracking_strategy": self.policy.tracking_strategy,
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
        snapshots = self.tracker.snapshots(monotonic())
        if snapshots:
            await self.store.call(self.store.checkpoint, snapshots)

    async def serve(self, stop: asyncio.Event, logs: LogService):
        self.apply_policy(await self.store.call(self.store.policy))
        self.tracker.restore(await self.store.call(self.store.active_sessions), monotonic())
        log.info(
            "Scan mode=%s | window=%ds | top_n=%d | excluded_uuids=%d | strategy=%s",
            self.policy.mode,
            self.policy.window_seconds,
            self.config.logging.scan_top_n,
            len(self.policy.excluded_uuids),
            self.policy.tracking_strategy,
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
