# BLE Beacon Tracking System

[![构建状态](https://github.com/Jason-Gew/BLE-Beacon-Tracking-System/actions/workflows/ci.yml/badge.svg?branch=master)](https://github.com/Jason-Gew/BLE-Beacon-Tracking-System/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/python-3.14-3776AB?logo=python&logoColor=white)
[![许可证](https://img.shields.io/badge/license-Apache--2.0-green)](LICENSE)
![平台](https://img.shields.io/badge/platform-Windows%20%7C%20Linux%20%7C%20Raspberry%20Pi-lightgrey)

[English](README.md) | 简体中文

<div style="text-align:right">
    <span style="float:right">
        By <a href="https://jason-gew.github.io" target="_blank"> Jason/GeW </a>&nbsp;
    </span>
</div>

<br/>

> 适用于 Windows 11 x64、Linux x64 和 64 位 Raspberry Pi OS 的 iBeacon 采集网关。使用 Python 3.14、Bleak、MQTT 5、TLS 1.3。

## 快速开始

安装 [uv](https://docs.astral.sh/uv/) 后，在仓库根目录执行以下命令。依赖由 `uv.lock` 锁定，默认从阿里云 PyPI 镜像下载。

```shell
uv sync --locked
uv run --locked ble-tracker --source simulated --once
```

第一条命令安装开发环境。第二条命令在本机模拟采集一个窗口，向标准输出写入 JSON 后退出。无需蓝牙硬件，也不会连接网络。日志写入标准错误和 `logs/`。

| 用途 | 命令 |
| --- | --- |
| 按当前配置连接公共 Broker | `uv run --locked ble-tracker` |
| 发布模拟数据并接收命令 | `uv run --locked ble-tracker --source simulated` |
| 持续运行但关闭 MQTT | `uv run --locked ble-tracker --offline` |
| 使用真实蓝牙在本机扫描一次 | `uv run --locked ble-tracker --source ble --once` |
| 执行本地数据库迁移 | `uv run --locked ble-tracker --migrate-only` |
| 使用私有部署配置 | `uv run --locked ble-tracker --config config/private.local.toml` |

通过 Ctrl+C 或 Linux SIGTERM 停止。生产安装使用 `uv sync --locked --no-dev`，并运行 `.venv/bin/ble-tracker` 或 `.venv\Scripts\ble-tracker.exe`，同时传入绝对配置路径。安装 wheel 时需随应用部署配置文件和受信任的 CA 文件。

## 3.0 安全升级

3.0 将 2.x 的明文 MQTT 路径替换为强制加密传输，并收窄远程控制面。

- MQTT 5 连接强制使用 TLS 1.3，校验 Broker 证书和主机名，失败后不回退明文。2.x 默认使用 `1883` 端口且关闭 TLS。
- 私有部署要求 mTLS，客户端证书标识每台网关。可选的 Broker 密码从 `MQTT_USERNAME` 和 `MQTT_PASSWORD` 读取，不写入 TOML。
- 公共 EMQX Broker 仅作为测试配置。生产流量应使用私有 Broker，并按 [ACL 示例](deploy/emqx/acl.conf) 限制网关只能订阅自身命令主题。
- 命令必须携带唯一 `request_id` 和当前 UTC 时间戳。网关拒绝保留消息、超长载荷、过期或超前请求，以及重复 JSON 字段。重复的 `request_id` 返回 `duplicate`。
- 已移除 2.x 的远程 `shutdown`、完整配置导出和受管信标清单命令。状态响应不再返回主机名和网卡地址。MQTT 载荷和日志不再包含 BLE MAC 地址。
- 日志对密钥脱敏。命令结果只发布到该网关的 `responses` 主题。

## 蓝牙和追踪

Windows 使用 WinRT，Linux 使用 BlueZ 5.55 及以上版本及系统 D-Bus。先在系统中启用蓝牙并授予服务账户访问权限。Linux 可用 `bluetoothctl show` 检查适配器状态。

- `bluetooth.source = "simulated"` 生成模拟信标。改成 `"ble"` 使用本机蓝牙。命令行 `--source` 仅覆盖此次运行。
- `auto` 模式持续扫描。每个窗口计算最近最多 512 个样本的中位数，再按 EMA 平滑。单次窗口最多接收 512 个不同身份。
- 示例配置启用 `tracking_strategy = "adaptive"`。没有设置该字段的旧 TOML 或 SQLite 策略沿用 `fixed`，按 EMA 连续达标进入，并使用单一退出超时。SQLite 已保存的策略优先于 TOML。
- `command` 模式暂停连续定位，使用 MQTT 命令按需扫描。扫描器故障时暂停离场计时，退避 1–60 秒重试。
- 设备身份由 UUID、major、minor 联合确定。iBeacon 使用公开广播，无法凭三元组确认发射者身份。
- 默认接收所有可解析的 iBeacon，首次进入时自动登记。普通蓝牙广播只参与窗口统计。地址数量不能代表人数，也无法稳定识别未安装配套 App 的手机或手表。建议使用具有唯一三元组的专用标签。`--once` 会打印附近的 iBeacon 标识，请保护其输出。

### 自适应追踪

使用下面的 `set_scan_policy` 请求片段可将已有策略切换到示例参数，发送时补齐请求 ID 和时间戳。

```json
{
  "command": "set_scan_policy",
  "policy": {
    "tracking_strategy": "adaptive",
    "window_seconds": 5, "ema_alpha": 0.3, "ema_reset_windows": 2,
    "enter_rssi": -70, "enter_windows": 2, "min_samples_per_window": 2,
    "exit_rssi": -78, "weak_windows": 2,
    "exit_timeout_seconds": 20, "missing_timeout_seconds": 30
  }
}
```

- 连续两窗中位数达到 -70 dBm 且每窗至少两个样本才确认进入。低频标签可将样本数下限调至 1。在场后只要中位数达到 -78 dBm 即续期。EMA 用于趋势分析，连续缺失两窗后按新中位数重新初始化。
- 从最后有效样本开始计时。连续两窗低于 -78 dBm 后采用 20 秒期限，随后丢包也保持该期限。其余未恢复的情况采用 30 秒期限。弱信号与丢包交替不会重置起点。每窗结束先检查恢复，再判断到期，确认可能延迟一个窗口。
- 自适应模式要求 `window_seconds × weak_windows ≤ exit_timeout_seconds ≤ missing_timeout_seconds`。适配器异常或共享扫描中途重启时，丢弃受影响窗口并暂停计时。正常收到其他设备广播但目标消失仍然计时。

## 连接与证书

公共配置使用 [EMQX 公共测试服务](https://www.emqx.com/zh/mqtt/public-mqtt5-broker) 的 `broker.emqx.io:8883`。**当前 [app-config.toml](config/app-config.toml) 已接入公共测试主题，其他订阅者可以读取站点、网关、UUID、major、minor、RSSI 和时间戳，也可以向命令主题发送控制请求。** 仅在允许公开这些数据和接受公开控制的环境中启用。

```toml
[mqtt]
profile = "public"
broker = "broker.emqx.io"
```

- 公共模式使用配置的站点和网关 ID，默认命令主题为 `ble/v3/test-region/gateway-001/commands`。公共连接使用随机 MQTT Client ID。请为实际测试选择独特的站点及网关 ID，以免不同设备共用同一主题。
- 公共 Broker 没有客户端认证。生产环境请改用私有 Broker 和 mTLS。
- `--offline`、`--once`、`--migrate-only` 始终不联网。

若启动时提示 `broker.emqx.io requires mqtt.profile="public"`，请将 `[mqtt]` 的 `profile` 设为 `"public"`，并保持 `[mqtt.auth]` 的 `mode = "none"`。

`mqtt.tls.ca_file` 默认指向 `config/broker.emqx.io-ca.crt`。支持 PEM 编码的 .crt 或 .pem 文件。留空使用系统信任库。连接强制使用 TLS 1.3 并校验服务端证书和主机名。

配置位于 `config/` 时，相对路径从它的上一级目录解析。其他配置文件从所在目录解析。可使用 `--root` 显式指定证书、数据库和日志的基准目录。

### 私有 EMQX

1. 复制 `config/private.example.toml` 为 `config/private.local.toml`，设置私有 Broker 域名、唯一网关 ID 和站点。确保服务端证书的 SAN 包含实际连接域名。
2. 为每台网关签发独立客户端证书，CN 与 `gateway_id` 一致。将受信任的服务端 CA、客户端证书链和对应私钥放入 `config/private/` 或配置指定的路径。私钥只允许服务账户读取，避免纳入 Git。证书轮换后重启网关。
3. 参考 [专用 EMQX 配置示例](deploy/emqx/gateway.conf.example) 及 [ACL 示例](deploy/emqx/acl.conf)。示例将证书 CN 映射为用户名和 Client ID，网关仅能读取自身命令，控制服务使用独立证书。
4. `mqtt.auth.mode = "mtls"` 使用客户端证书。如 Broker 还要求密码认证，设置 `"mtls_password"` 并通过 `MQTT_USERNAME`、`MQTT_PASSWORD` 注入凭据。参考 [EMQX X.509](https://docs.emqx.com/zh/emqx/latest/guides/access-control/authn/x509.html) 和 [CRL 检查](https://docs.emqx.com/zh/emqx/latest/guides/network/crl.html)。
5. 测试没有客户端证书、证书过期、证书已吊销、跨站点发布和设备互发命令时均遭拒绝。以下命令可先在不连接 Broker 时验证私有数据库和采集。

```shell
uv run --locked ble-tracker --config config/private.local.toml --migrate-only
uv run --locked ble-tracker --config config/private.local.toml --offline --once
```

## MQTT 5 协议

默认主题前缀为 `ble/v3/{site_id}/{gateway_id}`。所有消息为 UTF-8 JSON。网关每 60 秒报告一次健康状态，并用遗嘱报告异常离线。

| 后缀 | 方向 | QoS | Retain | 含义 |
| --- | --- | --- | --- | --- |
| telemetry | 上行 | 0 | 否 | 最近一个采集窗口 |
| events | 上行 | 1 | 否 | 进入、离开及停留时长 |
| status | 上行 | 1 | 是 | 网关在线状态和健康指标 |
| commands | 下行 | 1 | 否 | 控制请求 |
| responses | 上行 | 1 | 否 | 命令结果 |

### 实时遥测

使用示例配置时，订阅 `ble/v3/test-region/gateway-001/telemetry`。`auto` 模式每完成一个扫描窗口就生成一条 `beacon.telemetry`，默认每 5 秒一次。`data` 包含本窗扫描到的所有未被排除的 iBeacon，包括尚未触发进入事件的信标。空窗口发送 `"data": []`。

收不到消息时，先在同一个 Broker 上订阅 `ble/v3/test-region/gateway-001/status`，检查最新状态的 `online`、`mode` 和 `scanner_active`。保持遥测订阅在线，等待至少一个完整窗口。遥测使用 QoS 0，不保留历史消息，过期时间为 30 秒。日志中的 `PUBLISH sent` 只表示客户端已发送，无法确认订阅端是否收到。按需 `scan` 结果发往 `responses`，`--once` 只打印本地结果。

```json
{
  "schema_version": 3,
  "trace_id": "1f76b620d4024c74892fb53d064017ea",
  "gateway_id": "gateway-001",
  "site_id": "test-region",
  "timestamp": "2026-12-19T13:30:01.126Z",
  "type": "beacon.telemetry",
  "data": [{
    "beacon_id": "06f62a6d-f66f-88bd-b66e-2b12fd6e96aa:1:512",
    "uuid": "06f62a6d-f66f-88bd-b66e-2b12fd6e96aa",
    "major": 1,
    "minor": 512,
    "measured_power": -65,
    "rssi": -57,
    "median_rssi": -58,
    "filtered_rssi": -58.4,
    "present": true,
    "sample_count": 12
  }]
}
```

### 命令

每次使用新的 `request_id` 和当前 UTC 时间戳。请求 ID 长度 1–64，仅允许英文字母、数字、下划线和连字符。可选 `trace_id` 为 32 位小写十六进制，缺失时自动生成。网关拒绝保留消息、超过 4096 字节、超过 `mqtt.command_timeout_seconds` 或超前 5 秒以上的命令。该超时可配置为 30–600 秒，默认 30 秒；当前 [app-config.toml](config/app-config.toml) 设为 600 秒。服务器与网关需同步时钟。

向 `ble/v3/{site_id}/{gateway_id}/commands` 发布请求。默认配置对应主题为 `ble/v3/test-region/gateway-001/commands`。结果从 `ble/v3/test-region/gateway-001/responses` 读取。请将时间戳替换为当前 UTC 时间。

状态查询请求，主题 `ble/v3/test-region/gateway-001/commands`：

```json
{
  "request_id": "status-001",
  "command": "status",
  "timestamp": "2026-12-19T13:30:01.126Z"
}
```

扫描请求，主题 `ble/v3/test-region/gateway-001/commands`：

```json
{
  "trace_id": "1f76b620d4024c74892fb53d064017ea",
  "request_id": "8d2ec19a09d84e258892de75b80623e7",
  "command": "scan",
  "timestamp": "2026-12-19T13:30:01.126Z",
  "duration": 5
}
```

| command | 参数 | 行为 |
| --- | --- | --- |
| status | 无 | 返回脱敏的运行状态 |
| scan | duration 为 1–10 的整数，默认 5 | 返回一次扫描结果 |
| set_scan_policy | 例如 `"policy": {"mode":"auto","window_seconds":5,"enter_rssi":-70}` | 合并验证后原子保存，重启后生效的策略优先于 TOML |

策略支持调整扫描模式、窗口和追踪参数，禁止远程修改 `source`。有效请求会在固定的 responses 主题得到 `request_id`、`trace_id` 和 `result`。重复请求返回 `duplicate`。若提供 MQTT 5 Correlation Data，网关原样返回。

### 按 UUID 排除

向 `ble/v3/{site_id}/{gateway_id}/commands` 发送。默认配置对应主题为 `ble/v3/test-region/gateway-001/commands`。替换时间戳和请求 ID。

```json
{
  "request_id": "exclude-001",
  "command": "set_scan_policy",
  "timestamp": "2026-12-19T13:30:01.126Z",
  "policy": {"excluded_uuids": ["06f62a6d-f66f-88bd-b66e-2b12fd6e96aa"]}
}
```

- `excluded_uuids` 只能通过命令设置。数组整体替换已有列表。传 `[]` 恢复全量扫描。状态查询返回 `excluded_uuid_count`。
- 策略保存到 SQLite，按部署、网关和数据源隔离。自动扫描、手动扫描、重启及同配置的 `--once` 都使用该策略。
- 排除时结束相应的活动会话并标记中断，不生成虚假的离开事件。

## 数据、日志和故障恢复

在 `INFO` 级别，启动后列出 4 个发布主题和 1 个订阅主题。每个扫描窗口输出一条 `scan.completed`。控制台按末次 RSSI 列出最多 20 个 iBeacon，并显示中位数。将 `[logging]` 下的 `scan_top_n` 设为 0 可仅记录统计信息。自动遥测的 `present` 表示会话仍在进行，`filtered_rssi` 为 EMA。手动扫描和 `--once` 只返回单窗数据，平滑值等于中位数，不更新会话。

启动时使用 Alembic 升级 SQLite。收到成功 PUBACK 才标记投递。QoS 1 可能产生重复消息，下游按 `event_id` 去重。

- `events` 主题的消息类型为 `beacon.event`。`data` 含 `session_id`、`event_id`、`action` 和 `entered_at`。`enter` 的 `data.rssi` 为确认进入窗口的末次原始 RSSI（dBm），与同窗遥测的 `rssi` 一致。`exit` 的 `data.rssi` 为 `null`，并携带 `exited_at`、`duration_ms` 和 `interrupted`。
- 断网时遥测只保留最新窗口。事件按顺序重试。Broker、主题前缀、站点、网关或数据源变化后，不会向新目标重放旧事件。切换前应检查 `pending_events`。
- 已确认的 Outbox 记录保留 7 天，事件和已结束会话默认保留 30 天。未确认事件始终保留。

### 停留报表与跨网关区域估算

升级前备份 SQLite。启动或 `--migrate-only` 自动执行 `0002_presence`。原有 `duration_ms` 从确认进入算到确认退出。新增 `estimated_duration_ms` 从成功进入的候选阶段首次达标样本算到最后一次有效样本，扣除扫描暂停时间，包含其间恢复的短暂缺口。两者都无法证明人员的实际停留。

事件包含 `first_detected_at`、`last_received_at`、`last_valid_seen_at` 和估算时长。离开原因 `exit_reason` 为 `weak_signal` 或 `missing`。同一部署、网关和标签在确认离开后 30 秒内再次确认进入时，新会话标记 `short_return`，两次会话分别保存。已结束会话可从 SQLite 视图查询，`dwell_ms` 优先取估算值，旧记录回退到原时长。

```sql
SELECT scope, beacon_id, entered_at, exited_at, dwell_ms, exit_reason, short_return, interrupted
FROM session_report ORDER BY entered_at DESC;
```

对齐站点内网关时钟，将同一部署的自动遥测 JSON 按时间排序，每行一条，通过标准输入离线估算房间。PowerShell 示例使用已导出的遥测文件。

```powershell
Get-Content -Encoding utf8 telemetry.jsonl | uv run --locked python -m ble_tracker.zones --zone site/gw1=RoomA --zone site/gw2=RoomB
```

工具按站点和标签比较同一 UTC 时间窗口内的最新有效观测，默认窗口 5 秒。只比较在场且中位数达到 -78 dBm 的信号。同一区域取最强 EMA，前两名相差不足 4 dB 时，保留仍在该范围内的上一区域，否则输出 `null`。缺少有效观测时无输出。可用 `--window-seconds`、`--exit-rssi`、`--margin-db` 校准。未映射的网关以其 ID 为区域名。工具不连接 Broker，不修改网关事件。
- 日志位于 `logs/ble-tracker.YYYY-MM-DD.NNNN.jsonl`。默认保留今天及前 6 天。日志、数据库、消息和重试均使用 `trace_id` 关联。

## 从 2.x 迁移

1. 停止旧进程，备份 INI、受管设备列表和已有 SQLite 文件。旧版的 `requirements.txt`、INI、命令清单和脚本入口已由 uv、TOML 和 `ble-tracker` 替代。
2. 参考 [默认配置](config/app-config.toml) 和 [私有配置](config/private.example.toml) 手动迁移参数。请删除旧 TOML 中的 `[[beacons]]`，无需导入 MAC 或 UUID 清单。迁移不会覆盖旧表 `ble_beacon_info`。
3. 先升级数据库，再以本机单次扫描核对识别结果。新版协议使用 `ble/v3` 主题和 snake_case 字段。旧的远程停服和完整配置查询命令已经移除。
4. 新版本出现问题时停止网关，恢复已备份的数据库与配置，避免将 3.0 数据库交给旧进程使用。

欢迎大家到 [GitHub Issues](https://github.com/Jason-Gew/BLE-Beacon-Tracking-System/issues) 提问。
