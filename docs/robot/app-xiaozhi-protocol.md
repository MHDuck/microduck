# MicroDuck 小智对话接口 · API 24

适用于分支 `feature/xiaozhi-text` 的 Android 0.1.30 和 Rust `voiced`。部署见 [板端安装和验收](../design/xiaozhi-integration.md)，绑定交互见 [首次绑定方案](xiaozhi-binding.md)。此文件取代工作区外层早期的 `voice.chat` 设计稿。当前由整台设备共享一个云会话，未实现旧稿的 `conversation_id`。

## 1. 传输与权限

App 设置在「功能 → 小智对话」。输入随板分发的对话密钥，点「查询」，再打开开关。密钥由首次安装生成，与蓝牙 PIN、网页的六位设备码和云端令牌各自独立。

App 按原方式连接鸭子。原 8443 WebSocket 只做 WebRTC 信令，JSON-RPC 业务消息统一走现有 `control` DataChannel。小智与 `robot.health`、`app.control` 共用同一个 DuckRTC 实例和请求编号序列。无需设置新地址、端口、握手或通道。请勿把业务 JSON 发给信令端口。

```js
// 在 App 现有控制会话中调用，key 为该板的对话密钥
const status = await rtc.rpc('voice.chat', { op: 'status', key }, 4500)
```

- 板端 `mediad` 按方法分发到本机 `/run/voiced/voice.sock`，一行一条 UTF-8 JSON，含换行最多 8192 字节。对话进程仅监听这个 Unix socket。板端开启对话后主动连接云端。App 无需连接小智云。
- 控制通道未就绪或只有 BLE 时对话不可用。断开或换设备后清空密钥、草稿、设备码，忽略过期响应。重连后重新输入密钥并查状态。不会自动重发文字或切换到别的入口。
- 原网关未实现此方法时请升级 `mediad`。若语音服务未装或未运行，原有控制方法仍可使用。只在可信网络测试。现有信令缺少用户账号鉴权，不要将板端端口映射到公网。量产前还应验证设备归属、密钥分发和云端配额限制。

## 2. 一个方法，七个操作

请求遵守 JSON-RPC 2.0，`id` 必填，非负整数或字符串。相同连接上通过 `id` 对应响应。每个 `params` 都必须有字符串 `key` 和 `op`，表中列出其余字段。所有操作都要求密钥。未知字段会拒绝。禁止上传音频、URL、文件名、命令及上游原始消息作为控制参数。

| op | 额外请求字段 | result 与副作用 |
| --- | --- | --- |
| `status` | 无 | 服务快照，含最近一轮。不联网查 OTA，不启动功能。 |
| `enable` | 无 | 返回快照。关闭时开始异步检查绑定。已开启时返回当前状态，重复点击不会换码。 |
| `restart` | 无 | 仅在开启时使用。中止当前轮，清除旧码，重查 OTA 并建立新会话。适用于绑定后、码过期、故障恢复或重新开始会话。 |
| `submit` | `turn_id`、`text` | 立即返回轮次快照。只在 ready 或 standby 状态受理新轮。 |
| `turn` | `turn_id` | 查询指定轮，返回轮次快照。断线后可查。 |
| `cancel` | 当前活动的 `turn_id` | 打断生成或播放，丢弃旧云连接，重新检查并连接。返回服务快照。旧轮为 cancelled。 |
| `disable` | 无 | 任意阶段可关，取消工作、终止本轮播放器、清空设备码和云会话。返回 disabled。重复关闭无副作用。 |

`turn_id` 为 1 至 64 个 ASCII 字母、数字、下划线或连字符，建议随机 UUID。每轮新建，不用 RPC id 代替。同一 ID 和相同去首尾空白后的文本重发只返回缓存。相同 ID 配不同文本会被拒。设备只执行一轮，内存保留最近 32 轮，含取消和失败，关闭开关仍可查询。进程重启或旧记录被淘汰后不再去重。若结果未知，请先查询，不应盲目重播。

`text` 为最终文字。去除两端空白后为 1 至 1024 个 UTF-8 字节，内部允许制表符和换行，其他控制字符被拒。上限属于板端校验，小智云可能有更严格的限制。打字和手机听写走同一路径。听写先填草稿，用户点「发送」才提交。聊天文本不经过动作口令解析。

## 3. 快照

首次打开可能依次看到以下响应，数字和文字均为示例。

