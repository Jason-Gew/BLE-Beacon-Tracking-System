"""Exercise the real Paho thread against a loopback-only MQTT 5 test peer."""

import asyncio
import json
import shutil
import ssl
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest
from paho.mqtt.packettypes import PacketTypes
from paho.mqtt.properties import Properties

from ble_tracker.config import DEMO_BEACON, TLS
from ble_tracker.models.scanning import Sample, Window
from ble_tracker.services.gateway import Gateway
from ble_tracker.services.logging import LogService
from ble_tracker.services.mqtt import Broker, tls_context
from ble_tracker.utils.context import generate_trace_id, timestamp, trace_id_context


@pytest.fixture
def pki(tmp_path):
    exe = shutil.which("openssl") or r"C:\Program Files\Git\usr\bin\openssl.exe"
    if not Path(exe).is_file():
        pytest.skip("OpenSSL CLI needed for ephemeral test certificates")

    def run(*args):
        subprocess.run([exe, *args], cwd=tmp_path, capture_output=True, check=True, timeout=20)

    run(
        "req",
        "-x509",
        "-newkey",
        "rsa:2048",
        "-nodes",
        "-days",
        "1",
        "-subj",
        "/CN=Test Authority",
        "-keyout",
        "ca.key",
        "-out",
        "ca.crt",
        "-addext",
        "basicConstraints=critical,CA:TRUE",
        "-addext",
        "keyUsage=critical,keyCertSign,cRLSign",
    )
    for name, cn, usage in (("client", "gw-001", "clientAuth"), ("server", "localhost", "serverAuth")):
        run(
            "req",
            "-new",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            name + ".key",
            "-out",
            name + ".csr",
            "-subj",
            "/CN=" + cn,
        )
        (tmp_path / "extensions").write_text(
            "basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature,keyEncipherment\n"
            "subjectAltName=IP:127.0.0.1\nextendedKeyUsage=" + usage + "\n",
            encoding="ascii",
        )
        run(
            "x509",
            "-req",
            "-in",
            name + ".csr",
            "-CA",
            "ca.crt",
            "-CAkey",
            "ca.key",
            "-CAcreateserial",
            "-out",
            name + ".crt",
            "-days",
            "1",
            "-extfile",
            "extensions",
        )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    context.verify_mode = ssl.CERT_REQUIRED
    context.load_verify_locations(tmp_path / "ca.crt")
    context.load_cert_chain(tmp_path / "server.crt", tmp_path / "server.key")
    return context


async def frame(reader):
    header = (await reader.readexactly(1))[0]
    length = 0
    for shift in range(0, 28, 7):
        octet = (await reader.readexactly(1))[0]
        length |= (octet & 127) << shift
        if octet < 128:
            return header, await reader.readexactly(length)
    raise ValueError("Invalid frame")


def request(topic, trace_id):
    msg = json.dumps(
        {"trace_id": trace_id, "request_id": "check", "timestamp": timestamp(), "command": "status"}
    ).encode()
    body = len(topic).to_bytes(2) + topic + b"\x00\x07\x05\x09\x00\x02xy" + msg
    assert 128 <= len(body) < 16384
    return bytes([0x32, 128 | (len(body) & 127), len(body) >> 7]) + body


