from dataclasses import replace
from pathlib import Path

import pytest

from ble_tracker.config import MQTT, TLS, Auth, Client, Config, Database, Logging, Policy
from ble_tracker.services.database import Store
from ble_tracker.utils.context import generate_trace_id, trace_id_context

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def public(tmp_path):
    tls = TLS(ca_file=str(ROOT / "config/broker.emqx.io-ca.crt"))
    return Config(tmp_path, Client(), "simulated", Policy(), Logging(), Database(), MQTT(tls=tls))


@pytest.fixture
def private(public):
    return replace(
        public,
        mqtt=MQTT(
            profile="private",
            broker="localhost",
            auth=Auth(mode="mtls"),
            tls=TLS(client_cert_file="client.crt", client_key_file="client.key"),
        ),
    )


@pytest.fixture
async def store(private):
    db = Store(private)
    with trace_id_context.set(generate_trace_id()):
        try:
            await db.open()
            yield db
        finally:
            await db.close()