```json
{"jsonrpc":"2.0","id":1,"result":{"enabled":true,"state":"checking","activation_code":null,"error":null,"turn":null}}
{"jsonrpc":"2.0","id":2,"result":{"enabled":true,"state":"needs_binding","activation_code":"001234","error":null,"turn":null}}
{"jsonrpc":"2.0","id":3,"result":{"enabled":true,"state":"ready","activation_code":null,"error":null,"turn":null}}
```

| 服务字段 | 含义 |
| --- | --- |
| enabled | 是否已请求开启。等待绑定、故障时也为 true，只有 disabled 为 false。 |
| state | disabled 关闭，checking 检查绑定，needs_binding 等绑定，connecting 建连，ready 可发，standby 云空闲连接已断、下次提交重连，thinking 正在等回复，speaking 正向播放器写入或等待排空，error 需要处理故障。 |
| activation_code | 仅 needs_binding 返回六位字符串，保留前导零。五分钟为本地显示上限，真实有效期由云决定。 |
| error | 服务级错误字符串，正常为 null。 |
| turn | 最近受理的轮次快照或 null。开始新会话、关开关后也可能看到上一轮。要判断当前是否在播报，应看服务 state。 |

`submit` 和 `turn` 的 result 为下面的轮次对象，其他操作的 result.turn 也采用同一结构。

```json
{"jsonrpc":"2.0","id":5,"result":{"turn_id":"t-01","state":"completed","reply_text":"你好呀！","truncated":false,"emotion":"happy","failure":null}}
```

| 轮次字段 | 含义 |
| --- | --- |
| turn_id | 由 App 分配的轮次标识 |
| state | thinking、speaking、completed、cancelled、failed。后三者为终态。 |
| reply_text | 累加 `tts.sentence_start.text` 的完整快照，App 用它替换现有字幕。不会把 STT 回显或 LLM 表情当回答。云无字幕时可为空。 |
| truncated | 超过 4096 字节后保留合法 UTF-8 前缀，置 true，音频继续。 |
| emotion | 最近的 `llm.emotion`，最多 32 个字符，可为 null。 |
| failure | 失败原因字符串，非失败为 null。 |

本版使用查询，无额外推送方法。App 在检查、连接、生成及播报期间每 500 ms 查一次，等待绑定和空闲时每 5 秒查一次。只保持一条查询在途。关闭、出错或退后台后停止轮询，返回前台只查状态。断开 App 不会自动关闭板端。已听到声音无法仅靠软件确认，speaking 表示首包已写入播放器，completed 表示至少一帧解码、收到 tts.stop 且 aplay 正常结束。

## 4. 错误处理

```json
{"jsonrpc":"2.0","id":20,"error":{"code":1,"message":"BUSY"}}
{"jsonrpc":"2.0","id":21,"result":{"enabled":true,"state":"error","activation_code":null,"error":"TEXT_UNSUPPORTED","turn":{"turn_id":"t-02","state":"failed","reply_text":"","truncated":false,"emotion":null,"failure":"TEXT_UNSUPPORTED"}}}
```

| 顶层 error.code | 可能的 message |
| --- | --- |
| -32700、-32600 | JSON 解析失败、ID_REQUIRED 或非法请求。只发送单行 JSON 文本。 |
| -32601、-32603 | 网关未实现 voice.chat、无法连接 voiced 等 |
| -32602 | INVALID_PARAMS、INVALID_TEXT_OR_ID、TURN_CONFLICT、TURN_NOT_FOUND、NOT_ACTIVE。原网关也可能返回具体参数解析提示。 |
| 14 | ACCESS_DENIED，密钥错误 |
| 1 | DISABLED、NEEDS_BINDING、NOT_READY、BUSY、WORKER_DOWN |

异步错误在 `result.error` 或 `result.turn.failure`。排除原因后执行 restart，用户决定是否另开新轮。

| 错误 | 处理 |
| --- | --- |
| CODE_EXPIRED | 清除旧码，重查绑定。 |
| OTA_UNAVAILABLE、OTA_HTTP、OTA_INVALID | 查网络、时间、证书、OTA 地址和响应结构。无效响应不会发假设备码。 |
| WS_AUTH、WS_UNAVAILABLE、WS_CONFIG、HELLO_TIMEOUT、BAD_HELLO | 检查设备身份、授权、WSS、协议 v1 和服务端会话 ID。 |
| TEXT_UNSUPPORTED、CLOUD_REJECTED | 云端拒绝文本或报告错误。单独测试长短句，确认是否有纯文本能力。 |
| DISCONNECTED、WRONG_SESSION、BAD_EVENT、TURN_TIMEOUT | 当前轮中断、会话不匹配、事件异常或超过 90 秒。不会自动重发。 |
| BAD_AUDIO_FORMAT、BAD_OPUS、NO_AUDIO、OPUS_MISSING、OPUS_INIT、PLAYBACK_FAILED | 查服务端原始 Opus 格式、libopus、aplay、播放设备权限和声卡占用。 |

