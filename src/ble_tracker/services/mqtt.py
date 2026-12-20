"""MQTT 5 over strict TLS. Paho owns the network thread, asyncio owns business state."""

import asyncio
import json
import logging
import os
import ssl
from threading import BoundedSemaphore
from typing import Any

import paho.mqtt.client as mqtt
from paho.mqtt.client import ConnectFlags, DisconnectFlags, MQTTMessage
from paho.mqtt.enums import CallbackAPIVersion
from paho.mqtt.packettypes import PacketTypes
from paho.mqtt.properties import Properties
from paho.mqtt.reasoncodes import ReasonCode
from paho.mqtt.subscribeoptions import SubscribeOptions

from ..config import Config
from ..utils.context import generate_trace_id, get_trace_id, timestamp, trace_id_context

log = logging.getLogger(__name__)
PUBLISH_QOS = {"telemetry": 0, "events": 1, "status": 1, "responses": 1}


def log_topics(prefix: str, *, enabled: bool):
    """Print every route, including previews for gateways without a network client."""
    for suffix, qos in (*PUBLISH_QOS.items(), ("commands", 1)):
        action = "subscribe" if suffix == "commands" else "publish"
        state = "configured" if enabled else "disabled"
        topic = f"{prefix}/{suffix}"
        log.info(
            "MQTT %s %s | topic=%s | qos=%d",
            action.upper(),
            state,
            topic,
            qos,
            extra={"event": f"mqtt.{action}_{state}", "topic": topic, "qos": qos, "retain": suffix == "status"},
        )


def tls_context(config: Config) -> ssl.SSLContext:
    tls = config.mqtt.tls
    ca = config.root / tls.ca_file if tls.ca_file else None
    context = ssl.create_default_context(ssl.Purpose.SERVER_AUTH, cafile=ca)
    context.minimum_version = context.maximum_version = ssl.TLSVersion.TLSv1_3
    context.check_hostname = True
    context.verify_mode = ssl.CERT_REQUIRED
    if tls.client_cert_file:
        context.load_cert_chain(config.root / tls.client_cert_file, config.root / tls.client_key_file)
    return context


def envelope(client_id: str, site_id: str, message_type: str, data: Any) -> dict[str, Any]:
    return {
        "schema_version": 3,
        "trace_id": get_trace_id() or generate_trace_id(),
        "gateway_id": client_id,
        "site_id": site_id,
        "timestamp": timestamp(),
        "type": message_type,
        "data": data,
    }


def encode(message: dict[str, Any]) -> bytes:
    return json.dumps(message, separators=(",", ":"), allow_nan=False).encode()


def _correlation_data(properties: Properties | None) -> bytes | None:
    if properties is None:
        return None
    data = getattr(properties, "CorrelationData", None)
    if data is None:
        return None
    if not isinstance(data, (bytes, bytearray)):
        raise TypeError("Invalid correlation data")
    if len(data) > 128:
        raise ValueError("Oversized correlation data")
    return bytes(data)


