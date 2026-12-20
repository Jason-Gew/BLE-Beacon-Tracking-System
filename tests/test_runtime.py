import asyncio
import json
from dataclasses import replace
from importlib.metadata import version
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from paho.mqtt.client import MQTT_ERR_SUCCESS, ConnectFlags
from paho.mqtt.packettypes import PacketTypes
from paho.mqtt.properties import Properties
from paho.mqtt.reasoncodes import ReasonCode

from ble_tracker.application import main, run
from ble_tracker.config import DEMO_BEACON, Logging, Policy, load_config
from ble_tracker.models.scanning import Sample, Window
from ble_tracker.services.gateway import Gateway
from ble_tracker.services.logging import LogService
from ble_tracker.services.mqtt import Broker, envelope
from ble_tracker.services.tracking import Tracker
from ble_tracker.utils.context import generate_trace_id, timestamp, trace_id_context


def test_cli(tmp_path, monkeypatch, capsys):
    path = tmp_path / "app.toml"
    path.write_text("[bluetooth]\nwindow_seconds=1\n[logging]\nfile_enabled=false\n")

    def invoke(*args):
        monkeypatch.setattr("sys.argv", ["ble-tracker", "--config", str(path), *args])
        return main()

    assert invoke("--once", "--offline") == 0
    captured = capsys.readouterr()
    result = json.loads(captured.out)
    assert "BLE Beacon Tracking System" in captured.err
    assert f"Version {version('ble-beacon-tracking-system')}" in captured.err
    assert "MQTT disabled (--once)" in captured.err
    assert "PUBLISH disabled | topic=ble/v3/test-region/gw-001/telemetry" in captured.err
    assert "SUBSCRIBE disabled | topic=ble/v3/test-region/gw-001/commands" in captured.err
    assert "BLE devices=1" in captured.err and "iBeacons=1" in captured.err
    assert "RSSI (dBm)" in captured.err and result["data"][0]["uuid"] in captured.err
    assert result["data"][0]["beacon_id"] == DEMO_BEACON
    assert invoke("--migrate-only") == 0 and (tmp_path / "database/ble_tracker.db").is_file()
    path.write_text("[mqtt]\nprotocol=4\n")
    assert invoke() == 2


@pytest.mark.parametrize(
    ("toml", "expected"),
    [
        (
            '[mqtt]\nprofile="private"\nbroker="broker.emqx.io"\n[mqtt.auth]\nmode="none"',
            'broker.emqx.io requires mqtt.profile="public"',
        ),
        ('[mqtt]\nprofile="private"\nbroker="internal.invalid"', 'mqtt.auth.mode="mtls"'),
        ('[mqtt]\nprofile="private"\nbroker="internal.invalid"\n[mqtt.auth]\nmode="mtls"', "mqtt.tls.client_cert_file"),
        ('[mqtt]\nprofile="public"\n[mqtt.auth]\nmode="mtls"', 'mqtt.auth.mode="none"'),
        ('[mqtt]\nprofile="secret-value', "Invalid TOML at line 2, column"),
    ],
)
def test_cli_config_diagnostics(tmp_path, monkeypatch, capsys, toml, expected):
    path = tmp_path / "invalid.toml"
    path.write_text(toml)
    monkeypatch.setattr("sys.argv", ["ble-tracker", "--config", str(path)])
    with patch("ble_tracker.application.run") as start:
        assert main() == 2
        start.assert_not_called()
    error = capsys.readouterr().err
    assert expected in error and str(path) in error
    assert "secret-value" not in error and "internal.invalid" not in error


async def test_public_real_connects(public):
    with (
        patch("ble_tracker.application.Broker") as client,
        patch.object(Gateway, "serve", new_callable=AsyncMock) as serve,
    ):
        client.return_value.start = MagicMock()
        client.return_value.close = AsyncMock()
        await run(replace(public, source="ble"), MagicMock(), once=False, offline=False, migrate_only=False)
        client.assert_called_once()
        serve.assert_awaited_once()


