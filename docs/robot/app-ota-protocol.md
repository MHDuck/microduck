# Microduck 主板 OTA 移动端接入协议

面向 Android、iOS 及其他移动客户端开发。本文的 OTA 是由手机触发的 **RK3566 主板软件升级**；APK、IPA 自身更新不在此协议内。

接口基线：2026-11-09，源码提交 `46929d71da31adbda3c2a6f4c8a2cdfd33117d18`，工作区软件版本 `0.10.2`，`API_VERSION = 21`。示例版本和运行记录是联调样例，不代表连接设备的实时状态。老板上的 btd、updaterd 和主程序可能来自不同版本，应分别读取并处理兼容性错误。

配套文件：[JSON 报文样例](app-ota-examples.json)。该文件是独立示例的集合，不是可顺序执行的升级脚本；只发送其中单条 message 或 wire_utf8，不发送外层 examples 容器。相同 id 的示例用于展示不同结果。本文描述已有板端行为；标为“建议”的轮询间隔、界面和客户端策略是接入建议。

## 1 职责与升级范围

```mermaid
sequenceDiagram
    participant App as Android 或 iOS
    participant BLE as 主板 btd
    participant OTA as 主板 updaterd
    participant Gitee as Gitee 发行版
    App->>BLE: BLE 写入 JSON-RPC
    BLE->>OTA: 转发 update.check
    OTA->>Gitee: 获取版本和签名 manifest
    OTA-->>App: BLE 通知 返回版本和更新说明
    App->>BLE: 用户确认后 update.apply exact
    BLE->>OTA: 转发安装请求
    OTA->>Gitee: 下载升级包及签名
    OTA-->>App: update.progress 通知
    Note over OTA: 校验 解压 安装 切换 健康检查 必要时回退
    OTA-->>App: 最终 result 或 error
    Note over App,BLE: 服务重启可能断开 BLE
    App->>BLE: 重连 认证 update.status
    BLE-->>App: 当前版本与持久化结果
```

| 手机负责 | 主板负责 |
| --- | --- |
| BLE 发现、连接、认证、消息分包和重组 | btd 转发请求到 updaterd |
| 显示当前版本、候选版本、更新说明和确认框 | 自己联网访问发行版，下载升级包 |
| 结束本 APP 的遥控会话，提交明确版本的安装请求 | 签名、哈希、硬件兼容性、磁盘空间和运行状态检查 |
| 显示进度，断线后查询结果 | 安装钩子、版本切换、服务重启、健康检查、回退 |

