import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from paho.mqtt.client import MQTTMessage
from sqlalchemy import func, inspect, select

from ble_tracker.application import run
from ble_tracker.config import DEMO_BEACON, MQTT, TLS, Policy, checked, load_config
from ble_tracker.models import Outbox, TrackingEvent, TrackingSession
from ble_tracker.services.commands import parse_command
from ble_tracker.services.database import Store
from ble_tracker.services.gateway import Gateway
from ble_tracker.services.mqtt import Broker, envelope, tls_context
from ble_tracker.utils.context import generate_trace_id, get_trace_id, timestamp, trace_id_context


def packet(action="enter"):
    event = {
        "session_id": generate_trace_id(),
        "event_id": generate_trace_id(),
        "beacon_id": DEMO_BEACON,
        "action": action,
        "entered_at": timestamp(),
    }
    return envelope("gw-001", "test-region", "beacon.event", event)


def command(**kwargs):
    return json.dumps({"request_id": "one", "command": "scan", "timestamp": timestamp(), **kwargs}).encode()


@pytest.mark.parametrize(
    "fields",
    [
        {"duration": True},
        {"duration": "5"},
        {"duration": 11},
        {"trace_id": "\nbad"},
        {"timestamp": "2000-01-01T00:00:00Z"},
        {"timestamp": None},
        {"command": "shutdown"},
        {"command": "set_scan_policy", "policy": {"mode": "auto", "enter_rssi": -90}},
        {"command": "set_scan_policy", "policy": {"mode": "invalid", "window_seconds": 3}},
        {"command": "set_scan_policy", "policy": {"window_seconds": False}},
        {"command": "set_scan_policy", "policy": {"excluded_uuids": "abc"}},
        {"command": "set_scan_policy", "policy": {"excluded_uuids": [DEMO_BEACON]}},
        {"command": "set_scan_policy", "policy": {"excluded_uuids": [False]}},
        {"command": "show-config"},
        {"request_id": None},
    ],
)
def test_invalid_command(fields):
    with pytest.raises((ValueError, TypeError)):
        parse_command(command(**fields), Policy())


def test_command_timeout_window():
    issued = (datetime.now(UTC) - timedelta(seconds=90)).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    payload = command(command="status", timestamp=issued)
    with pytest.raises(ValueError):
        parse_command(payload, Policy())
    parsed = parse_command(payload, Policy(), 600)
    assert parsed.name == "status"


def test_config_and_tls(public, tmp_path):
    ctx = tls_context(public)
    assert ctx.check_hostname and ctx.minimum_version.name == ctx.maximum_version.name == "TLSv1_3"
    with pytest.raises(FileNotFoundError):
        tls_context(replace(public, mqtt=replace(public.mqtt, tls=TLS(ca_file="missing"))))
    for bad in ({"tls": TLS(enabled=False)}, {"protocol": 4}, {"profile": "private"}):
        with pytest.raises(ValueError):
            checked(MQTT, bad)
    path = tmp_path / "config" / "local.toml"
    path.parent.mkdir()
    path.write_text('[bluetooth]\nsource="ble"\n')
    config = load_config(path)
    assert config.root == tmp_path and config.policy.excluded_uuids == ()
    for bad_config in (
        '[mqtt]\nport="8883"',
        "[mqtt]\ncommand_timeout_seconds=29",
        "[mqtt]\ncommand_timeout_seconds=601",
        '[mqtt.auth]\nmode="mtls"',
        "[unknown]",
        "[logging]\nretention_days=0",
        "[[beacons]]",
        "[bluetooth]\nexcluded_uuids=[]",
    ):
        path.write_text(bad_config)
        with pytest.raises(ValueError):
            load_config(path)


async def test_public_boundary(public):
    broker = Broker(replace(public, source="ble"))
    assert broker.client.on_message is not None
    assert broker.gateway_id == public.client.gateway_id
    assert broker.client_id != public.client.gateway_id
    assert set(broker.publish_topics) == {"telemetry", "events", "status", "responses"}
    message = MQTTMessage(topic=broker.command_topic.encode())
    message.payload = b"{}"
    broker._received(broker.client, None, message)
    await asyncio.sleep(0)
    assert not broker.inbox.empty()
    assert await broker.receive() == (b"{}", None)
    assert not await broker.publish("events", packet())
    assert not await broker.publish("telemetry", broker.message("beacon.telemetry", []))
    await broker.close()


async def test_migration_transaction_retention_and_scope(store, private, public):
    def tables(db):
        return set(inspect(db.connection()).get_table_names())

    assert await store.call(tables) == {
        "beacons",
        "alembic_version",
        "processed_commands",
        "tracking_events",
        "tracking_sessions",
        "mqtt_outbox",
        "scan_policies",
    }
    assert await store.call(lambda db: get_trace_id()) == get_trace_id() and get_trace_id()
    first = packet()
    with pytest.raises(ValueError):
        await store.call(store.record, [first, packet("exit")])
    assert await store.call(store.pending_count) == 0
    assert not await store.call(store.active_sessions)
    first["timestamp"] = "2000-01-01T00:00:00.000Z"
    await store.call(store.record, [first])
    await store.call(store.cleanup)
    assert await store.call(store.next_pending) == first
    assert (await store.call(store.active_sessions))[0][0] == DEMO_BEACON
    for cfg in (public, replace(private, source="ble"), replace(private, mqtt=replace(private.mqtt, broker="another"))):
        other = Store(cfg)
        try:
            await other.open()
            assert not await other.call(other.next_pending)
            assert not await other.call(other.pending_count)
        finally:
            await other.close()
    event_id = first["data"]["event_id"]
    await store.call(store.delivery, event_id, True)

    def expire(db):
        db.get(Outbox, event_id).sent_at = first["timestamp"]

    await store.call(expire)
    await store.call(store.cleanup)
    assert not await store.call(lambda db: db.get(Outbox, event_id))
    assert not await store.call(lambda db: db.get(TrackingEvent, event_id))
    assert await store.call(lambda db: db.scalar(select(func.count()).select_from(TrackingSession))) == 1


