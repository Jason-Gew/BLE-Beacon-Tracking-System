"""Strict, immutable TOML configuration. Credentials are read only by the MQTT client."""

import re
import tomllib
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, get_type_hints
from uuid import UUID

ID_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,64}")
DEMO_BEACON = "00000000-0000-4000-8000-000000000001:1:512"


class ConfigError(ValueError):
    """Validation message safe to display without exposing configuration values."""


def checked[T](cls: type[T], values: dict[str, Any]) -> T:
    hints = get_type_hints(cls)
    if not isinstance(values, dict):
        raise ConfigError(f"Expected a table for {cls.__name__}")
    for key, value in values.items():
        if key not in hints:
            raise ConfigError(f"Unknown field in {cls.__name__}")
        if type(value) is not hints[key]:
            raise ConfigError(f"Invalid type for {cls.__name__}.{key}")
    return cls(**values)


@dataclass(frozen=True)
class Policy:
    mode: str = "auto"
    window_seconds: int = 5
    ema_alpha: float = 0.3
    enter_rssi: int = -70
    exit_rssi: int = -78
    enter_windows: int = 2
    exit_timeout_seconds: int = 20
    excluded_uuids: tuple[str, ...] = ()

    @classmethod
    def from_runtime(cls, settings: dict[str, Any]) -> Policy:
        fields = settings.copy()
        excluded = fields.pop("excluded_uuids", [])
        if not isinstance(excluded, (list, tuple)):
            raise TypeError("Expected a UUID list")
        normalized = set()
        for value in excluded:
            if not isinstance(value, str) or str(UUID(value)) != value.lower():
                raise ValueError("Expected a hyphenated UUID")
            normalized.add(value.lower())
        return replace(checked(cls, fields), excluded_uuids=tuple(sorted(normalized)))

    def __post_init__(self):
        if not (
            self.mode in ("auto", "command")
            and 1 <= self.window_seconds <= 60
            and 0 < self.ema_alpha <= 1
            and -127 <= self.exit_rssi < self.enter_rssi <= 0
            and 1 <= self.enter_windows <= 20
            and self.window_seconds <= self.exit_timeout_seconds <= 3600
        ):
            raise ConfigError("Invalid scan policy in [bluetooth]. Check mode, window, RSSI thresholds and timeouts.")


@dataclass(frozen=True)
class Logging:
    level: str = "INFO"
    directory: str = "logs"
    format: str = "json"
    console_enabled: bool = True
    file_enabled: bool = True
    rotation: str = "midnight"
    retention_days: int = 7
    cleanup_interval_hours: int = 24
    max_file_size_mb: int = 50
    timezone: str = "UTC"
    scan_top_n: int = 20

    def __post_init__(self):
        if not 0 <= self.scan_top_n <= 20:
            raise ConfigError("logging.scan_top_n must be between 0 and 20")
        if (self.format, self.rotation, self.timezone) != ("json", "midnight", "UTC"):
            raise ConfigError("Expected JSON logs with UTC midnight rotation")
        if self.level not in ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL") or not self.directory:
            raise ConfigError("Check logging.level and logging.directory")
        if (
            not 1 <= min(self.retention_days, self.cleanup_interval_hours, self.max_file_size_mb)
            or self.retention_days > 36500
        ):
            raise ConfigError("Invalid log retention or size")


@dataclass(frozen=True)
class Database:
    path: str = "database/ble_tracker.db"
    event_retention_days: int = 30
    outbox_retention_days: int = 7

    def __post_init__(self):
        if not self.path or not all(
            1 <= days <= 36500 for days in (self.event_retention_days, self.outbox_retention_days)
        ):
            raise ConfigError("Invalid database path or retention in [database]")


@dataclass(frozen=True)
class TLS:
    enabled: bool = True
    version: str = "TLSv1.3"
    ca_file: str = ""
    client_cert_file: str = ""
    client_key_file: str = ""


@dataclass(frozen=True)
class Auth:
    mode: str = "none"
    username_env: str = "MQTT_USERNAME"
    password_env: str = "MQTT_PASSWORD"


@dataclass(frozen=True)
class Topics:
    prefix: str = "ble/v3"


