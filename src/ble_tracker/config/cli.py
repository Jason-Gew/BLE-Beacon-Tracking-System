"""Command-line options for the gateway entry point."""

import argparse
from pathlib import Path


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="ble-tracker")
    parser.add_argument("--config", type=Path, default=Path("config/app-config.toml"))
    parser.add_argument("--root", type=Path, help="Base for certificate, database and log paths")
    parser.add_argument("--source", choices=("ble", "simulated"))
    parser.add_argument("--offline", action="store_true", help="Disable the MQTT connection")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="Print one local window without connecting to MQTT")
    mode.add_argument("--migrate-only", action="store_true", help="Upgrade the SQLite database and exit")
    return parser.parse_args()