## 5. 在原控制连接上联调

电脑连接同一可信网络，在浏览器打开板端已有控制页 `http://192.168.1.50:8080/`（换成设备地址）。按页面提示连接，等待 control 就绪。在开发者工具控制台调用该页已有的 `call` 函数。以下命令按步骤执行，第三个参数仅关闭正常请求和回包的页面日志，开发者控制台仍会显示结果，测试结束请关闭页面。

```js
const chatKey = prompt('输入本机对话密钥')
const voice = (op, fields = {}) => call('voice.chat', { op, key: chatKey, ...fields }, true)
await voice('status')
await voice('enable')
await voice('status')  // checking 或 connecting 时稍后再查
// 仅在网页绑定完成后或需要重新检查时执行
await voice('restart')
await voice('status')  // 等到 ready 或 standby
```

```js
const firstId = 'chat-' + Date.now()
await voice('submit', {turn_id: firstId, text: '你是谁？'})
// 同一控制连接同时查询对话和机器人，无需运动
await Promise.all([voice('turn', {turn_id: firstId}), call('robot.health', {}, true)])
await voice('turn', {turn_id: firstId})  // 重复查询到 completed，核对字幕和播放
const nextId = 'chat-' + Date.now()
await voice('submit', {turn_id: nextId, text: '讲个故事'})
await voice('cancel', {turn_id: nextId})  // 在生成或播放时执行
await voice('turn', {turn_id: nextId})    // cancelled
await voice('disable')
await voice('status')  // disabled
await call('robot.health', {}, true)  // 原控制仍可用
```

### 原始报文示例

以下为同一条 control 通道上发送的 JSON。每行一个请求。接入时由原有 RPC 客户端分配 id，替换示例密钥，确保不会与其他请求重号。

```jsonl
{"jsonrpc":"2.0","id":1,"method":"voice.chat","params":{"op":"status","key":"YOUR_BOARD_KEY"}}
{"jsonrpc":"2.0","id":2,"method":"voice.chat","params":{"op":"enable","key":"YOUR_BOARD_KEY"}}
{"jsonrpc":"2.0","id":3,"method":"voice.chat","params":{"op":"status","key":"YOUR_BOARD_KEY"}}
```

若看到 needs_binding，先在网页添加，再执行第 4 条。已 ready 时可直接执行第 6 条。等待第 5 条返回 ready 才能提交新文字。

```jsonl
{"jsonrpc":"2.0","id":4,"method":"voice.chat","params":{"op":"restart","key":"YOUR_BOARD_KEY"}}
{"jsonrpc":"2.0","id":5,"method":"voice.chat","params":{"op":"status","key":"YOUR_BOARD_KEY"}}
{"jsonrpc":"2.0","id":6,"method":"voice.chat","params":{"op":"submit","key":"YOUR_BOARD_KEY","turn_id":"t-01","text":"你是谁？"}}
{"jsonrpc":"2.0","id":7,"method":"voice.chat","params":{"op":"turn","key":"YOUR_BOARD_KEY","turn_id":"t-01"}}
{"jsonrpc":"2.0","id":8,"method":"voice.chat","params":{"op":"submit","key":"YOUR_BOARD_KEY","turn_id":"t-02","text":"讲个笑话"}}
{"jsonrpc":"2.0","id":9,"method":"voice.chat","params":{"op":"cancel","key":"YOUR_BOARD_KEY","turn_id":"t-02"}}
{"jsonrpc":"2.0","id":10,"method":"voice.chat","params":{"op":"turn","key":"YOUR_BOARD_KEY","turn_id":"t-02"}}
{"jsonrpc":"2.0","id":11,"method":"voice.chat","params":{"op":"disable","key":"YOUR_BOARD_KEY"}}
{"jsonrpc":"2.0","id":12,"method":"voice.chat","params":{"op":"status","key":"YOUR_BOARD_KEY"}}
```

第 7 条可重复查询，等第一轮结束再发第 8 条。第 9 条须在第二轮进行中发送。若回复过快，NOT_ACTIVE 表示已经没有可取消的这轮对话。使用新的 turn_id 重测。板内 Python 诊断命令和自动验收步骤见[部署说明](../design/xiaozhi-integration.md)。
