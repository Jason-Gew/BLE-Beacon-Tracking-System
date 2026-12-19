# BLE Beacon Tracking System

[![Build](https://github.com/Jason-Gew/BLE-Beacon-Tracking-System/actions/workflows/ci.yml/badge.svg?branch=master)](https://github.com/Jason-Gew/BLE-Beacon-Tracking-System/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/python-3.14-3776AB?logo=python&logoColor=white)
[![License](https://img.shields.io/badge/license-Apache--2.0-green)](LICENSE)
![Platform](https://img.shields.io/badge/platform-Windows%20%7C%20Linux%20%7C%20Raspberry%20Pi-lightgrey)

English | [简体中文](README.zh.md)

<div style="text-align:right">
    <span style="float:right">
        By <a href="https://jason-gew.github.io" target="_blank"> Jason/GeW </a>&nbsp;
    </span>
</div>

<br/>

> iBeacon collection gateway for Windows 11 x64, Linux x64, and 64-bit Raspberry Pi OS. Built with Python 3.14, Bleak, MQTT 5, and TLS 1.3.

## Quick start

Install [uv](https://docs.astral.sh/uv/), then run these commands from the repository root. Dependencies are locked by `uv.lock` and downloaded from the Aliyun PyPI mirror by default.

```shell
uv sync --locked
uv run --locked ble-tracker --source simulated --once
```

The first command installs the development environment. The second collects one simulated window, writes JSON to stdout, and exits. It needs no Bluetooth hardware and opens no network connection. Logs go to stderr and `logs/`.

| Purpose | Command |
| --- | --- |
| Connect to the public broker from the current config | `uv run --locked ble-tracker` |
| Publish simulated data and accept commands | `uv run --locked ble-tracker --source simulated` |
| Keep running with MQTT disabled | `uv run --locked ble-tracker --offline` |
| Scan once with the local Bluetooth adapter | `uv run --locked ble-tracker --source ble --once` |
| Apply local database migrations | `uv run --locked ble-tracker --migrate-only` |
| Use a private deployment config | `uv run --locked ble-tracker --config config/private.local.toml` |

Stop with Ctrl+C, or with SIGTERM on Linux. For production, install with `uv sync --locked --no-dev` and run `.venv/bin/ble-tracker` or `.venv\Scripts\ble-tracker.exe` with an absolute config path. Wheel installs need the config files and trusted CA files deployed with the application.

## Security upgrade in 3.0

Version 3.0 replaces the 2.x plaintext MQTT path with a locked-down transport and a narrower control surface.

- MQTT 5 connections require TLS 1.3, verify the broker certificate and hostname, and do not fall back to plaintext. Version 2.x defaulted to port `1883` with TLS disabled.
- Private deployments require mTLS. Client certificates identify each gateway. Optional broker passwords are read from `MQTT_USERNAME` and `MQTT_PASSWORD`, not stored in TOML.
- The public EMQX broker remains a test profile only. Production traffic belongs on a private broker with the [ACL example](deploy/emqx/acl.conf) so a gateway can subscribe only to its own command topic.
- Commands require a unique `request_id` and a current UTC timestamp. The gateway rejects retained messages, oversized payloads, expired or future-dated requests, and duplicate JSON fields. Replayed `request_id` values return `duplicate`.
- Remote `shutdown`, full configuration dump, and managed-beacon list commands from 2.x are removed. Status replies omit hostname and interface addresses. BLE MAC addresses are omitted from MQTT payloads and logs.
- Secrets are redacted from logs. Command replies are published only on the gateway `responses` topic.

## Bluetooth and tracking

Windows uses WinRT. Linux needs BlueZ 5.55 or later and the system D-Bus. Enable Bluetooth in the OS and grant the service account access. On Linux, `bluetoothctl show` reports adapter state.

- `bluetooth.source = "simulated"` emits demo beacons. Set `"ble"` to use the local adapter. `--source` overrides the value for the current run only.
- `auto` mode scans continuously. Each window takes the median of up to 512 recent samples, then applies EMA smoothing. A window accepts at most 512 distinct identities.
- Defaults: 5-second window, EMA coefficient `0.3`. Two consecutive windows at or above `-70 dBm` trigger enter. RSSI below `-78 dBm`, or 20 seconds without a valid sample, triggers leave. Calibrate thresholds for the install location and transmit power.
- `command` mode pauses continuous tracking and scans on MQTT request. If the scanner fails, leave timers pause and retries back off from 1 to 60 seconds.
- Device identity is the UUID, major, and minor tuple. iBeacon uses public advertisements, so the tuple does not prove who is transmitting.
- Real scans accept every parseable iBeacon. The gateway registers a device on the first enter event. Commands can exclude devices by UUID. `--once` prints nearby iBeacon identifiers; protect that output.

## Connection and certificates

The public config uses the [EMQX public test broker](https://www.emqx.com/en/mqtt/public-mqtt5-broker) at `broker.emqx.io:8883`. **The current [app-config.toml](config/app-config.toml) is wired to public test topics. Other subscribers can read site, gateway, UUID, major, minor, RSSI, and timestamps, and can send control requests to the command topic.** Enable this only where those data and that control surface may be public.

```toml
[mqtt]
profile = "public"
broker = "broker.emqx.io"
```

- Public mode uses the configured site and gateway IDs. The default command topic is `ble/v3/test-region/gateway-001/commands`. Public connections use a random MQTT Client ID. Choose unique site and gateway IDs for real tests so devices do not share topics.
- The public broker has no client authentication. Production deployments should use a private broker and mTLS.
- `--offline`, `--once`, and `--migrate-only` never connect to the network.

If startup reports `broker.emqx.io requires mqtt.profile="public"`, set `[mqtt] profile` to `"public"` and keep `[mqtt.auth] mode = "none"`.

`mqtt.tls.ca_file` defaults to `config/broker.emqx.io-ca.crt`. PEM `.crt` or `.pem` files are accepted. An empty value uses the system trust store. Connections require TLS 1.3 and verify the server certificate and hostname.

When the config lives in `config/`, relative paths resolve from the parent of that directory. Other config files resolve from their own directory. `--root` sets the base directory for certificates, the database, and logs.

### Private EMQX

1. Copy `config/private.example.toml` to `config/private.local.toml`. Set the private broker hostname, a unique gateway ID, and the site. The server certificate SAN must include the hostname used to connect.
2. Issue a client certificate per gateway, with CN matching `gateway_id`. Place the trusted server CA, client certificate chain, and private key in `config/private/` or the paths named in config. Restrict the private key to the service account and keep it out of Git. Restart the gateway after certificate rotation.
3. Follow the [dedicated EMQX config example](deploy/emqx/gateway.conf.example) and [ACL example](deploy/emqx/acl.conf). The examples map certificate CN to username and Client ID. A gateway may read only its own commands. The control service uses a separate certificate.
4. `mqtt.auth.mode = "mtls"` uses the client certificate. If the broker also requires a password, set `"mtls_password"` and inject `MQTT_USERNAME` and `MQTT_PASSWORD`. See [EMQX X.509](https://docs.emqx.com/en/emqx/latest/access-control/authn/x509.html) and [CRL checks](https://docs.emqx.com/en/emqx/latest/network/crl.html).
5. Confirm that missing, expired, or revoked client certificates, cross-site publishes, and gateway-to-gateway commands are all rejected. The commands below verify the private database and acquisition path before connecting to the broker.

```shell
uv run --locked ble-tracker --config config/private.local.toml --migrate-only
uv run --locked ble-tracker --config config/private.local.toml --offline --once
```

## MQTT 5 protocol

The default topic prefix is `ble/v3/{site_id}/{gateway_id}`. Every message is UTF-8 JSON. The gateway reports health every 60 seconds and uses a last will for unexpected offline.

| Suffix | Direction | QoS | Retain | Meaning |
| --- | --- | --- | --- | --- |
| telemetry | uplink | 0 | no | Latest collection window |
| events | uplink | 1 | no | Enter, leave, and dwell time |
| status | uplink | 1 | yes | Gateway online state and health |
| commands | downlink | 1 | no | Control requests |
| responses | uplink | 1 | no | Command results |

```json
{
  "schema_version": 3,
  "trace_id": "1f76b620d4024c74892fb53d064017ea",
  "gateway_id": "gw-001",
  "site_id": "sh-office",
  "timestamp": "2026-12-19T13:30:01.126Z",
  "type": "beacon.telemetry",
  "data": [{
    "beacon_id": "06f62a6d-f66f-88bd-b66e-2b12fd6e96aa:1:512",
    "uuid": "06f62a6d-f66f-88bd-b66e-2b12fd6e96aa",
    "major": 1,
    "minor": 512,
    "measured_power": -65,
    "rssi": -57,
    "filtered_rssi": -58.4,
    "sample_count": 12
  }]
}
```

### Commands

Use a new `request_id` and the current UTC timestamp on every request. `request_id` is 1–64 characters of letters, digits, underscore, or hyphen. Optional `trace_id` is 32 lowercase hex characters and is generated when omitted. The gateway rejects retained messages, payloads over 4096 bytes, commands older than `mqtt.command_timeout_seconds`, and timestamps more than 5 seconds in the future. The timeout is configurable from 30 to 600 seconds and defaults to 30 seconds; the current [app-config.toml](config/app-config.toml) sets 600 seconds. Keep the broker and gateway clocks in sync.

Publish requests to `ble/v3/{site_id}/{gateway_id}/commands`. With the default config that topic is `ble/v3/test-region/gateway-001/commands`. Read results from `ble/v3/test-region/gateway-001/responses`. Replace the timestamp with the current UTC time.

Status request on `ble/v3/test-region/gateway-001/commands`:

```json
{
  "request_id": "status-001",
  "command": "status",
  "timestamp": "2026-12-19T13:30:01.126Z"
}
```

Scan request on `ble/v3/test-region/gateway-001/commands`:

```json
{
  "trace_id": "1f76b620d4024c74892fb53d064017ea",
  "request_id": "8d2ec19a09d84e258892de75b80623e7",
  "command": "scan",
  "timestamp": "2026-12-19T13:30:01.126Z",
  "duration": 5
}
```

| command | Parameters | Behavior |
| --- | --- | --- |
| status | none | Return redacted runtime status |
| scan | integer `duration` from 1 to 10, default 5 | Return one scan result |
| set_scan_policy | for example `"policy": {"mode":"auto","window_seconds":5,"enter_rssi":-70}` | Merge, validate, and save atomically. Saved policy overrides TOML after restart |

Policy updates can change scan mode, window, and tracking parameters. Remote changes to `source` are rejected. Valid requests receive `request_id`, `trace_id`, and `result` on the fixed `responses` topic. Duplicate requests return `duplicate`. If MQTT 5 Correlation Data is present, the gateway echoes it.

### Exclude by UUID

Publish to `ble/v3/{site_id}/{gateway_id}/commands`. With the default config that topic is `ble/v3/test-region/gateway-001/commands`. Replace the timestamp and request ID.

```json
{
  "request_id": "exclude-001",
  "command": "set_scan_policy",
  "timestamp": "2026-12-19T13:30:01.126Z",
  "policy": {"excluded_uuids": ["06f62a6d-f66f-88bd-b66e-2b12fd6e96aa"]}
}
```

- `excluded_uuids` can be set only by command. The array replaces the current list. Send `[]` to restore a full scan. Status queries return `excluded_uuid_count`.
- Policy is stored in SQLite and isolated by deployment, gateway, and source. Automatic scans, manual scans, restarts, and `--once` with the same config all use it.
- Exclusion ends matching active sessions and marks them interrupted. It does not emit a false leave event.

## Data, logs, and recovery

At `INFO`, startup lists the four publish topics and one subscribe topic. Each scan window writes one `scan.completed` record. The console lists up to 20 iBeacons by last RSSI. Set `[logging] scan_top_n` to `0` to keep counts only.

Startup upgrades SQLite with Alembic. A record is marked delivered only after a successful PUBACK. QoS 1 can produce duplicates; consumers should deduplicate on `event_id`.

- Events include `session_id`, `event_id`, `action`, and `entered_at`. Leave events also include `exited_at`, `duration_ms`, and `interrupted`.
- While offline, telemetry keeps only the latest window. Events retry in order. After the broker, topic prefix, site, gateway, or source changes, old events are not replayed to the new target. Check `pending_events` before switching.
- Confirmed outbox records are kept for 7 days. Events and closed sessions are kept for 30 days by default. Unconfirmed events are retained until delivered.
- Logs are written to `logs/ble-tracker.YYYY-MM-DD.NNNN.jsonl`. Cleanup keeps today and the previous 6 days by default. Logs, database rows, messages, and retries share `trace_id`.

## Migrate from 2.x

1. Stop the old process. Back up the INI file, managed device list, and existing SQLite files. uv, TOML, and `ble-tracker` replace `requirements.txt`, INI, the command list, and the old script entry point.
2. Move settings by hand using the [default config](config/app-config.toml) and [private config](config/private.example.toml). Remove `[[beacons]]` from old TOML. MAC or UUID lists do not need to be imported. Migration leaves the old `ble_beacon_info` table in place.
3. Upgrade the database first, then run one local scan to confirm identification. The new protocol uses `ble/v3` topics and snake_case fields. Remote shutdown and full config query commands have been removed.
4. If 3.0 has a problem, stop the gateway and restore the backed-up database and config. Do not point an old process at a 3.0 database.

Questions are welcome on [GitHub Issues](https://github.com/Jason-Gew/BLE-Beacon-Tracking-System/issues).