class Broker:
    def __init__(self, config: Config):
        cfg = config.mqtt
        self.config = config
        self.private = cfg.profile == "private"
        self.gateway_id = config.client.gateway_id
        self.site_id = config.client.site_id
        self.client_id = self.gateway_id
        if not self.private:
            # Public gateways may share the same sample gateway_id. Avoid disconnecting other clients.
            self.client_id = "ble-" + generate_trace_id()[:16]
            log.warning(
                "Public MQTT enabled | other subscribers can read and publish gateway topics",
                extra={"event": "mqtt.public_enabled"},
            )
        self.prefix = f"{cfg.topics.prefix}/{self.site_id}/{self.gateway_id}"
        log_topics(self.prefix, enabled=True)
        self.publish_topics = {suffix: f"{self.prefix}/{suffix}" for suffix in PUBLISH_QOS}
        self.command_topic = f"{self.prefix}/commands"
        self.loop = asyncio.get_running_loop()
        self.connected = asyncio.Event()
        self.reconnected = asyncio.Event()
        self.inbox: asyncio.Queue[tuple[bytes, bytes | None]] = asyncio.Queue(64)
        self.slots = BoundedSemaphore(self.inbox.maxsize)
        self.dropped = 0
        self.pending: dict[int, tuple[str, str, asyncio.Future[bool]]] = {}
        self.client = mqtt.Client(
            callback_api_version=CallbackAPIVersion.VERSION2, client_id=self.client_id, protocol=mqtt.MQTTv5
        )
        self.client.tls_set_context(tls_context(config))
        if cfg.auth.mode == "mtls_password":
            user, password = os.getenv(cfg.auth.username_env), os.getenv(cfg.auth.password_env)
            if not user or not password:
                raise ValueError("Missing MQTT credentials")
            self.client.username_pw_set(user, password)
        self.client.connect_timeout = cfg.connection_timeout
        self.client.reconnect_delay_set(cfg.reconnect_min_seconds, cfg.reconnect_max_seconds)
        self.client.max_queued_messages_set(64)
        self.client.on_connect = self._connected
        self.client.on_disconnect = self._disconnected
        self.client.on_connect_fail = self._failed
        self.client.on_publish = self._published
        self.client.on_subscribe = self._subscribed
        self.client.on_message = self._received
        self.client.will_set(
            self.publish_topics["status"],
            encode(self.message("gateway.status", {"online": False})),
            qos=1,
            retain=True,
        )

    def message(self, message_type: str, data: Any) -> dict[str, Any]:
        return envelope(self.gateway_id, self.site_id, message_type, data)

    def start(self):
        cfg = self.config.mqtt
        log.info("MQTT 5 | TLS 1.3 | client_id=%s | connecting", self.client_id)
        props = Properties(PacketTypes.CONNECT)
        props.SessionExpiryInterval = 0
        props.MaximumPacketSize = 8192
        self.client.connect_async(cfg.broker, cfg.port, cfg.keep_alive, clean_start=True, properties=props)
        self.client.loop_start()

    def _connected(
        self,
        client: mqtt.Client,
        _userdata: Any,
        _flags: ConnectFlags,
        reason_code: ReasonCode,
        _properties: Properties | None,
    ) -> None:
        if reason_code.is_failure:
            log.error("Broker rejected connection", extra={"reason_code": reason_code.value})
            return
        log.info("MQTT connected | client_id=%s", self.client_id)
        options = SubscribeOptions(qos=1, retainAsPublished=True, retainHandling=2)
        result, _ = client.subscribe(self.command_topic, options=options)
        if result != mqtt.MQTT_ERR_SUCCESS:
            log.error(
                "MQTT SUBSCRIBE failed | topic=%s | rc=%d",
                self.command_topic,
                result,
                extra={"event": "mqtt.subscribe_failed", "topic": self.command_topic, "reason_code": int(result)},
            )
        self.loop.call_soon_threadsafe(self.connected.set)
        self.loop.call_soon_threadsafe(self.reconnected.set)

    def _subscribed(
        self,
        _client: mqtt.Client,
        _userdata: Any,
        mid: int,
        reason_codes: list[ReasonCode],
        _properties: Properties | None,
    ) -> None:
        if not reason_codes or any(code.is_failure for code in reason_codes):
            log.error(
                "MQTT SUBACK denied | topic=%s | mid=%d",
                self.command_topic,
                mid,
                extra={"event": "mqtt.subscribe_denied", "topic": self.command_topic, "mid": mid},
            )
        else:
            qos = reason_codes[0].value
            log.info(
                "MQTT SUBACK active | topic=%s | qos=%d | mid=%d",
                self.command_topic,
                qos,
                mid,
                extra={"event": "mqtt.subscribed", "topic": self.command_topic, "qos": qos, "mid": mid},
            )

    def _disconnected(
        self,
        _client: mqtt.Client,
        _userdata: Any,
        _flags: DisconnectFlags,
        reason_code: ReasonCode,
        _properties: Properties | None,
    ) -> None:
        self.loop.call_soon_threadsafe(self.connected.clear)
        log.info("MQTT disconnected", extra={"reason_code": reason_code.value})

    def _failed(self, _client: mqtt.Client, _userdata: Any) -> None:
        log.warning("MQTT connection failed, retry scheduled")

    def _received(self, _client: mqtt.Client, _userdata: Any, message: MQTTMessage) -> None:
        payload = message.payload
        if message.retain or message.topic != self.command_topic or len(payload) > 4096:
            return
        try:
            correlation = _correlation_data(message.properties)
        except TypeError, ValueError:
            return
        # Bound scheduled callbacks as well as the asyncio queue.
        if not self.slots.acquire(blocking=False):
            self.dropped += 1
            return
        self.loop.call_soon_threadsafe(self.inbox.put_nowait, (bytes(payload), correlation))

    async def receive(self) -> tuple[bytes, bytes | None]:
        item = await self.inbox.get()
        self.slots.release()
        return item

    def _published(
        self,
        _client: mqtt.Client,
        _userdata: Any,
        mid: int,
        reason_code: ReasonCode,
        _properties: Properties,
    ) -> None:
        # Always dispatch back to the publishing loop. Even a synchronous QoS 0
        # callback runs _ack only after publish() has registered its MID.
        self.loop.call_soon_threadsafe(self._ack, mid, reason_code.value)

    def _ack(self, mid: int, code: int):
        entry = self.pending.pop(mid, None)
        if entry:
            trace_id, suffix, result = entry
            topic = self.publish_topics[suffix]
            qos = PUBLISH_QOS[suffix]
            with trace_id_context.set(trace_id):
                log.log(
                    logging.INFO if code < 128 else logging.WARNING,
                    "MQTT %s | topic=%s | qos=%d | mid=%d | rc=%d",
                    "PUBACK" if qos else "PUBLISH sent",
                    topic,
                    qos,
                    mid,
                    code,
                    extra={
                        "mid": mid,
                        "reason_code": code,
                        "event": "mqtt.publish_ack" if qos else "mqtt.publish_sent",
                        "topic": topic,
                        "qos": qos,
                        "retain": suffix == "status",
                    },
                )
                if not result.done():
                    result.set_result(code < 128)

    async def publish(
        self, suffix: str, message: dict[str, Any], correlation: bytes | None = None, timeout: float = 15
    ) -> bool:
        if suffix not in self.publish_topics:
            raise ValueError("Invalid publish topic")
        if not self.connected.is_set():
            return False
        topic = self.publish_topics[suffix]
        qos = PUBLISH_QOS[suffix]
        props = Properties(PacketTypes.PUBLISH)
        props.ContentType = "application/json"
        props.PayloadFormatIndicator = 1
        if suffix in ("responses", "telemetry"):
            props.MessageExpiryInterval = 30
        if correlation is not None:
            props.CorrelationData = correlation
        with trace_id_context.set(message["trace_id"]):
            info = self.client.publish(
                topic,
                encode(message),
                qos=qos,
                retain=suffix == "status",
                properties=props,
            )
            if info.rc != mqtt.MQTT_ERR_SUCCESS:
                log.warning(
                    "MQTT PUBLISH failed | topic=%s | rc=%d",
                    topic,
                    info.rc,
                    extra={"event": "mqtt.publish_failed", "topic": topic, "qos": qos, "reason_code": int(info.rc)},
                )
                return False
            if qos:
                log.info(
                    "MQTT PUBLISH queued | topic=%s | qos=%d | mid=%d",
                    topic,
                    qos,
                    info.mid,
                    extra={"event": "mqtt.publish_queued", "topic": topic, "qos": qos, "mid": info.mid},
                )
            future = self.loop.create_future()
            self.pending[info.mid] = (message["trace_id"], suffix, future)
            try:
                return await asyncio.wait_for(future, timeout)
            except TimeoutError:
                log.warning(
                    "MQTT PUBLISH timeout | topic=%s | mid=%d",
                    topic,
                    info.mid,
                    extra={"event": "mqtt.publish_timeout", "topic": topic, "mid": info.mid, "qos": qos},
                )
                return False
            finally:
                self.pending.pop(info.mid, None)

    async def close(self):
        try:
            if self.connected.is_set():
                await self.publish("status", self.message("gateway.status", {"online": False}), timeout=3)
        finally:
            self.client.disconnect()
            await asyncio.to_thread(self.client.loop_stop)
            self.connected.clear()