async def test_public_ble_topics(tmp_path, caplog):
    caplog.set_level("INFO")
    path = tmp_path / "app.toml"
    path.write_text('[client]\ngateway_id="gateway-001"\n[bluetooth]\nsource="ble"\n[mqtt]\nprofile="public"\n')
    cfg = load_config(path)
    topic = "ble/v3/test-region/gateway-001/telemetry"
    window = Window()
    for minor in (1, 2):
        window.add(Sample(f"06f62a6d-f66f-88bd-b66e-2b12fd6e96aa:3:{minor}", -65, -60))
    rows = window.rows()
    with patch("ble_tracker.services.mqtt.mqtt.Client") as client:
        transport = client.return_value

        def publish(*args, **kwargs):
            transport.on_publish(transport, None, 10, ReasonCode(PacketTypes.PUBACK), Properties(PacketTypes.PUBACK))
            return SimpleNamespace(mid=10, rc=MQTT_ERR_SUCCESS)

        async def serve(gateway, stop, logs):
            broker = gateway.broker
            assert broker and set(broker.publish_topics) == {"telemetry", "events", "status", "responses"}
            assert broker.publish_topics["telemetry"] == topic
            broker._connected(
                transport, None, ConnectFlags(session_present=False), ReasonCode(PacketTypes.CONNACK), None
            )
            await asyncio.wait_for(broker.connected.wait(), 1)
            await gateway.process(rows)
            task = asyncio.create_task(gateway.telemetry(broker))
            try:
                await asyncio.wait_for(gateway.latest.join(), 1)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            for suffix in ("events", "status", "responses"):
                assert await broker.publish(suffix, broker.message("beacon.telemetry", rows))

        transport.publish.side_effect = publish
        transport.subscribe.return_value = (MQTT_ERR_SUCCESS, 1)
        with patch.object(Gateway, "serve", serve):
            await run(cfg, MagicMock(), once=False, offline=False, migrate_only=False)
        transport.subscribe.assert_called()
        assert transport.publish.call_count >= 1
        call = transport.publish.call_args_list[0]
        assert call.args[0] == topic and call.kwargs["qos"] == 0 and not call.kwargs["retain"]
        payload = json.loads(call.args[1])
        assert payload["type"] == "beacon.telemetry"
        assert payload["gateway_id"] == cfg.client.gateway_id and payload["site_id"] == cfg.client.site_id
        assert payload["data"] == rows
        assert f"PUBLISH configured | topic={topic}" in caplog.text
        assert f"PUBLISH sent | topic={topic}" in caplog.text
        assert "SUBSCRIBE configured" in caplog.text and "Public MQTT enabled" in caplog.text

    with patch("ble_tracker.application.Broker") as client, patch.object(Gateway, "serve", new_callable=AsyncMock):
        await run(cfg, MagicMock(), once=False, offline=True, migrate_only=False)
        client.assert_not_called()


async def test_private_runtime(private, store):
    class Peer:
        connected = asyncio.Event()
        reconnected = asyncio.Event()
        inbox = asyncio.Queue()
        dropped = 0

        async def receive(self):
            return await self.inbox.get()

        def message(self, kind, data):
            return envelope("gw-001", "test-region", kind, data)

        async def publish(self, topic, payload, correlation=None):
            packets[topic] = payload
            if set(packets) == {"status", "telemetry", "events", "responses"}:
                stop.set()
            return True

    stop = asyncio.Event()
    packets = {}
    peer = Peer()
    peer.connected.set()
    peer.inbox.put_nowait(
        (json.dumps({"command": "status", "request_id": "unit", "timestamp": timestamp()}).encode(), None)
    )
    # The worker restores its last committed policy on startup.
    with trace_id_context.set(generate_trace_id()):
        await store.call(store.claim, "policy", Policy(window_seconds=1, enter_windows=1))
    gateway = Gateway(private, store, cast(Broker, peer))
    logs = LogService(Logging(console_enabled=False, file_enabled=False), private.root, "unit")
    try:
        await asyncio.wait_for(gateway.serve(stop, logs), 5)
    finally:
        logs.close()
    assert not gateway.scanner.healthy
    assert packets["telemetry"]["trace_id"] == packets["events"]["trace_id"]
    assert packets["responses"]["request_id"] == "unit"
    assert packets["events"]["data"]["action"] == "enter"
    assert packets["events"]["data"]["rssi"] == packets["telemetry"]["data"][0]["rssi"]


async def test_resume_and_exit(private, store):
    first = Gateway(private, store, None)
    first.policy = replace(first.policy, enter_windows=1)
    with trace_id_context.set(generate_trace_id()):
        await first.process([{"beacon_id": DEMO_BEACON, "filtered_rssi": -55}])
    second = Gateway(private, store, None)
    second.tracker.restore(await store.call(store.active_sessions), 100)
    with patch("ble_tracker.services.gateway.monotonic", side_effect=[150, 175]):
        await second.process([])
        await second.process([])
    assert not await store.call(store.active_sessions)
    assert await store.call(store.pending_count) == 2
    item = await store.call(store.next_pending)
    await store.call(store.delivery, item["data"]["event_id"], True)
    exit_packet = await store.call(store.next_pending)
    assert exit_packet["data"]["interrupted"] and exit_packet["data"]["duration_ms"] == 25000


def test_replay_72_hours():
    tracker = Tracker()
    policy = Policy()
    counts = {"enter": 0, "exit": 0}
    for now in range(0, 72 * 3600, 5):
        rows = [{"beacon_id": DEMO_BEACON, "filtered_rssi": -60}] if now % 60 < 30 else []
        for event in tracker.update(rows, policy, now, str(now)):
            counts[event["action"]] += 1
    assert counts == {"enter": 4320, "exit": 4320}
    assert not tracker.states