当前发布源：[Gitee 发行版](https://gitee.com/offerexe/microduck_rust/releases)。**APP 不下载 tar.zst，也不通过 BLE 传输升级包，不需要存放 Gitee 管理令牌。** 手机可以只通过 BLE 操作；主板必须具备访问发布源的网络。手机能上网不能证明主板能上网。

普通客户端固定使用 `component: "daemon"`。该包包含守护程序、网页资源、策略和控制脚本、语音模型与代码、视觉模块、servo-web 代码和 `deploy/robotd.toml`。配置切换时会更新板端 `/etc/robot/robotd.toml`。servo-web OTA 接入要求板端已有相应安装；既有语音、视觉 Python 环境由安装检查复用。它不是系统镜像升级，也不是手机应用升级。

## 2 BLE 连接和数据传输

### 2.1 固定 UUID

| 项目 | 值 |
| --- | --- |
| Service UUID | `6f5d2a10-3b47-4c8e-9a1f-2d7e8c4b6019` |
| RPC Characteristic UUID | `6f5d2a11-3b47-4c8e-9a1f-2d7e8c4b6019` |
| Android CCCD UUID | `00002902-0000-1000-8000-00805f9b34fb` |
| 请求方向 | 手机向 RPC characteristic 写入 |
| 响应方向 | 同一个 characteristic 的 Notify |
| 普通 Read | 单字节二进制 API 版本；当前为十进制 `21`，即 `0x15` |

同一个 characteristic 承担 Read、Write、Notify。Read 的 `0x15` **不是字符串 `"21"`，不是 JSON，也不能送入 NDJSON 接收缓冲区**。

连接顺序：扫描并验证 Service → 连接 → 发现 characteristic → 启用 Notify 并等待完成 → Read API 版本 → `hello` → `system.authenticate` → `system.info` / `net.status` → OTA 操作。先订阅再发送；没有订阅时板端会拒绝写入。

设备名只能辅助展示。认证后用 `system.info.serial` 绑定设备和待升级版本；它可能为 `null`，此时需由用户确认设备，不能把另一台设备的候选版本或未完成请求带过来。

### 2.2 帧格式与分包

1. 一帧 = 一个紧凑 JSON 对象的 UTF-8 字节 + 一个真实换行字节 `0x0A`。
2. 文档中的多行 JSON 仅为阅读方便，发送时必须序列化为单行。字符串内部的换行由 JSON 编码器转义为 `\n`，不能直接写入原始换行。
3. 无包头、无长度字段、无自定义分包序号、无帧 CRC。按协商后的写入上限拆分**字节**，不是按字符数拆分。
4. 普通 ATT Write 的可用长度为 `MTU - 3`；默认 MTU 23 时是 20 字节。不得假设 MTU 一定能增大。
5. 一个请求的所有分片写完后才能开始下一条请求，不能把两条 JSON 的片段交叉发送。建议使用带应答写入，每片等待写入回调成功后再发下一片。
6. 接收 Notify 时累积原始字节，找到 `0x0A` 才解码 UTF-8、解析 JSON。一个回调可能只有半帧，也可能包含多帧；中文 UTF-8 字节可能跨片。
7. 板端接收缓冲上限为 8192 字节，客户端应保证每条请求连同换行不超过 8192 字节。CRLF 也可接收，发送统一使用 LF。
8. 当前 Android 的响应行缓冲上限为 65536 字节，这是该客户端的实现限制，不是所有板端响应的统一上限。`update.show` 的诊断记录可能更大，不属于首版 OTA 的必需接口。
9. 若分片发送失败，无法确认已到达的字节数，应断开并清空缓冲，重连后查状态；不要在同一连接里从头补发整条安装请求。

ATT 写入成功只表示片段已交给 BLE 层，不代表 RPC 执行成功，更不代表升级完成。

### 2.3 JSON-RPC 约定

所有普通请求都带 `jsonrpc: "2.0"` 和唯一 `id`。建议使用字符串 ID，例如 `ota-1`，在当前连接内不重复；响应原样回传 ID。新连接清空旧请求映射，通过连接代次或会话标识丢弃旧异步结果。

成功响应读取 `result`；失败读取 `error.code`、`error.message`，可选 `error.data`。通知没有 `id`。响应字段应允许向后兼容的新增字段；请求参数严格按下文发送，服务端通常拒绝未知参数。

**线上 `update.status` 的 result 是数组。** 现有 Android Java 桥把非对象结果包装成 `{ "value": ... }` 交给 JS；这个包装不是 BLE 协议，新 Android/iOS 客户端不应照搬到线上报文中。

## 3 握手和认证

### 3.1 hello

请求：

```json
{"jsonrpc":"2.0","id":"hello-1","method":"hello","params":{"api_version":21}}
```

响应示例：

```json
{"jsonrpc":"2.0","id":"hello-1","result":{"api_version":21,"daemon_version":"0.10.2","revision":null}}
```

BLE Read 的版本由 btd 给出，`hello` 由 updaterd 回答。`hello.daemon_version` 是**运行中的更新器版本**；界面的“当前主板版本”应来自 `update.status.installed`。不能用 hello 的 `0.10.2` 判断整机已经升级到 `0.10.2`。

当前实现允许 hello 版本不一致时继续返回信息，不是强制拒绝整个连接。`API_VERSION` 也不能单独证明某个老构建已支持 Gitee；实际调用仍可能返回方法不存在、参数错误或网络源错误。

### 3.2 system.authenticate

当前 btd 在认证前只放行 `hello` 和 `system.authenticate`。PIN 必须是六位数字**字符串**，保留前导零。以下 `000000` 是现有工厂默认值，只适用于未修改 PIN 的开发板；新客户端应支持输入设备的实际 PIN。

```json
{"jsonrpc":"2.0","id":"auth-1","method":"system.authenticate","params":{"pin":"000000"}}
```

```json
{"jsonrpc":"2.0","id":"auth-1","result":{"authenticated":true,"attempts_remaining":3}}
```

错误 PIN 的响应仍是成功的 JSON-RPC envelope，但业务结果为 false：

```json
{"jsonrpc":"2.0","id":"auth-1","result":{"authenticated":false,"attempts_remaining":2}}
```

当前连接累计三次错误 PIN 后关闭会话。每次重连需要重新认证；不要自动循环猜 PIN。未认证直接调用 OTA 通常返回错误码 `14`。认证成功后仍收到 `14`，需要区分 BLE 方法限制与板端 updaterd 的授权配置，不能一律继续询问 PIN。

**部署限制：当前 btd 的 `--require-pairing` 默认关闭，源码记录了 CoreBluetooth 加密读兼容性问题；应用层 PIN 认证并不等同于链路加密。** 面向产品交付时，板端和移动端需共同完成配对、加密与自定义 PIN 的真机验证，不能仅凭认证成功声称连接已加密。此文不改变现有安全配置。

### 3.3 身份和网络

```json
{"jsonrpc":"2.0","id":"info-1","method":"system.info","params":{}}
```

```json
{"jsonrpc":"2.0","id":"info-1","result":{"name":"duck-demo","serial":"demo-serial-001","uptime_seconds":1200}}
```

```json
{"jsonrpc":"2.0","id":"net-1","method":"net.status","params":{}}
```

`net.status` 返回 `state` 和可空字段 `ssid`、`signal`、`ip4`、`ip6`、`mac`、`iface`；state 为 `connected / connecting / disconnected / unavailable`。已有 Wi-Fi 不保证能访问 Gitee，最终以 `update.check` 为准。

需要配网时可用 `net.scan {}`、`net.connect {"ssid":"...","psk":"..."}`；开放网络省略 psk。配网与 OTA 分开做，日志不要记录 PIN 或 Wi-Fi 密码。

## 4 最小 OTA 功能流程

首版只需完成握手认证和 `update.status`、`update.check`、`update.apply` 三个接口，以及 `update.progress` 通知解析。

1. 打开更新页先调用 `update.status`，展示当前版本和最近一次结果。
2. 如果 phase 不是 idle，进入“正在升级”状态，禁用安装按钮；不要调用 check 轮询发布源。
3. 空闲时，由用户点击检查触发一次 `update.check`，显示候选版本和更新说明。
4. 只有 `state = available` 才提供普通安装入口。确认框绑定设备 serial、当前版本、候选版本。
5. 用户确认后停止自己的控制输入，关闭板载语音控制，结束本 APP 的遥控/WebRTC 会话。若 servo-web 正在运行，需先在其控制入口停止。保留 BLE 连接。
6. 提交 `target: {"exact": 已确认版本}`，`options: {}`；禁用重复提交，处理进度通知并等待最终响应。
7. 最终失败、响应丢失、后台恢复或 BLE 重连后，通过 status 和 last_attempt 重新确定结果。不得自动再次 apply。

当前 Android 的准备步骤会释放控制、关闭局域网连接，然后等待约 1 秒让板端观察到会话关闭。这个等待是客户端经验值，不是协议保证；是否允许升级仍由板端 preflight 决定。

BLE 不放行 `robot.stop`、`robot.speech`、`robot.vision` 等操作。控制功能应通过现有控制通道结束，不能在 BLE OTA 通道里临时发送停机或关语音指令。

## 5 核心请求与响应

### 5.1 update.status

请求不带 component 参数，返回所有组件的数组，客户端选出 `component = daemon`：

```json
{"jsonrpc":"2.0","id":"status-1","method":"update.status","params":{}}
```

```json
{"jsonrpc":"2.0","id":"status-1","result":[{"component":"daemon","installed":"0.10.0","phase":"idle","healthy":true,"pinned":null,"last_attempt":null}]}
```

| 字段 | 类型和用途 |
| --- | --- |
| component | 字符串；普通 APP 使用 daemon |
| installed | 版本字符串或 null；当前激活的整包版本 |
| phase | 阶段字符串，见第 6 节 |
| healthy | bool 或 null；健康探测状态，不是本次 OTA 的成功标志 |
| pinned | 版本字符串或 null；固定版本策略可能影响更新 |
| last_attempt | 最近一次操作记录或 null，断线恢复的主要依据 |

升级期间仍可查询 status；部分字段来自先前缓存，phase 由进度更新。`installed` 已变或 `phase=idle` 均不能单独证明本次请求成功，应联合目标版本、最近记录和最终 outcome 判断。

### 5.2 update.check

```json
{"jsonrpc":"2.0","id":"check-1","method":"update.check","params":{"component":"daemon"}}
```

发现版本：

```json
{"jsonrpc":"2.0","id":"check-1","result":{"state":"available","installed":"0.10.0","candidate":"0.10.2","mandatory":false,"changelog":"新增 servo-web 随 OTA 更新\n同步 robotd.toml 并支持配置回退"}}
```

已是源中当前版本：

```json
{"jsonrpc":"2.0","id":"check-1","result":{"state":"up_to_date","installed":"0.10.2"}}
```

当前设备或版本策略不允许安装：

```json
{"jsonrpc":"2.0","id":"check-1","result":{"state":"incompatible","candidate":"0.10.2","reason":"component is pinned to 0.10.0"}}
```

`available.installed` 和 `changelog` 可能为 null。更新说明来自板端已校验签名的 manifest，按纯文本显示；空值使用“此版本未填写更新内容”。当前发布工具限制说明为 1–4096 个 UTF-8 字节。不要把说明作为 HTML 执行。

`mandatory=true` 表示当前版本低于该发布声明的最低支持版本；这是提示和策略信息，不是要求 APP 绕过用户确认、运行状态检查或签名校验。现有默认 `auto_apply="off"`。

正常 Gitee 检查过滤开发预发布，按语义版本选择正式版。若源比板端版本更旧，check 会返回 incompatible。客户端使用服务端判断，不要用字符串大小自行比较版本。

### 5.3 update.apply

```json
{"jsonrpc":"2.0","id":"apply-1","method":"update.apply","params":{"component":"daemon","target":{"exact":"0.10.2"},"options":{}}}
```

`target.exact` 必须来自当前设备刚刚检查并确认的 candidate。不要把它写成 `"target":"0.10.2"`，不要通过 URL 指定包，也不要在确认后改为 `"latest"`。

板端还支持 `"latest"`、`{"ref":"..."}`、`"staging"`、`{"staging_exact":"..."}`；普通用户更新界面不暴露这些开发入口。exact 的底层语义允许显式降级，因此 APP 的候选版本绑定尤其重要。

options 的默认值为 `dry_run=false`、`interrupt_sessions=false`、`from_dir` 未设置。普通 APP 统一传 `{}`。`from_dir` 指**主板文件系统**上的目录，不是手机文件路径；不在普通手机升级流程使用。`interrupt_sessions` 只跳过远程会话检查，不跳过安全运行状态、签名或哈希检查，不应用它掩盖客户端未释放会话的问题。

这是一个长请求，没有“已接受就立即返回成功”的普通结果。最终成功示例：

```json
{"jsonrpc":"2.0","id":"apply-1","result":{"outcome":"applied","from":"0.10.0","to":"0.10.2"}}
```

无需重复安装：

```json
{"jsonrpc":"2.0","id":"apply-1","result":{"outcome":"already_current","version":"0.10.2"}}
```

已自动回退：

```json
{"jsonrpc":"2.0","id":"apply-1","result":{"outcome":"rolled_back","attempted":"0.10.2","reverted_to":"0.10.0","reason":"health gate failed"}}
```

无法自动恢复：

```json
{"jsonrpc":"2.0","id":"apply-1","result":{"outcome":"stuck","version":"0.10.2","reason":"no usable previous release"}}
```

| outcome | 客户端处理 |
| --- | --- |
| applied | 安装通过；显示 to，随后重连核对 |
| already_current | 显示 version；可选 stale 数组表示安排重启的旧进程，仍可能断线 |
| rolled_back | 显示升级失败且已回退，使用 reverted_to；该字段可为 null |
| stuck | 显示需要维护，不宣称恢复成功，不自动重试 |
| dry_run_passed | 仅验证通过，字段 candidate；没有安装成功，不应在 options={} 的普通流程当作成功 |

`applied.from` 可为 null。`rolled_back` 和 `stuck` 都可以放在 **result** 内，不能只看到没有 error 就显示成功。协议没有取消升级接口；退出页面、超时和断开 BLE 都不等于取消。

## 6 进度与状态展示

apply 进行时，同一条连接会收到不带 id 的通知：

```json
{"jsonrpc":"2.0","method":"update.progress","params":{"component":"daemon","phase":"downloading","percent":42,"detail":null}}
```

非下载阶段通常没有百分比：

```json
{"jsonrpc":"2.0","method":"update.progress","params":{"component":"daemon","phase":"health_gate","percent":null,"detail":"checking robot health"}}
```

| phase | 建议显示 |
| --- | --- |
| idle | 空闲 |
| preflight | 检查升级条件 |
| checking | 检查版本 |
| downloading | 下载升级包 |
| verifying | 验证签名与完整性 |
| extracting | 解压升级包 |
| running_pre_hook | 准备依赖与配置备份 |
| swapping | 切换版本 |
| running_post_hook | 安装配置和服务 |
| applying | 重启应用服务 |
| health_gate | 检查运行状态 |
| committing | 保存升级结果 |
| rolling_back | 恢复上一版本 |

percent 为 0–100 或 null，主要表示下载进度，**下载 100% 不是升级完成**。null 时显示不定进度；detail 可为 null。未知 phase 显示通用“正在升级”及原始值，不让解析器崩溃。

下载进度有节流，慢订阅者可能丢失中间通知；客户端不能依赖收到每个百分比或严格完整的阶段序列。进度不含 request id 或 run，只带 component，需结合本地设备、操作状态和 status 判断归属，不能把旁观到的通知认定为自己这次升级成功。

重连后如需继续观察，可选发送：

```json
{"jsonrpc":"2.0","id":"watch-1","method":"update.subscribe","params":{}}
```

**此接口没有普通成功 ACK，也不会最终返回一个 result。** 它回放已缓存的最近进度，再持续推送通知；空闲时也可能没有新消息。不应放进“必须等结果才释放”的普通 RPC 队列。每个 BLE 会话最多建立一个订阅；不靠重复订阅刷新状态，断开后重新建立。缓存进度可能属于上次操作，先读 status。直接发起 apply 的客户端已能收到进度，首版无需 subscribe。

## 7 断线恢复与结果判定

提交前在本地保存设备 serial、目标版本、已有 `last_attempt.run`（如存在）和提交时间。设备切换时清空这些状态。

通常整包升级返回结果后约 5 秒会安排 updaterd、btd 重启，BLE 可能断开；响应也可能在断线前没有到达手机。只要完整请求已被板端接受，客户端离开后板端仍会继续执行。

恢复流程：重连同一设备 → 重新订阅 Notify 和认证 → `update.status`。若 phase 非 idle，继续展示运行状态，可建议每 3–5 秒查询一次 **status**。若为空闲，核对 installed、last_attempt 及本地目标；不要自动重发 apply，也不要用反复 check 代替本地状态查询。

成功后的 status 示例：

```json
{"jsonrpc":"2.0","id":"status-2","result":[{"component":"daemon","installed":"0.10.2","phase":"idle","healthy":true,"pinned":null,"last_attempt":{"at":1793850247,"component":"daemon","from":"0.10.0","to":"0.10.2","outcome":{"kind":"success"},"run":12}}]}
```

last_attempt 的字段：`at` 是操作结束时的 Unix 秒；from、to 可为 null；run 是诊断记录编号，老记录可能省略。`outcome.kind` 只有 `success / rolled_back / aborted`，后两者携带 reason。

| 观察结果 | 判断 |
| --- | --- |
| idle，installed 等于目标，最近匹配记录 success | 已完成并激活目标版本 |
| idle，最近匹配记录 rolled_back | 显示已回退；实际版本以 installed 为准 |
| idle，最近匹配记录 aborted | 被拒绝或操作未完成，显示 reason 并由用户处理后重新确认 |
| 记录缺失、目标不符或属于旧操作 | 显示“结果待确认”，查看 log；不推断成功，也不自动重试 |

注意三套不同标记：检查用 `state`；安装最终响应用 `outcome` 字符串；日志用 `outcome.kind` 对象。不要复用一个枚举解析三种结果。历史记录的 to 是操作目标信息，不能替代当前 installed；日志 success 也必须与当前版本和目标一起判断。

## 8 错误码与恢复动作

错误响应示例：

```json
{"jsonrpc":"2.0","id":"check-1","error":{"code":5,"message":"Gitee request failed: HTTP 403 Forbidden (rate limit exceeded; wait before checking again)"}}
```

示例 message 为说明性文字，实际可能包含 URL 和具体原因；不要按整段英文精确匹配。error.data 为可选 JSON。

| code | 名称 | 移动端处理 |
| --- | --- | --- |
| -32700 | PARSE_ERROR | 检查 UTF-8、NDJSON、分片完整性 |
| -32600 | INVALID_REQUEST | 检查 JSON-RPC envelope |
| -32601 | METHOD_NOT_FOUND | 检查方法名和板端版本 |
| -32602 | INVALID_PARAMS | 检查参数拼写、类型、extra fields、target 形状 |
| -32603 | INTERNAL_ERROR | 展示详情；可能是 updaterd/configd 服务不可达 |
| 1 | BUSY | 查询 status 等待，不重复安装 |
| 2 | UNKNOWN_COMPONENT | 普通 APP 应固定 daemon |
| 3 | PROTOCOL_MISMATCH | 提示接口不兼容，核对板端版本；当前 hello 不做全局硬拒绝 |
| 4 | PREFLIGHT_FAILED | 检查停止运动、远控会话、磁盘、时间同步等具体原因 |
| 5 | NETWORK | 检查主板网络、发布源和限流 |
| 6 | VERIFICATION_FAILED | 签名或哈希校验失败；停止安装，交维护人员处理 |
| 7 | INCOMPATIBLE | 硬件、模型接口、schema 或版本策略不匹配 |
| 8 | HOOK_FAILED | 安装钩子失败，查看 log 和依赖情况 |
| 9 | HEALTH_CHECK_FAILED | 健康检查失败，查询实际版本及回退结果 |
| 10 | ROLLBACK_FAILED | 自动恢复失败，需要维护 |
| 11 | NOT_INSTALLED | 选择的本地版本不存在 |
| 12 | WOULD_DOWNGRADE | 自动目标会降级；不要改 exact 来绕过正常更新策略 |
| 13 | ARCHIVE_TOO_LARGE | 包超过限制，需要发布端处理 |
| 14 | PERMISSION_DENIED | 区分未认证、BLE 禁用方法和 updaterd 未授权 btd |

Gitee 的 `403 Forbidden (Rate Limit Exceeded)` 是限流，不能据此判断仓库私有。显示“发布服务限流，稍后再试”，暂停密集检查；未提供 Retry-After 时不能承诺恢复时间。也可能收到普通 403、404 或连接失败，应保留服务端详情供诊断。

所有失败分支清理当前候选按钮状态；再次安装必须重新确认。网络中断或客户端超时尤其不能触发自动 apply 重试。

## 9 可选维护接口

下表是 **板端 BLE 允许的能力**。现有 APK 的 JS 桥只开放核心 OTA 方法；新客户端直连 BLE 可按需实现扩展。

| 方法 | params | 返回或用途 |
| --- | --- | --- |
| update.log | `{"limit":10}` | LogEntry 数组，用于最近操作诊断 |
| update.listInstalled | `{"component":"daemon"}` | 数组；每项有 version、active、golden、source_revision，其中 source_revision 可为 null |
| update.rollback | `{"component":"daemon"}` | 回退到板端可用旧版，最终结果同 ApplyResult；需用户确认 |
| update.select | `{"component":"daemon","version":"0.10.0"}` | 激活已安装版本，最终结果同 ApplyResult；版本从 listInstalled 选择 |
| update.show | `{"run":12}` 或 `{"run":null}` | 指定或最近运行的详细诊断；可能超过 64 KiB，不建议首版通过 BLE 实现 |
| update.subscribe | `{}` | 持续通知，无普通成功响应 |

`update.pin`、`update.resetToGolden`、读写 pairing PIN 的 system 方法被 BLE 拒绝，返回 `14`。没有 `update.cancel`。普通 APP 不提供改信任公钥、强制安装、执行 apt 或执行 shell 的入口。

板端要求 `allow_users` 包含 btd 才能通过其 Unix socket 执行更新操作；socket 用户组权限和此授权均由板端部署处理，手机不能通过 JSON 声明自己是管理员。

## 10 Android 与 iOS 实现要点

### 10.1 公共传输层

建议拆为 BLE 连接状态、串行分片写队列、NDJSON 字节重组器、按 id 分发的 pending 请求表，以及 OTA 业务状态机。

```text
sendRpc(method, params):
    创建唯一 id，在 pending 中注册响应处理
    UTF8(JSON.stringify(envelope) + LF)
    将整帧送入串行写队列，逐片等待 ATT 写入完成
    整帧写完后，允许下一帧写入；当前 RPC 在 pending 中继续等待

onNotify(bytes):
    追加原始字节
    循环取出 LF 之前的完整行，再解码 UTF8 并解析 JSON
    若有 id：分发对应 result/error
    否则若 method == update.progress：更新当前设备的进度

onDisconnect():
    清空分片和字节缓冲，结束旧连接的 pending 等待
    将未确认安装标记为结果未知，保留设备和目标供恢复
    重连认证后读 status；不自动再次 apply
```

“写入串行”不等于“等 apply 最终响应后才允许任何 RPC”。否则数分钟的 apply 会挡住 status，subscribe 则会永远挡住后面的命令。板端已把长操作、状态查询和订阅分到不同上游通道；新客户端应保留这种并发能力。

### 10.2 Android

现有参考实现 `DuckBle.java` 请求 MTU 185，失败则按实际 MTU 工作；使用 `WRITE_TYPE_DEFAULT`，等待 `onCharacteristicWrite`，Notify 中按 LF 重组。启用本地通知后还写入 CCCD；等待完成再读 characteristic 的 API 字节。

针对 Android 12 及以上目标版本，扫描和连接需按系统要求声明并运行时申请 `BLUETOOTH_SCAN`、`BLUETOOTH_CONNECT`；旧版本权限另行适配。详见 [Android Bluetooth permissions](https://developer.android.com/develop/connectivity/bluetooth/bt-permissions)。

### 10.3 iOS

在 Info.plist 中提供 `NSBluetoothAlwaysUsageDescription`，处理用户拒绝授权和蓝牙关闭状态后再开始连接。兼容 iOS 13 以前部署目标时还需按 Apple 要求提供旧用途说明键，见 [Apple 蓝牙用途说明](https://developer.apple.com/documentation/bundleresources/information-property-list/nsbluetoothalwaysusagedescription)。

使用 CoreBluetooth 的 Central 流程发现相同 Service 和 characteristic。通过 `setNotifyValue(true, for:)` 订阅，并等待通知状态回调成功；不手动写 CCCD。见 [Apple 通知配置 API](https://developer.apple.com/documentation/corebluetooth/cbperipheral/setnotifyvalue(_:for:))。

写入建议使用 `.withResponse`，等待对应写入回调。分片长度不超过 `maximumWriteValueLength(for: .withResponse)`；首次联调可保守使用 `min(20, 系统返回上限)`，避免未经验证的大包行为。见 [Apple 写入 API](https://developer.apple.com/documentation/corebluetooth/cbperipheral/writevalue(_:for:type:)) 和 [写入长度 API](https://developer.apple.com/documentation/corebluetooth/cbperipheral/maximumwritevaluelength(for:))。

读取 API 字节和接收 Notify 都可能进入 `didUpdateValueFor`，需用连接阶段区分原始版本字节与后续 JSON 流。业务解析和 OTA 状态机与 Android 共用同一协议。

### 10.4 超时与现有 APK 差异

当前 APK 的 native 层普通 bleRpc 超时 110 秒，JS 等待 125 秒；apply native 等待 3600 秒，JS 等待 3605 秒。连接等待 25 秒，每个写入片段等待 8 秒。这些是现有客户端参数，不是板端承诺的完成期限。

新客户端至少将 apply 设为长操作。可根据进度刷新“仍在工作”的状态，长时间静默时通过 status 确认，而不是直接判安装失败。连接初始化、普通查询、安装和永久订阅应使用不同超时策略。前后台切换后重新确认连接和状态。

| 项目 | 现有 APK | 新客户端接入注意 |
| --- | --- | --- |
| OTA 请求 | status、check、apply | 三者可完成首版 |
| 进度 | 直接接收 apply 附带通知 | 无需先 subscribe |
| 并发 RPC | Java synchronized rpc，加单线程执行器 | 长请求期间难以插入 status；建议按公共传输层拆分写队列与等待表 |
| 认证 | system.info 失败且 code=14 后，尝试一次默认 PIN | 新客户端应支持实际 PIN，不循环默认认证 |
| 原始数组结果 | Java 包装为 value 后给 JS | 直连协议保留 result 数组 |
| API 字节 | 读取，但当前 Android 未按该值拒绝连接 | 保留版本诊断信息，逐方法处理不兼容 |
| 可选维护接口 | 未全部加入 JS 桥白名单 | 板端支持不等于现有 APK 已开放 |

## 11 联调验收清单

| 场景 | 验收结果 |
| --- | --- |
| MTU 23、中文说明跨片、一回调多帧 | 无乱码、不丢帧，所有响应按 id 分发 |
| API Read 得到 0x15 | 识别为版本，不污染 JSON 缓冲 |
| 错误 PIN、自定义 PIN、重连 | 按 attempts_remaining 提示，重连重新认证 |
| status 的数组与 null 字段 | 能显示当前版本，空值不崩溃 |
| 无新版本、不兼容、说明为空 | 按三种 check.state 正确展示 |
| 运行语音、存在远控、servo-web 正在运行 | 安装被拒绝或钩子检查失败，展示原因，不自动重试 |
| 正常安装 | 只提交一次 exact；中间进度与最终 outcome 分开处理 |
| 下载 100%，后续验证或健康检查未完 | 不提前显示完成 |
| 升级中断蓝牙、杀 APP、重启 APP | 主板可继续；重连从 status 恢复，无重复 apply |
| 成功后 btd 重启 | 允许短暂断连，重连能确认目标版本 |
| 自动回退与 stuck | 分别显示已恢复和需要维护，均不显示成功 |
| 请求间切换另一台鸭子 | 丢弃旧候选、旧进度和旧响应 |
| Gitee 限流、签名失败 | 体现不同原因，不绕过验证，不密集重试 |
| subscribe 后仍发送 status/apply | 无普通 ACK 等待死锁，不重复订阅 |

发布前 Android 与 iOS 各完成至少一次真实 BLE 升级及断线恢复测试；Mock 成功不能替代系统蓝牙、后台行为和板端配对验证。

## 12 源码定位

以下路径相对于仓库根目录；完整部署及打包说明见 [Gitee OTA 文档](gitee-ota.md)。

| 路径 | 内容 |
| --- | --- |
| `duck-ipc-proto/src/lib.rs` | API_VERSION、方法、参数、结果、错误码的权威类型定义 |
| `btd/src/gatt.rs`、`btd/src/bluez.rs`、`btd/src/framing.rs` | UUID、单字节 Read、Notify 与 NDJSON |
| `btd/src/session.rs`、`btd/src/route.rs`、`btd/src/main.rs` | PIN 会话、BLE 白名单、当前配对默认值 |
| `updater/src/ipc.rs` | apply 进度、无 ACK 订阅、status 缓存、客户端断开后继续执行 |
| `updater/src/engine.rs`、`updater/src/preflight.rs` | check、安装、回退与运行状态检查 |
| `updater/src/source/gitee.rs`、`updater/src/source/http.rs` | Gitee 附件查询、请求复用、限流提示 |
| `APP/android/app/src/main/java/cn/microduck/controller/DuckBle.java` | 现有 Android GATT 和 RPC 实现 |
| 同目录 `BleHandshake.java`、`MainActivity.java` | 默认 PIN 兼容、方法白名单和超时 |
| `APP/android/app/src/main/assets/ota.js`、`app.js` | OTA 页面状态机、说明展示与升级前控制释放 |
| `APP/android/app/src/main/assets/tests/ota.test.cjs` | 现有 APP 的 OTA 业务测试 |

`APP/` 当前受仓库忽略规则影响，本地存在不等于同事 clone 后一定有；交接时以本协议与样例为独立接入材料，需要参考 Java/JS 实现时另行确认源码已提供。
