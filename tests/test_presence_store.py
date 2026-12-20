import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from alembic import command
from alembic.config import Config as MigrationConfig
from sqlalchemy import select, text

from ble_tracker.config import DEMO_BEACON, Policy
from ble_tracker.models import Outbox
from ble_tracker.services.database import Store
from ble_tracker.services.gateway import Gateway
from ble_tracker.services.mqtt import envelope
from ble_tracker.utils.context import generate_trace_id, timestamp, trace_id_context

OTHER = "00000000-0000-4000-8000-000000000002:1:500"
ADAPTIVE = Policy(tracking_strategy="adaptive", enter_windows=1)


def stamp(t):
    return (
        (datetime(2026, 1, 1, tzinfo=UTC) + timedelta(seconds=t))
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def reading(key):
    return {"beacon_id": key, "rssi": -57, "median_rssi": -60, "filtered_rssi": -60, "sample_count": 2}


async def process(gateway, t, *keys):
    with (
        patch("ble_tracker.services.gateway.monotonic", return_value=t),
        patch("ble_tracker.services.gateway.timestamp", return_value=stamp(t)),
    ):
        await gateway.process([reading(key) for key in keys])


def report(db):
    return list(db.execute(text("select * from session_report order by entered_at")).mappings())


def packets(db):
    return [item.payload["data"] for item in db.scalars(select(Outbox).order_by(text("rowid")))]


@pytest.mark.parametrize(("gap", "short"), [(30, True), (31, False)])
async def test_short_return_and_durable_events(store, private, gap, short):
    gateway = Gateway(replace(private, policy=ADAPTIVE), store, None)
    await process(gateway, 0, DEMO_BEACON)
    await process(gateway, 10, DEMO_BEACON)
    await process(gateway, 40)
    await process(gateway, 40 + gap, DEMO_BEACON)
    await process(gateway, 70 + gap)
    a, b = await store.call(report)
    assert a["session_id"] != b["session_id"] and a["short_return"] == 0 and b["short_return"] == short
    assert a["dwell_ms"] == a["estimated_duration_ms"] == 10000
    assert a["duration_ms"] == 40000 and b["dwell_ms"] == 0
    items = await store.call(packets)
    assert [e["action"] for e in items] == ["enter", "exit", "enter", "exit"]
    assert [e["rssi"] for e in items] == [-57, None, -57, None]
    assert [e["short_return"] for e in items] == [False, False, short, short]
    assert items[1]["exit_reason"] == "missing" and items[1]["last_valid_seen_at"] == stamp(10)


async def test_restart_restores_evidence_and_outbox(private):
    cfg = replace(private, policy=replace(ADAPTIVE, enter_windows=2))
    with trace_id_context.set(generate_trace_id()):
        store = Store(cfg)
        await store.open()
        try:
            gateway = Gateway(cfg, store, None)
            for t in [0, 5, 15]:
                await process(gateway, t, DEMO_BEACON)
            pending = await store.call(store.next_pending)
            assert pending
        finally:
            await store.close()

        store = Store(cfg)
        await store.open()
        try:
            restored = Gateway(cfg, store, None)
            restored.tracker.restore(await store.call(store.active_sessions), 100)
            assert await store.call(store.next_pending) == pending
            await process(restored, 120)
            await process(restored, 125, DEMO_BEACON)
            await process(restored, 155)
            (session,) = await store.call(report)
            assert session["first_detected_at"] == stamp(0)
            assert session["last_valid_seen_at"] == stamp(125)
            assert session["estimated_duration_ms"] == 20000
            assert session["duration_ms"] == 45000
            assert session["interrupted"] and session["exit_reason"] == "missing"
            enter, exit_event = await store.call(packets)
            assert enter["rssi"] == -57 and exit_event["rssi"] is None
            assert enter["session_id"] == exit_event["session_id"] == session["session_id"]
            assert exit_event["interrupted"] and exit_event["estimated_duration_ms"] == 20000
        finally:
            await store.close()


async def test_uuid_exclusion_interrupts_and_filters_pending(private, store):
    broker = MagicMock()
    broker.message = lambda kind, data: envelope("gw", "site", kind, data)
    broker.publish = AsyncMock(return_value=True)
    broker.connected = asyncio.Event()
    gateway = Gateway(replace(private, policy=ADAPTIVE), store, broker)
    await process(gateway, 0, DEMO_BEACON, OTHER)
    payload = json.dumps(
        {
            "command": "set_scan_policy",
            "timestamp": timestamp(),
            "request_id": "limit",
            "policy": {"excluded_uuids": [OTHER.split(":")[0]], "missing_timeout_seconds": 35},
        }
    ).encode()
    await gateway.dispatch(broker, payload, None)
    policy = await store.call(store.policy)
    assert policy == gateway.policy and policy.missing_timeout_seconds == 35
    assert "allowed_beacon_ids" not in broker.publish.await_args.args[1]["data"]
    status = await gateway.status()
    assert "allowed_beacon_count" not in status and status["excluded_uuid_count"] == 1
    assert list(gateway.tracker.states) == [DEMO_BEACON]
    assert (await store.call(report))[0]["interrupted"]
    assert len(await store.call(packets)) == 2
    broker.connected.set()
    task = asyncio.create_task(gateway.telemetry(broker))
    try:
        await asyncio.wait_for(gateway.latest.join(), 1)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    (row,) = broker.publish.await_args.args[1]["data"]
    assert row["beacon_id"] == DEMO_BEACON and row["present"]
    policy = replace(policy, excluded_uuids=(DEMO_BEACON.split(":")[0],))
    assert await store.call(store.claim, "exclude", policy)
    assert not await store.call(store.active_sessions)
    assert len(await store.call(packets)) == 2


async def test_migrate_old_database_with_pending_payload(private):
    store = Store(replace(private, policy=ADAPTIVE))
    store.path.parent.mkdir(parents=True, exist_ok=True)
    old_payload = json.dumps({"data": {"event_id": "event"}})
    with store.engine.begin() as conn:
        cfg = MigrationConfig()
        cfg.set_main_option("script_location", str(Path(__file__).parents[1] / "src/ble_tracker/migrations"))
        cfg.attributes["connection"] = conn
        command.upgrade(cfg, "0001_gateway")
        conn.exec_driver_sql(
            "INSERT INTO beacons VALUES (?,?,?,?,?)", (DEMO_BEACON, DEMO_BEACON.split(":")[0], 1, 512, stamp(0))
        )
        conn.exec_driver_sql(
            "INSERT INTO tracking_sessions VALUES (?,?,?,?,?,?,?)",
            ("session", store.scope, DEMO_BEACON, stamp(0), stamp(40), 40000, 0),
        )
        conn.exec_driver_sql(
            "INSERT INTO tracking_sessions VALUES (?,?,?,?,?,?,?)",
            ("back", store.scope, DEMO_BEACON, stamp(70), stamp(95), 25000, 0),
        )
        conn.exec_driver_sql(
            "INSERT INTO tracking_events VALUES (?,?,?,?,?)", ("event", "session", "trace", "exit", stamp(40))
        )
        conn.exec_driver_sql(
            "INSERT INTO mqtt_outbox VALUES (?,?,?,?,?,?,?)",
            ("event", store.scope, "trace", old_payload, 0, stamp(40), None),
        )
        settings = json.dumps({"window_seconds": 4, "allowed_beacon_ids": [OTHER]})
        conn.exec_driver_sql("INSERT INTO scan_policies VALUES (?,?,?,?)", (store.scope, settings, 1, stamp(0)))
    await store.open()
    try:
        policy = await store.call(store.policy)
        assert policy.tracking_strategy == "fixed" and policy.window_seconds == 4
        assert policy.allows(DEMO_BEACON) and policy.allows(OTHER)
        assert await store.call(store.next_pending) == json.loads(old_payload)
        old, back = await store.call(report)
        assert old["estimated_duration_ms"] is None and old["dwell_ms"] == 40000
        assert not old["short_return"] and back["short_return"] and back["dwell_ms"] == 25000
    finally:
        await store.close()


async def test_failed_window_pauses_multiple_sessions(store, private):
    gateway = Gateway(replace(private, policy=ADAPTIVE), store, None)
    await process(gateway, 0, DEMO_BEACON, OTHER)
    with (
        patch("ble_tracker.services.gateway.monotonic", return_value=5),
        patch.object(gateway.scanner, "collect", side_effect=OSError("unavailable")),
    ):
        task = asyncio.create_task(gateway.acquisition())
        try:
            async with asyncio.timeout(1):
                while gateway.tracker.resume_at is None:
                    await asyncio.sleep(0)
            assert gateway.tracker.resume_at == 5
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    await process(gateway, 100)
    assert len(gateway.tracker.states) == 2 and len(await store.call(packets)) == 2
    await process(gateway, 125)
    assert len(await store.call(report)) == 2


@pytest.mark.parametrize("weak", [False, True])
async def test_restart_keeps_remaining_deadline(store, private, weak):
    config = replace(private, policy=ADAPTIVE)
    gateway = Gateway(config, store, None)
    await process(gateway, 0, DEMO_BEACON)
    for t in [5, 10, 15]:
        with (
            patch("ble_tracker.services.gateway.monotonic", return_value=t),
            patch("ble_tracker.services.gateway.timestamp", return_value=stamp(t)),
        ):
            await gateway.process([reading(DEMO_BEACON) | {"median_rssi": -89}] if weak else [])
    restored = Gateway(config, store, None)
    restored.tracker.restore(await store.call(store.active_sessions), 100)
    await process(restored, 200)
    assert len(await store.call(packets)) == 1
    await process(restored, 205 if weak else 215)
    (session,) = await store.call(report)
    assert session["exit_reason"] == ("weak_signal" if weak else "missing")
    assert session["duration_ms"] == (20000 if weak else 30000)
    assert session["dwell_ms"] == 0