async def test_exclusion_persistence_and_active_session(private, capsys):
    cfg = replace(private, source="ble", policy=Policy(enter_windows=1))
    store = Store(cfg)
    broker = MagicMock()
    broker.message = lambda kind, data: envelope("gw", "site", kind, data)
    broker.publish = AsyncMock(return_value=True)
    broker.connected = asyncio.Event()
    gateway = Gateway(cfg, store, broker)
    uuid = "06f62a6d-f66f-88bd-b66e-2b12fd6e96aa"
    key = f"{uuid}:7:8"

    async def update(request_id, **settings):
        payload = command(command="set_scan_policy", policy=settings, request_id=request_id)
        await gateway.dispatch(broker, payload, None)

    await store.open()
    try:
        with trace_id_context.set(generate_trace_id()):
            await gateway.process([{"beacon_id": key, "filtered_rssi": -55}])
        assert (await store.call(store.active_sessions))[0][0] == key
        await update("exclude", excluded_uuids=[uuid.upper(), uuid])
        assert gateway.scanner.excluded_uuids == {uuid}
        assert key not in gateway.tracker.states
        assert not await store.call(store.active_sessions)
        assert await store.call(store.pending_count) == 1
        await update("exclude", excluded_uuids=[])
        assert broker.publish.await_args.args[1]["result"] == "duplicate"
        await update("window", window_seconds=2)
        assert (await store.call(store.policy)).excluded_uuids == (uuid,)
        broker.connected.set()
        task = asyncio.create_task(gateway.telemetry(broker))
        try:
            await asyncio.wait_for(gateway.latest.join(), 1)
            assert broker.publish.await_args.args[1]["data"] == []
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        async def collect(scanner, seconds):
            assert seconds == 2 and scanner.excluded_uuids == {uuid}
            return []

        with patch("ble_tracker.application.Scanner.collect", collect):
            await run(cfg, MagicMock(), once=True, offline=True, migrate_only=False)
        assert json.loads(capsys.readouterr().out)["data"] == []
        await update("clear", excluded_uuids=[])
        assert not gateway.scanner.excluded_uuids and not (await store.call(store.policy)).excluded_uuids
    finally:
        await store.close()


async def test_offline_restart_publish_retries(private):
    store = Store(private)
    trace = generate_trace_id()
    with trace_id_context.set(trace):
        await store.open()
        gateway = Gateway(private, store, None)
        for _ in range(2):
            await gateway.process([{"beacon_id": DEMO_BEACON, "filtered_rssi": -60}])
        pending = await store.call(store.next_pending)
        assert pending and pending["trace_id"] == trace
        await store.close()

    restored = Store(private)
    await restored.open()
    broker = MagicMock()
    broker.connected = asyncio.Event()
    broker.connected.set()
    attempts = []

    async def publish(suffix, message):
        assert get_trace_id() == trace and suffix == "events" and message == pending
        attempts.append(message)
        return len(attempts) > 1

    broker.publish = publish
    gateway = Gateway(private, restored, broker)
    task = asyncio.create_task(gateway.drain(broker))
    try:
        async with asyncio.timeout(4):
            while await restored.call(restored.pending_count):
                await asyncio.sleep(0.02)
        assert len(attempts) == 2
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await restored.close()


async def test_command_workflow(store, private):
    broker = MagicMock()
    broker.dropped = 0
    broker.message = lambda kind, data: envelope("gw", "site", kind, data)
    broker.publish = AsyncMock(return_value=True)
    gateway = Gateway(private, store, broker)
    for bad in (b"[]", b"\xff", b"x" * 4097, b'{"a":1,"a":2}', command(command="shutdown")):
        await gateway.dispatch(broker, bad, None)
    broker.publish.assert_not_awaited()
    trace = generate_trace_id()

    async def collect(seconds):
        assert get_trace_id() == trace and seconds == 10
        return []

    with patch.object(gateway.scanner, "collect", side_effect=collect) as scan:
        for _ in range(2):
            await gateway.dispatch(broker, command(trace_id=trace, duration=10), b"corr")
        scan.assert_awaited_once()
    assert get_trace_id() != trace
    first, second = broker.publish.await_args_list
    assert first.args[1]["trace_id"] == trace and first.args[2] == b"corr"
    assert second.args[1]["result"] == "duplicate"
    await gateway.dispatch(
        broker, command(command="set_scan_policy", policy={"mode": "command"}, request_id="two"), None
    )
    assert gateway.policy.mode == "command" and await store.call(store.policy) == gateway.policy
    await gateway.dispatch(broker, command(command="status", request_id="three"), None)
    assert broker.publish.await_args.args[1]["data"]["mode"] == "command"
    await gateway.process([])
    await gateway.process([])
    assert gateway.latest.qsize() == 1
