"""Start and stop the gateway or run a single local operation."""

import asyncio
import json
import logging
import signal
import sys
from dataclasses import replace
from importlib.metadata import version

from bleak.exc import BleakError

from .config import Config, ConfigError, load_config
from .config.cli import parse_args
from .services.bluetooth import Scanner
from .services.database import Store
from .services.gateway import Gateway
from .services.logging import LogService
from .services.mqtt import Broker, envelope, log_topics
from .utils.context import generate_trace_id, trace_id_context

log = logging.getLogger(__name__)


async def run(config: Config, logs: LogService, *, once: bool, offline: bool, migrate_only: bool):
    simulated = config.source == "simulated"
    release = version("ble-beacon-tracking-system")
    log.info(
        "BLE Beacon Tracking System v%s | Gateway=%s | site=%s | source=%s | profile=%s",
        release,
        config.client.gateway_id,
        config.client.site_id,
        config.source,
        config.mqtt.profile,
        extra={
            "event": "gateway.starting",
            "version": release,
            "site_id": config.client.site_id,
            "source": config.source,
            "profile": config.mqtt.profile,
        },
    )
    reason = None
    if once:
        reason = "--once"
    elif migrate_only:
        reason = "--migrate-only"
    elif offline:
        reason = "--offline"
    if reason:
        log.info("MQTT disabled (%s)", reason, extra={"event": "mqtt.disabled"})
        prefix = f"{config.mqtt.topics.prefix}/{config.client.site_id}/{config.client.gateway_id}"
        log_topics(prefix, enabled=False)
    if once:
        scanner = Scanner(simulated, scan_top_n=config.logging.scan_top_n)
        policy = config.policy
        if (config.root / config.database.path).is_file():
            store = Store(config)
            try:
                await store.open()
                policy = await store.call(store.policy)
            finally:
                await store.close()
        scanner.set_exclusions(policy.excluded_uuids)
        with trace_id_context.set(generate_trace_id()):
            rows = await scanner.collect(policy.window_seconds)
            print(json.dumps(envelope(config.client.gateway_id, config.client.site_id, "beacon.telemetry", rows)))
        return
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    if sys.platform != "win32":
        loop.add_signal_handler(signal.SIGTERM, stop.set)
    store = Store(config)
    broker = None
    try:
        await store.open()
        if migrate_only:
            return
        if reason is None:
            broker = Broker(config)
            broker.start()
        await Gateway(config, store, broker).serve(stop, logs)
    finally:
        try:
            if broker:
                await broker.close()
        finally:
            await store.close()


def main() -> int:
    args = parse_args()
    with trace_id_context.set(generate_trace_id()):
        try:
            config = load_config(args.config, args.root)
            if args.source:
                config = replace(config, source=args.source)
            logs = LogService(config.logging, config.root, config.client.gateway_id)
        except ConfigError as exc:
            print(f"Cannot load configuration ({args.config}). {exc}", file=sys.stderr)
            return 2
        except (OSError, ValueError, TypeError) as exc:
            print(
                f"Cannot load configuration ({type(exc).__name__}). Check TOML, paths and permissions.", file=sys.stderr
            )
            return 2
        try:
            asyncio.run(run(config, logs, once=args.once, offline=args.offline, migrate_only=args.migrate_only))
        except KeyboardInterrupt:
            pass
        except BleakError as exc:
            reason = getattr(getattr(exc, "reason", None), "name", type(exc).__name__)
            log.error("Bluetooth scan failed (%s)", reason)
            return 1
        except Exception as exc:  # noqa: BLE001 - never expose credentials from third-party exception text
            log.error("Gateway stopped due to %s", type(exc).__name__, extra={"error_type": type(exc).__name__})
            return 1
        finally:
            log.info("Gateway stopped")
            logs.close()
    return 0