async def test_mtls_reconnect(pki, private, public, store, tmp_path):
    trace_id = generate_trace_id()
    prefixes = []
    errors = []
    done = asyncio.Event()
    received = asyncio.Event()
    telemetry = []
    topic = b"ble/v3/test-region/gw-001/commands"

    async def peer(reader, writer):
        try:
            sock = writer.get_extra_info("ssl_object")
            assert sock.version() == "TLSv1.3"
            assert "gw-001" in str(sock.getpeercert()["subject"])
            header, data = await frame(reader)
            assert header == 16 and data.startswith(b"\x00\x04MQTT\x05")
            writer.write(b"\x20\x03\x00\x00\x00")
            header, sub = await frame(reader)
            assert header == 0x82 and topic in sub and sub[-1] == 0x29
            prefixes.append(sub)
            writer.write(b"\x90\x04" + sub[:2] + b"\x00\x01")
            await writer.drain()
            if len(prefixes) == 1:
                return
            writer.write(request(topic, trace_id))
            while True:
                header, data = await frame(reader)
                if header == 0xE0:
                    done.set()
                    return
                if header == 0x40:
                    continue
                assert header >> 4 == 3
                end = 2 + int.from_bytes(data[:2])
                if data[2:end] == b"ble/v3/test-region/gw-001/telemetry":
                    assert header == 0x30  # QoS 0, no retain bit or packet identifier
                    props, size = Properties(PacketTypes.PUBLISH).unpack(data[end:])
                    assert getattr(props, "ContentType", None) == "application/json"
                    assert getattr(props, "MessageExpiryInterval", None) == 30
                    packet = json.loads(data[end + size :])
                    assert packet["type"] == "beacon.telemetry" and packet["schema_version"] == 3
                    telemetry.append(packet["data"])
                    continue
                payload = json.loads(data[end + 3 + data[end + 2] :])
                if data[2:end].endswith(b"/responses"):
                    assert payload["trace_id"] == trace_id and payload["result"] == "ok"
                    assert b"\x09\x00\x02xy" in data
                    received.set()
                writer.write(b"\x40\x02" + data[end : end + 2])
        except (OSError, AssertionError, ValueError, asyncio.IncompleteReadError, KeyError) as exc:
            errors.append(exc)
            done.set()
        finally:
            writer.close()

    server = await asyncio.start_server(peer, "127.0.0.1", 0, ssl=pki)
    tls = TLS(ca_file="ca.crt", client_cert_file="client.crt", client_key_file="client.key")
    cfg = replace(
        private, mqtt=replace(private.mqtt, broker="127.0.0.1", port=server.sockets[0].getsockname()[1], tls=tls)
    )
    logs = LogService(replace(cfg.logging, console_enabled=False), tmp_path, "gw-001")
    async with server:
        for context, host in ((tls_context(public), "127.0.0.1"), (tls_context(cfg), "wrong.invalid")):
            with pytest.raises(ssl.SSLCertVerificationError):
                await asyncio.open_connection("127.0.0.1", cfg.mqtt.port, ssl=context, server_hostname=host)
        broker = Broker(cfg)
        try:
            async with asyncio.timeout(12):
                broker.start()
                payload, correlation = await broker.receive()
                assert correlation == b"xy"
                gateway = Gateway(cfg, store, broker)
                with trace_id_context.set(generate_trace_id()):
                    await gateway.dispatch(broker, payload, correlation)
                await received.wait()
                window = Window()
                window.add(Sample(DEMO_BEACON, -65, -88))
                worker = asyncio.create_task(gateway.telemetry(broker))
                try:
                    for rows in (window.rows(), []):
                        await gateway.process(rows)
                        await gateway.latest.join()
                finally:
                    worker.cancel()
                    await asyncio.gather(worker, return_exceptions=True)
        finally:
            await broker.close()
            logs.close()
            if errors:
                raise errors[0]
        await asyncio.wait_for(done.wait(), 3)
    assert not errors and len(prefixes) == 2
    [(reading,), empty] = telemetry
    assert reading["rssi"] == -88 and reading["present"] is False
    assert empty == []
    records = [json.loads(line) for f in (tmp_path / "logs").glob("*.jsonl") for line in f.read_text().splitlines()]
    assert any(r.get("event") == "mqtt.publish_ack" and r["trace_id"] == trace_id for r in records)
    base = "ble/v3/test-region/gw-001"
    assert {r["topic"] for r in records if r.get("event") == "mqtt.publish_configured"} == {
        f"{base}/{suffix}" for suffix in ("events", "telemetry", "responses", "status")
    }
    assert [r["topic"] for r in records if r.get("event") == "mqtt.subscribed"] == [f"{base}/commands"] * 2
    assert any(
        r.get("event") == "mqtt.publish_ack"
        and r["topic"] == f"{base}/responses"
        and r["qos"] == 1
        and r["trace_id"] == trace_id
        for r in records
    )
