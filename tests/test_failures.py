import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from paho.mqtt.client import MQTT_ERR_NO_CONN, MQTT_ERR_SUCCESS, MQTTMessage
from paho.mqtt.packettypes import PacketTypes
from paho.mqtt.properties import Properties
from paho.mqtt.reasoncodes import ReasonCode

from ble_tracker.config import Auth, Policy
from ble_tracker.services.gateway import Gateway
from ble_tracker.services.mqtt import Broker
from ble_tracker.utils.context import generate_trace_id


async def test_public_topic_logging(public, caplog):
    caplog.set_level("INFO")
    broker = Broker(public)

    def send(*args, **kwargs):
        broker._published(broker.client, None, 42, ReasonCode(PacketTypes.PUBACK), Properties(PacketTypes.PUBACK))
        return SimpleNamespace(mid=42, rc=MQTT_ERR_SUCCESS)

    with patch.object(broker.client, "loop_start"), patch.object(broker.client, "publish", side_effect=send):
        broker.start()
        broker.connected.set()
        assert await broker.publish("telemetry", broker.message("beacon.telemetry", []))
    await broker.close()
    topic = f"{broker.prefix}/telemetry"
    assert f"PUBLISH configured | topic={topic}" in caplog.text
    assert f"PUBLISH sent | topic={topic}" in caplog.text
    assert f"SUBSCRIBE configured | topic={broker.prefix}/commands" in caplog.text
    assert "SUBSCRIBE disabled" not in caplog.text and "PUBACK" not in caplog.text
    assert set(broker.publish_topics) == {"telemetry", "events", "status", "responses"}


async def test_command_limits(private):
    with patch("ble_tracker.services.mqtt.tls_context"):
        broker = Broker(private)

    def send(payload, retain=False):
        message = MQTTMessage(topic=(broker.prefix + "/commands").encode())
        message.payload = payload
        message.retain = retain
        broker._received(broker.client, None, message)

    send(b"danger", True)
    send(bytes(4097))
    for _ in range(65):
        send(b"valid")
    await asyncio.sleep(0)
    assert broker.dropped == 1 and broker.inbox.qsize() == 64
    assert await broker.receive() == (b"valid", None)
    await broker.close()


async def test_auth_and_acknowledgements(private, monkeypatch):
    mode = Auth(mode="mtls_password", username_env="UNIT_MQTT_USR", password_env="UNIT_MQTT_PWD")
    config = replace(private, mqtt=replace(private.mqtt, auth=mode))
    monkeypatch.delenv(mode.password_env, raising=False)
    with patch("ble_tracker.services.mqtt.tls_context"):
        with pytest.raises(ValueError):
            Broker(config)
        monkeypatch.setenv(mode.password_env, "example")
        monkeypatch.setenv(mode.username_env, "gateway")
        broker = Broker(config)
    broker.connected.set()
    packet = broker.message("beacon.event", {})
    info = SimpleNamespace(mid=7, rc=MQTT_ERR_SUCCESS)

    def refuse(*args, **kwargs):
        broker._published(
            broker.client,
            None,
            info.mid,
            ReasonCode(PacketTypes.PUBACK, identifier=135),
            Properties(PacketTypes.PUBACK),
        )
        return info

    with patch.object(broker.client, "publish", side_effect=refuse):
        assert not await broker.publish("events", packet)
    with patch.object(broker.client, "publish", return_value=info):
        assert not await broker.publish("events", packet, timeout=0.01)
        assert not broker.pending
        info.rc = MQTT_ERR_NO_CONN
        assert not await broker.publish("events", packet)
    broker.connected.clear()
    await broker.close()


async def test_automatic_pause_resume_and_cancel(private, store):
    gateway = Gateway(private, store, None)
    gateway.policy = Policy(mode="command")
    task = asyncio.create_task(gateway.acquisition())
    try:
        await asyncio.sleep(0)
        assert not gateway.scanner.healthy
        gateway.policy = Policy()
        gateway.changed.set()
        await asyncio.sleep(0)
        assert gateway.scanner.healthy
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert not gateway.scanner.healthy


async def test_offline_queue_keeps_latest(private, store):
    with patch("ble_tracker.services.mqtt.tls_context"):
        broker = Broker(private)
    gateway = Gateway(private, store, broker)
    sent = []

    async def publish(topic, message):
        sent.append(message["data"][0]["beacon_id"])
        return True

    with patch.object(broker, "publish", side_effect=publish):
        task = asyncio.create_task(gateway.telemetry(broker))
        try:
            broker.connected.set()
            await asyncio.sleep(0)
            broker.connected.clear()
            ids = [generate_trace_id() for _ in range(3)]
            for beacon_id in ids:
                await gateway.process([{"beacon_id": beacon_id, "filtered_rssi": -50}])
                await asyncio.sleep(0)
            broker.connected.set()
            await asyncio.wait_for(gateway.latest.join(), 1)
            assert sent == ids[-1:]
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    broker.connected.clear()
    await broker.close()
