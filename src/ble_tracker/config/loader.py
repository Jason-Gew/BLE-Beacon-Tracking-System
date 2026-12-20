"""Read gateway settings from a deployment's TOML file."""

import tomllib
from pathlib import Path

from .settings import MQTT, TLS, Auth, Client, Config, ConfigError, Database, Logging, Policy, Topics, checked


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