@dataclass(frozen=True)
class MQTT:
    profile: str = "public"
    broker: str = "broker.emqx.io"
    port: int = 8883
    protocol: int = 5
    keep_alive: int = 60
    connection_timeout: int = 15
    reconnect_min_seconds: int = 1
    reconnect_max_seconds: int = 120
    command_timeout_seconds: int = 30
    tls: TLS = TLS()
    auth: Auth = Auth()
    topics: Topics = Topics()

    def __post_init__(self):
        if self.protocol != 5 or not self.tls.enabled or self.tls.version != "TLSv1.3":
            raise ConfigError("MQTT 5 and TLS 1.3 are required")
        if not (
            1 <= self.port <= 65535
            and 1 <= self.keep_alive <= 65535
            and self.connection_timeout > 0
            and 1 <= self.reconnect_min_seconds <= self.reconnect_max_seconds
        ):
            raise ConfigError("Check [mqtt] port, keep_alive, connection_timeout and reconnect intervals")
        if not 30 <= self.command_timeout_seconds <= 600:
            raise ConfigError("mqtt.command_timeout_seconds must be between 30 and 600")
        if not all(ID_PATTERN.fullmatch(s) for s in self.topics.prefix.split("/")):
            raise ConfigError("Invalid mqtt.topics.prefix")
        if not self.broker or self.broker != self.broker.strip():
            raise ConfigError("Invalid mqtt.broker")
        public_host = self.broker.lower().rstrip(".") == "broker.emqx.io"
        if self.profile == "public":
            if self.auth.mode != "none" or self.tls.client_cert_file or self.tls.client_key_file:
                raise ConfigError('Public profile requires mqtt.auth.mode="none" and no client credentials')
        elif self.profile == "private":
            if public_host:
                raise ConfigError(
                    'broker.emqx.io requires mqtt.profile="public". For mqtt.profile="private", '
                    "set mqtt.broker to a private broker and configure mTLS."
                )
            if self.auth.mode not in ("mtls", "mtls_password"):
                raise ConfigError('Private MQTT requires mqtt.auth.mode="mtls" or "mtls_password"')
            if not self.tls.client_cert_file or not self.tls.client_key_file:
                raise ConfigError("Private MQTT requires mqtt.tls.client_cert_file and mqtt.tls.client_key_file")
        else:
            raise ConfigError('mqtt.profile must be "public" or "private"')


@dataclass(frozen=True)
class Client:
    gateway_id: str = "gw-001"
    site_id: str = "test-region"

    def __post_init__(self):
        if not all(ID_PATTERN.fullmatch(s) for s in (self.gateway_id, self.site_id)):
            raise ConfigError("Invalid client.gateway_id or client.site_id")


@dataclass(frozen=True)
class Config:
    root: Path
    client: Client
    source: str
    policy: Policy
    logging: Logging
    database: Database
    mqtt: MQTT

    @property
    def scope(self) -> str:
        # Keep private data isolated across deployments, transports and simulations.
        return "|".join(
            (
                self.mqtt.profile,
                self.mqtt.broker,
                str(self.mqtt.port),
                self.mqtt.topics.prefix,
                self.client.site_id,
                self.client.gateway_id,
                self.source,
            )
        )


def load_config(path: Path, root: Path | None = None) -> Config:
    path = path.resolve()
    root = root or (path.parent.parent if path.parent.name == "config" else path.parent)
    with path.open("rb") as stream:
        try:
            doc = tomllib.load(stream)
        except tomllib.TOMLDecodeError as exc:
            raise ConfigError(f"Invalid TOML at line {exc.lineno}, column {exc.colno}") from exc
        except UnicodeDecodeError as exc:
            raise ConfigError("TOML must be UTF-8 encoded") from exc
    if "beacons" in doc:
        raise ConfigError("Remove [[beacons]] from TOML. All iBeacons are scanned by default.")
    if set(doc) - {"client", "bluetooth", "mqtt", "logging", "database"}:
        raise ConfigError("Unknown configuration section")
    bt = doc.get("bluetooth", {})
    broker = doc.get("mqtt", {})
    if not isinstance(bt, dict) or not isinstance(broker, dict):
        raise ConfigError("Expected tables for [bluetooth] and [mqtt]")
    if "excluded_uuids" in bt:
        raise ConfigError("Set excluded_uuids via set_scan_policy only. Remove it from TOML.")
    source = bt.pop("source", "simulated")
    if source not in ("simulated", "ble"):
        raise ConfigError('bluetooth.source must be "simulated" or "ble"')
    broker["tls"] = checked(TLS, broker.get("tls", {}))
    broker["auth"] = checked(Auth, broker.get("auth", {}))
    broker["topics"] = checked(Topics, broker.get("topics", {}))
    return Config(
        root.resolve(),
        checked(Client, doc.get("client", {})),
        source,
        checked(Policy, bt),
        checked(Logging, doc.get("logging", {})),
        checked(Database, doc.get("database", {})),
        checked(MQTT, broker),
    )
