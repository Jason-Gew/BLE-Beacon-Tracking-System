# BLE Beacon Tracking System 3.0



<div style="text-align:right">
    <span style="float:right">
        By <a href="https://jason-gew.github.io" target="_blank"> Jason/GeW </a>&nbsp;
    </span>
</div>


适用于 Windows 11 x64、Linux x64 和 64 位 Raspberry Pi OS 的 iBeacon 采集网关。使用 Python 3.14、Bleak、MQTT 5、TLS 1.3 和 SQLAlchemy 2.x。

## 快速开始

安装 [uv](https://docs.astral.sh/uv/) 后，在仓库根目录执行以下命令。依赖由 `uv.lock` 锁定，默认从阿里云 PyPI 镜像下载。

```shell
uv sync --locked
uv run --locked ble-tracker --source simulated --once
```

第一条命令安装开发环境。第二条命令在本机模拟采集一个窗口，向标准输出写入 JSON 后退出。无需蓝牙硬件，也不会连接网络。日志写入标准错误和 `logs/`。

| 用途 | 命令 |
| --- | --- |
| 按当前配置连接公共 Broker，收发完整测试主题 | `uv run --locked ble-tracker` |
| 持续向公共 Broker 发布模拟数据并接收命令 | `uv run --locked ble-tracker --source simulated` |
| 持续运行但关闭 MQTT | `uv run --locked ble-tracker --offline` |
| 使用真实蓝牙在本机扫描一次 | `uv run --locked ble-tracker --source ble --once` |
| 测试本地数据库迁移 | `uv run --locked ble-tracker --migrate-only` |
| 使用私有部署配置 | `uv run --locked ble-tracker --config config/private.local.toml` |

通过 Ctrl+C 或 Linux SIGTERM 停止。生产安装使用 `uv sync --locked --no-dev`，服务管理器可直接运行 `.venv/bin/ble-tracker` 或 `.venv\Scripts\ble-tracker.exe`，并传入绝对配置路径。安装 wheel 时需随应用部署配置文件和受信任的 CA 文件。

## 从 2.x 迁移

1. 停止旧进程，备份 INI、受管设备列表和已有 SQLite 文件。旧版的 `requirements.txt`、INI、命令清单和脚本入口已由 uv、TOML 和 `ble-tracker` 替代。
2. 参考 [默认配置](config/app-config.toml) 和 [私有配置](config/private.example.toml) 手动迁移参数。请删除旧 TOML 中的 `[[beacons]]`，无需导入 MAC 或 UUID 清单。迁移不会覆盖旧表 `ble_beacon_info`。
3. 先升级数据库，再以本机单次扫描核对识别结果。新版协议使用 `ble/v3` 主题和 snake_case 字段，下游需同步更新。旧的远程停服和完整配置查询命令已经移除。
4. 新版本出现问题时停止网关，恢复已备份的数据库与配置，避免将 3.0 数据库交给旧进程使用。

## 蓝牙和追踪

Windows 使用 WinRT，Linux 使用 BlueZ 5.55 及以上版本及系统 D-Bus。先在系统中启用蓝牙并授予服务账户访问权限。Linux 可用 `bluetoothctl show` 检查适配器状态。程序不执行 sudo，不修改系统蓝牙开关。

- `bluetooth.source = "simulated"` 生成固定的模拟信标和周期性离场。改成 `"ble"` 使用本机蓝牙。命令行 `--source` 仅覆盖此次运行。
- `auto` 模式持续扫描。每个窗口计算最近最多 512 个样本的中位数，再按 EMA 平滑。单次窗口最多接收 512 个不同身份。手动扫描共享扫描器，独立计算窗口中位数，不修改追踪状态。
- 默认窗口 5 秒，EMA 系数 0.3。连续两个窗口达到 -70 dBm 触发进入，低于 -78 dBm 或持续收不到有效信号 20 秒触发离开。阈值与安装位置、发射功率有关，需要现场校准。
- `command` 模式暂停连续定位，使用 MQTT 命令按需扫描。扫描器故障时暂停离场计时，退避 1–60 秒重试。完全没有广播时先检查适配器能否重新启动。
- 设备身份由 UUID、major、minor 联合确定。同一三元组会合并。iBeacon 使用公开广播，无法凭三元组确认发射者身份。
- 真实扫描默认接收所有可解析的 iBeacon。网关在首次触发进入事件时自动登记设备。命令可按 UUID 排除设备。`--once` 会打印附近的真实 iBeacon 标识，请保护其输出。

## 连接与证书

公共配置使用 [EMQX 公共测试服务](https://www.emqx.com/zh/mqtt/public-mqtt5-broker) 的 `broker.emqx.io:8883`。**当前 [app-config.toml](config/app-config.toml) 已接入公共测试主题，其他订阅者可以读取站点、网关、UUID、major、minor、RSSI 和时间戳，也可以向命令主题发送控制请求。** 仅在允许公开这些数据和接受公开控制的环境中启用。

```toml
[mqtt]
profile = "public"
broker = "broker.emqx.io"
```

- 公共模式使用配置的站点和网关 ID，默认可订阅 `ble/v3/test-region/gateway-001/commands`，并发布 `telemetry`、`events`、`status`、`responses`。公共连接使用随机 MQTT Client ID，避免同名连接相互断开。请为实际测试选择独特的站点及网关 ID，以免不同设备共用同一主题。
- 公共 Broker 没有客户端认证。任何知道主题的人都可以订阅数据和发送命令。生产环境请改用私有 Broker 和 mTLS。
- `--offline`、`--once`、`--migrate-only` 始终不联网。

若启动时提示 `broker.emqx.io requires mqtt.profile="public"`，请将 `[mqtt]` 的 `profile` 设为 `"public"`，并保持 `[mqtt.auth]` 的 `mode = "none"`。私有部署需要独立服务器地址和客户端证书。

`mqtt.tls.ca_file` 默认指向 `config/broker.emqx.io-ca.crt`。支持 PEM 编码的 .crt 或 .pem 文件。留空使用系统信任库。显式指定的文件无法加载时启动失败。连接强制使用 TLS 1.3 并校验服务端证书和主机名，失败后不回退明文。

路径可以是绝对路径。配置位于 `config/` 时，相对路径从它的上一级目录解析。其他配置文件从所在目录解析。可使用 `--root` 显式指定证书、数据库和日志的基准目录。

### 私有 EMQX

1. 复制 `config/private.example.toml` 为 `config/private.local.toml`，设置私有 Broker 域名、唯一网关 ID 和站点。确保服务端证书的 SAN 包含实际连接域名。
2. 为每台网关签发独立客户端证书，CN 与 `gateway_id` 一致。将受信任的服务端 CA、客户端证书链和对应私钥放入 `config/private/` 或配置指定的路径。私钥只允许服务账户读取，避免纳入 Git。证书轮换后重启网关。
3. 参考 [专用 EMQX 配置示例](deploy/emqx/gateway.conf.example) 及 [ACL 示例](deploy/emqx/acl.conf)。示例将证书 CN 映射为用户名和 Client ID，网关仅能读取自身命令，控制服务使用独立证书。替换示例身份及站点，关闭其他可绕过认证的入口，确认授权链没有优先放行规则。共享集群须隔离配置影响范围。
4. `mqtt.auth.mode = "mtls"` 使用客户端证书。如 Broker 还要求密码认证，设置 `"mtls_password"` 并通过 `MQTT_USERNAME`、`MQTT_PASSWORD` 注入凭据。启用 CN 映射时应按映射后的用户名配置认证器。吊销泄漏的证书并断开相关会话。参考 [EMQX X.509](https://docs.emqx.com/zh/emqx/latest/guides/access-control/authn/x509.html) 和 [CRL 检查](https://docs.emqx.com/zh/emqx/latest/guides/network/crl.html)。
5. 测试没有客户端证书、证书过期、证书已吊销、跨站点发布和设备互发命令时均遭拒绝。以下命令可先在不连接 Broker 时验证私有数据库和采集。

```shell
uv run --locked ble-tracker --config config/private.local.toml --migrate-only
uv run --locked ble-tracker --config config/private.local.toml --offline --once
```

## MQTT 5 协议

默认主题前缀为 `ble/v3/{site_id}/{gateway_id}`。所有消息为 UTF-8 JSON。重连后重新订阅。网关每 60 秒报告一次健康状态，并用遗嘱报告异常离线。

| 后缀 | 方向 | QoS | Retain | 含义 |
| --- | --- | --- | --- | --- |
| telemetry | 上行 | 0 | 否 | 最近一个采集窗口 |
| events | 上行 | 1 | 否 | 进入、离开及停留时长 |
| status | 上行 | 1 | 是 | 网关在线状态和健康指标 |
| commands | 下行 | 1 | 否 | 控制请求 |
| responses | 上行 | 1 | 否 | 命令结果 |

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

### 命令

每次使用新的 `request_id` 和当前 UTC 时间戳。请求 ID 长度 1–64，仅允许英文字母、数字、下划线和连字符。可选 `trace_id` 为 32 位小写十六进制，缺失时自动生成。网关拒绝保留消息、超过 4096 字节、超过 `mqtt.command_timeout_seconds` 或超前 5 秒以上的命令。该超时可配置为 30–600 秒，默认 30 秒；当前 [app-config.toml](config/app-config.toml) 设为 600 秒。服务器与网关需同步时钟。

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

策略支持调整扫描模式、窗口和追踪参数，禁止远程修改 `source`。有效请求会在固定的 responses 主题得到 `request_id`、`trace_id` 和 `result`。重复请求返回 `duplicate`，无效请求只记录脱敏告警。若提供 MQTT 5 Correlation Data，网关原样返回，不接受自定义回复主题。

### 按 UUID 排除

向启动日志中的 `SUBSCRIBE configured` 主题发送，替换时间戳和请求 ID。

```json
{
  "request_id": "exclude-001",
  "command": "set_scan_policy",
  "timestamp": "2026-12-19T13:30:01.126Z",
  "policy": {"excluded_uuids": ["06f62a6d-f66f-88bd-b66e-2b12fd6e96aa"]}
}
```

- `excluded_uuids` 只能通过命令设置。数组整体替换已有列表，忽略大小写并去重。传 `[]` 恢复全量扫描，省略此字段保留现有列表。状态查询返回 `excluded_uuid_count`。
- 策略保存到 SQLite，按部署、网关和数据源隔离。自动扫描、手动扫描、重启及同配置的 `--once` 都使用该策略。被排除 UUID 的所有 major/minor 均从扫描结果、排名与待发遥测中过滤。原始 BLE 地址数与广播数仍按接收情况统计。
- 排除时结束相应的活动会话并标记中断，不生成虚假的离开事件。策略生效前已入库的历史事件仍按原规则补发。

## 数据、日志和故障恢复

终端日志在级别前显示 UTC 年月日和时分秒，例如 `2026-12-19 13:30:01 INFO [trace_id] ble_tracker.mqtt …`。JSONL 时间戳保留毫秒和 UTC 标记。

在 `INFO` 级别，启动横幅后列出 4 个 `PUBLISH` 主题和 1 个 `SUBSCRIBE` 主题的完整路径及 QoS。`configured` 表示客户端已配置该主题。`disabled` 仅预览路径，未启用收发。MQTT 整体关闭时会打印原因。

实际发送以 QoS 0 的 `PUBLISH sent` 或 QoS 1 的 `PUBACK` 返回码为准。每次订阅和重连订阅成功后会打印 `SUBACK active`。

每个扫描窗口输出一条 `scan.completed`。BLE 设备数按窗口内不同的广播地址统计，广播数按回调次数统计，iBeacon 数按过滤后不同的 UUID、Major、Minor 组合统计。随机地址可能使同一台设备被计入多个地址。控制台按最后一次 RSSI 从强到弱列出最多 20 个 iBeacon，JSONL 文件的 `top_beacons` 数组保留同一排名。设备地址不写入日志。

本地日志默认含完整信标 UUID。将 `[logging]` 下的 `scan_top_n` 设为 0 可仅记录统计信息，允许范围为 0–20。此选项不改变 MQTT 载荷、追踪逻辑或 `--once` 输出的完整 JSON。

启动时使用 Alembic 升级 SQLite。单个工作线程按事务创建 SQLAlchemy Session。状态变化、事件和待发送记录同事务提交，收到成功 PUBACK 才标记投递。QoS 1 可能产生重复消息，下游按 `event_id` 去重。PUBACK 仅代表 Broker 接收，业务消费者须自行保障订阅和持久化。

- 事件含 `session_id`、`event_id`、`action` 和 `entered_at`。离开事件还包含 `exited_at`、`duration_ms` 和 `interrupted`。每分钟及正常退出时保存活动会话时长，重启恢复时标记中断并排除停机时间。断电可能丢失最后一个检查点后的时长。
- 断网时遥测只保留最新窗口。事件按顺序重试。环境、Broker、主题前缀、站点、网关或数据源变化后，不会向新目标重放旧事件。切换前应检查 `pending_events`。
- 已确认的 Outbox 记录保留 7 天，事件和已结束会话默认保留 30 天。未确认事件始终保留，请监控磁盘空间。
- 日志位于 `logs/ble-tracker.YYYY-MM-DD.NNNN.jsonl`。使用 UTC 自然日，单卷默认 50 MB。启动时和每 24 小时清理一次，默认保留今天及前 6 天。日志、数据库、消息、确认回调和重试均使用 `trace_id` 关联。

## 验证

```shell
uv run --locked ruff check
uv run --locked ruff format --check
uv run --locked pyright
uv run --locked pytest --cov=ble_tracker --cov-fail-under=90
uv build --no-sources
```

集成测试使用 OpenSSL CLI 生成临时证书，仅监听回环地址。CI 覆盖 Windows x64、Linux x64、Linux ARM64。加速回放覆盖 72 小时的信号序列。发布前仍需在各平台真实硬件上连续运行 72 小时，记录 CPU、内存、队列积压与磁盘趋势，验证适配器拔插、网络中断、Broker 重启及证书轮换。

离线耐久测试脚本使用临时数据库和日志目录，退出时自动清理。它不会连接 Broker。第一条命令快速验证模拟链路。第二条命令需要附近有真实 iBeacon，默认持续 72 小时，每分钟输出一条 JSON 统计。全程无有效信标或采样间隔超过 30 秒与 3 个窗口两者中的较大值时，退出码为 1。

```shell
uv run --locked python tools/soak.py --seconds 12
uv run --locked python tools/soak.py --source ble --config config/private.local.toml > soak.jsonl
```

原始项目由 [Jason/GeW](https://jason-gew.github.io) 创建，许可见 [LICENSE](LICENSE)。
