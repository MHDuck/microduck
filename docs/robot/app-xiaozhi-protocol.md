# MicroDuck 手机语音与小智对话接入指南 · API 25

给维护现有机器人 App 的开发和测试人员。适用于 Android、iOS 及跨平台客户端。文中的示例基于既有控制连接，阅读和联调不需要额外的示例工程。

**本次只新增一个 JSON-RPC 方法 `voice.chat`。** 继续使用原有「按住说话」入口。松开后，手机先匹配完整口令。“坐下”只走原动作，“你会坐下吗？”在小智就绪时自动发给小智。手动聊天框只发文字。机器人负责回答和播报。

**建议开发顺序**　先在现有连接上跑通 `status`，再接开关与首次绑定。用手动输入完成一轮“提问 → 字幕 → 结束”后，将同一个发送函数接入语音未命中分支。最后补齐打断、失败恢复和多端测试。

| 你要做的事 | 看哪里 |
| --- | --- |
| 改哪些页面、从哪个回调接入、如何避免误动作 | 第 1 节 |
| 组装请求、复用连接、生成轮次 ID | 第 2 节 |
| 实现首次绑定、状态显示、字幕与打断 | 第 3 节 |
| 实现错误提示、掉线恢复、去重 | 第 4 节 |
| 跑通七个操作、验证语音分流、逐项验收 | 第 5 节 |

> **先确认手里的客户端。** 工程 `feature/xiaozhi-text` 的 `d540c3a` 已有统一语音入口。较早的 `16a4c7d` 和此前发放的 Android 0.1.31 APK 仍有两个入口。仅看版本号无法区分，检查是否已有 `routeSpeech` 与 `submitSpeech`。已有就直接复用，无需再创建录音器、控制连接或轮询器。

## 1. App 改造清单与语音分流

### 1.1 先对照页面和代码

| 模块 | 必须实现的配合 |
| --- | --- |
| 连接与 RPC | 在已有方法白名单加入 voice.chat。共享原请求 ID、队列和响应匹配逻辑。保持原摇杆、视频、健康查询和通知处理不变 |
| 功能入口 | 保留控制页「按住说话」，增加小智状态、字幕和打断按钮。功能页「小智对话」管理开关、刷新、绑定、重连和手动发文字。「去按住说话」跳转到统一入口 |
| 手机语音 | 松开后只分流一次最终识别结果。原口令优先，无匹配且小智可用时直接发整句文字，无需二次点发送。告知用户未匹配的话会送往小智。不上传音频、临时片段或音频 URL |
| 手动文字 | 聊天框用户点发送才提交。即便输入“坐下”，也只聊天。语音提问不能清空尚未发送的手动草稿 |
| 功能隔离 | 命中口令就沿用原控制、动作、音效或确认流程。小智开关仅影响聊天分支，不改变原板载关键词开关 robot.speech，不从回答或情绪解析运动指令 |
| 回答 | 用轮次 ID 更新同一条消息，展示累计字幕和可选情绪。声音由机器人播放，手机无需再次朗读 |
| 生命周期 | 就绪、重连、切回前台时查 status。断开或换设备时使旧请求失效。后台停轮询和听写，不自动关闭整机对话 |
| 兼容性 | 初次 status 探测失败只影响对话卡片。不要为小智新增连接、登录页、密钥输入或 HTTP 降级重发 |

**Android 参考工程**　下表路径相对 `APP/android/app/src/main/`。其他客户端按同样的事件和数据结构接入。

| 文件 | 开发时重点核对 |
| --- | --- |
| `assets/duck-core.js` | `DuckRTC.rpc` 白名单包含 voice.chat。沿用现有 id 分配和 pending 表 |
| `assets/phone-voice.js` | `routeSpeech(text, options)` 使用原口令表，返回 command、chat 或 reject。原 `parse` 仍保留，单看它返回 null 无法区分无匹配和参数超限 |
| `assets/app.js` | `beginPhoneSpeech` 收到最终文本后只判断一次。command 调 `executePhoneCommand`，chat 调 `chat.submitSpeech`。reject 只提示。保留原连接代次、录音 session、松手和前台检查 |
| `assets/voice-chat.js` | `DuckVoiceChat.mount(document, rtcRpc)` 和 `sync` 维护唯一的对话状态。语音和文字共用 submit、轮询、字幕和 cancel。基础界面用 status 读最近一轮。扩展时用 turn 核实指定轮次 |
| `assets/index.html`、`assets/style.css` | 接入对话卡片、绑定提示、输入、字幕、错误和打断按钮。用户文本和回复均按纯文本显示，禁止作为 HTML 渲染 |
| `java/cn/microduck/controller/MainActivity.java` | 复用手机录音入口 phoneSpeechStart、phoneSpeechFinish、phoneSpeechCancel。拒绝麦克风权限时仍可打字 |

**还需客户端实现或核对的部分**　参考界面已有基础开关、设备码、最新一轮字幕与打断。若基于此版本发布，重点补齐提交前暂存本轮原文和 ID、超时后按 ID 查 `turn`、异步失败后可恢复原文、其他终端占用时防止误打断。第 4 节说明处理顺序。协议不提供用户输入历史、轮次归属字段或完整聊天记录。

### 1.2 同一次录音只能选一个分支

先在手机完成下图中的判断，再选择是否调用接口。口令可以在小智关闭、待绑定、播报中或连接出错时独立处理。仍须满足原控制流程本身的连接和安全条件。

```text
按住说话 → 松开 → 当前设备、当前录音的最终文字
  ├─ 非最终、已取消、过期、重复、空白或识别失败 → 丢弃
  └─ App 按原口令表和当前参数配置匹配整句
       ├─ 命中有效口令 → 原处理函数 → 结束，不提交小智
       ├─ 参数模板命中但数值或单位不合法 → 提示并结束
       └─ 未命中 → 检查小智是否可发
            ├─ 已开启且 ready / standby → 自动发一次 submit
            └─ 其他情况 → 提示原因，不排队、不自动打开或重发

聊天框手动打字 → 点击发送 → 检查是否可发 → submit
小智返回字幕 → 显示文字，不进入口令匹配
```

**“有关键词”沿用现有完整口令的定义。** 复用原 30 项中英文固定口令和 10 类参数模板。保留“小鸭”“请”等前缀、同义说法、单位和用户配置。禁止用 `includes("坐下")` 或自行截取前半句。动作失败、姿态已经满足、需要触屏确认，都表示已选中原口令分支。不要把错误处理写成“执行失败就聊天”。

| 手机最终识别结果 | 应走的路径 | 新增 submit 次数 |
| --- | --- | --- |
| 坐下、小鸭请坐下、Sit down | 现有 sit 目标姿态流程，已坐下则保持，不直接切换姿态 | 0 |
| 前进两步、停止 | 原运动和停止逻辑。说“停止”不会替代「打断小智」 | 0 |
| 关机、重启 | 保留原触屏确认。取消确认也不聊天 | 0 |
| Hello、打招呼 | 原音效口令，即使此时播放失败也不转发 | 0 |
| 前进101步（默认上限 100）、左移两步 | 已识别参数模板但参数不可用，本地提示 | 0 |
| 你会坐下吗？、不要坐下、先前进再坐下 | 整句未命中，不执行其中任何动作。可发时只给小智原句 | 可发时 1 |
| 讲个笑话、今天有点累 | 自动提交，显示回答与播报状态 | 可发时 1 |
| 未匹配但小智关闭、待绑定、忙碌或异常 | 提示开关、绑定、等待或重连，不自动补发 | 0 |

只有在 control 就绪、App 在前台、当前机器人对话状态已确认、`enabled=true`、`state` 是 ready 或 standby，且没有正在提交的小智写操作时，才可发新问题。旧查询迟到时不能覆盖本轮。聊天文本只清理首尾空白并做第 2 节校验。匹配口令时去掉的标点、前缀或空格应在聊天原句中保留。

### 1.3 最终识别回调怎么接

保留原按住、松开、取消和权限流程。将原“未匹配就结束”的判断改为下面三种结果。返回 `null` 的旧匹配器可能把“不是口令”和“口令参数错误”混为一类，升级时要先拆开。参考工程的 `routeSpeech` 已区分这两类。

```text
收到最终识别结果(result, task)
  如果已取消、尚未松手、退到后台、录音 session 不符、已处理或已换设备 → 返回
  立即标记 task 已处理，避免重复回调
  route = 按原口令表匹配(result.text, 当前语音参数)
  如果 route.kind == "command" → 调原执行函数(route.command, task)，结束
  如果 route.kind == "reject"  → 提示重说或参数无效，结束
  如果 route.kind == "chat"    → 进入下方共用发送逻辑(route.text, 手机语音)

手动点击发送 → 直接进入共用发送逻辑(输入框文字, 手动输入)

共用发送逻辑(text, 来源)
  若不可发 → 显示原因，结束。不要自动 enable、自动 cancel 或缓存待发语音
  校验文字 → 锁住重复提交 → 为本轮生成 turn_id
  暂存当前机器人标识、turn_id、原文和来源 → 只发一次 submit
  受理后更新本轮气泡，按状态轮询。仅手动发送成功受理后清除对应草稿
  明确被拒绝 → 保留原文，提示原因。结果不确定 → 按第 4 节查原轮次
```

录音 `session` 仅用于手机关联本次录音。它与第 2 节的请求 `id`、对话 `turn_id` 各自独立。**不要在动作异常回调里调用小智。** 语音“停止”保留原运动语义。要停止小智播报，让用户点「打断小智」。

## 2. 在现有连接上调用七个操作

### 2.1 第一次请求

连接机器人的方式保持不变。等现有 WebRTC 的 `control` DataChannel 打开，再发送下列请求。若当前只有 BLE、发现了 IP 或能打开网页，仍要等待 control 就绪。原 8443 WebSocket 负责信令，不接收这条业务 JSON。

```js
// rtc 为已有实例。若有客户端方法白名单，先加入 'voice.chat'。
const chat = (op, fields = {}) => rtc.rpc('voice.chat', {op, ...fields}, 4500)
const snapshot = await chat('status')
```

现有 `DuckRTC.rpc` 成功时直接返回 `result`，失败时拒绝 Promise。协议错误通常带 `code`、`message` 和可选 `data`，本地超时或断线可能只有 `message`。原生客户端直接收发 JSON 时，先按 `id` 找到请求，再根据该请求的 `op` 解析 `result` 或处理顶层 `error`。

**首个请求与一个可能的响应**

```json
{"jsonrpc":"2.0","id":101,"method":"voice.chat","params":{"op":"status"}}
```

```json
{"jsonrpc":"2.0","id":101,"result":{"enabled":false,"state":"disabled","activation_code":null,"error":null,"turn":null}}
```

这里的 `disabled` 说明接口可调用，当前对话开关关闭。不能据此判断是否已绑定。若收到 `ready` 或 `standby`，直接允许输入，无需先重启或重复开启。

沿用已有控制会话的访问权限。手机无需建立小智云对话连接、上传录音、接收音频流或填写额外密钥。任何能使用同一机器人控制通道的客户端都能查询当前对话和设备码，注意第 4 节的多端处理。

### 2.2 参数和返回类型

**请求格式**　一个 DataChannel 消息承载一个 UTF-8 单行 JSON 对象。使用 `jsonrpc="2.0"`、`method="voice.chat"`、必填 `id` 和 `params`。不发批量数组或省略 id 的通知。参数名严格区分大小写，未知字段会被拒绝。不要带旧试用版的 `key`，也不传 `conversation_id`、token、文件或二进制内容。建议完整 JSON 序列化后不超过 8191 字节。

| 用户动作 | params.op | 其他必填字段 | 返回 result | 执行规则 |
| --- | --- | --- | --- | --- |
| 自动同步、手动刷新 | status | 无 | Status | 读当前服务及最近一轮，不启用对话、不发问、不触发绑定检查 |
| 打开开关 | enable | 无 | Status | disabled 时进入 checking。已开启时仅返回当前状态，重复调用不会换码或恢复 error |
| 网页绑定后重新检查、故障恢复 | restart | 无 | Status | 仅开启时可用。会中断当前轮、清除旧设备码并重建对话，通常先返回 checking |
| 未命中口令的语音自动提交，或手动发送 | submit | turn_id、text | Turn | 新轮只允许 ready 或 standby。收到 thinking 表示受理，完成情况要继续查 |
| 查指定轮次 | turn | turn_id | Turn | 按 ID 查询历史或当前轮，关闭开关后仍可查缓存 |
| 打断 | cancel | 当前活动的 turn_id | Status | 仅 thinking 或 speaking 可打断。原轮转 cancelled，功能仍开启，服务重新检查 |
| 关闭开关 | disable | 无 | Status | 任何阶段可关，停止生成和播放、清除设备码，返回 disabled。重复关闭安全 |

除表中字段外不要扩展 `params`。`op`、`text` 和 `turn_id` 均为字符串。`restart` 只重新检查小智绑定和会话，不调用原初始化、机器人重启或运动接口。`cancel` 针对一轮，`disable` 关闭整台机器人的小智功能。

### 2.3 两种 ID 与去重

| 字段 | 谁生成 | 规则 |
| --- | --- | --- |
| id | 原 RPC 客户端 | 每次请求新分配，在同一连接中与其他功能共享编号。非负整数或字符串。JS 建议使用安全整数或字符串，保留类型匹配响应 |
| params.turn_id | App 仅在选中聊天并准备提交时生成 | 标识一轮对话，1–64 个 ASCII 字母、数字、下划线或连字符。推荐 UUID 或 32 位随机十六进制串。查轮、打断和核对未知结果时沿用原值 |

同一设备一次只处理一轮。相同 turn_id 配相同的去首尾空白后的文本，返回该轮缓存，不重复播报。配不同文本会报 TURN_CONFLICT。内存中缓存最近 32 轮，包含失败与取消记录。关闭开关不会立即删除轮次，对话服务重启或缓存淘汰后不保证去重。**同一句话由用户再次主动发送时，生成新 turn_id。**

### 2.4 文本校验和轮次 ID 示例

`text` 必须为字符串。去掉首尾空白后，长度为 **1–1024 个 UTF-8 字节**。内部允许换行 LF 和制表符，其余控制字符禁止。可先把 CRLF 转成 LF。用 JSON 库编码换行和引号，不手拼 JSON。中文“鸭”占 3 字节，341 个“鸭”占 1023 字节，342 个占 1026 字节。不要按 UTF-16 字符数计数。

```js
function chatText(value) {
  if (typeof value !== 'string') throw new Error('请输入文字')
  const text = value.replace(/\r\n?/g, '\n').trim()
  const size = new TextEncoder().encode(text).length
  if (size < 1 || size > 1024 ||
      /[\u0000-\u0008\u000b-\u001f\u007f-\u009f\ud800-\udfff]/u.test(text)) {
    throw new Error('需要 1–1024 个 UTF-8 字节的有效文字')
  }
  return text
}

function newTurnId() {
  const bytes = crypto.getRandomValues(new Uint8Array(16))
  return Array.from(bytes, b => b.toString(16).padStart(2, '0')).join('')
}
```

**已知联调限制**　1024 字节是接口校验上限。实机短句“一加一等于几？”收到正确回答，较长的完整提问曾在受理后收到 TEXT_UNSUPPORTED。现有样本无法确定固定字数阈值。不要承诺所有合规长度都能成功，不要自动截断、拆成多句或静默重试。展示失败原因，保留用户输入供修改。

## 3. 从首次绑定到收到回答

**先按请求的 op 选返回类型。** submit 和 turn 直接返回 Turn，没有 `result.turn` 这一层。其他五个操作返回 Status。两种对象都有 state，含义不同，建议在客户端使用两个枚举和两组数据类。

### 3.1 Status 服务快照

| 字段 | 类型 | 读取规则 |
| --- | --- | --- |
| enabled | boolean | 决定开关是否勾选。等待绑定或 error 时仍可为 true。不能用它直接决定发送按钮 |
| state | string | 决定页面可用操作。状态表见下 |
| activation_code | string 或 null | 只在 needs_binding 显示。六位数字字符串，必须保留前导零。其他状态立即隐藏 |
| error | string 或 null | 服务级失败原因。区别于 JSON-RPC 顶层 error 对象 |
| turn | Turn 或 null | 最近一轮，可能属于此前会话，包括已完成、取消和失败。它不会随 disable 或 restart 自动归零 |

| Status.state | 页面提示及处理 | 允许发新问题 | 推荐下次查询 |
| --- | --- | --- | --- |
| disabled | 开关关闭，隐藏码和输入，可手动开启 | 否 | 停止，等待用户动作或重连 |
| checking | 正在检查设备，可关闭 | 否 | 500 ms |
| needs_binding | 显示设备码、网页指引、已绑定重新检查按钮 | 否 | 5 s |
| connecting | 正在连接，可关闭 | 否 | 500 ms |
| ready | 可以对话，允许编辑与发送 | 是 | 5 s |
| standby | 待机，发送后自动恢复，无需 restart | 是 | 5 s |
| thinking | 显示正在思考，可打断或关闭 | 否 | 500 ms |
| speaking | 展示累计字幕，可打断或关闭 | 否 | 500 ms |
| error | 展示原因和重新连接按钮，可关闭 | 否 | 停止，等用户处理 |

表中的周期是客户端建议。**当前接口没有独立推送事件。** 发起操作后先渲染响应，再按状态查询。没有新数据时不要创建重复气泡。未知状态禁止新提交，保留刷新入口并兼容未来新增字段。

### 3.2 Turn 单轮快照

| 字段 | 类型 | 读取规则 |
| --- | --- | --- |
| turn_id | string | 更新对应气泡。用户原文不回传，App 自己保留当前轮用户消息 |
| state | string | thinking 等待，speaking 播报中，completed 正常结束，cancelled 已打断，failed 失败。后三种为终态 |
| reply_text | string | 当前累计字幕，初始可为空。替换原内容，禁止逐次拼接。允许出现部分字幕后失败 |
| truncated | boolean | 字幕超 4096 UTF-8 字节时只保留合法前缀。可提示“字幕已截断”，不表示停止播放 |
| emotion | string 或 null | 可选情绪，最长 32 个字符。未知值按默认表情显示，不依赖固定枚举 |
| failure | string 或 null | 轮次失败原因。优先用于该轮错误提示 |

轮询可能跳过 thinking 或 speaking，直接收到 completed。completed 表示设备报告该轮音频处理已结束，不保证物理扬声器实际可听。判断能否接收新消息始终看最新 Status.state。若服务已 ready 而上一轮 failed，历史气泡保留失败标记，新问题仍可发。

### 3.3 开启、首次绑定和重新检查

以下每个 `jsonl` 代码块中，第一行是 App 发的请求，第二行是机器人回的示例。**只发送第一行**。使用自己的请求 ID 和轮次 ID。

1. control 就绪后执行 status。已开启且可以对话时直接显示输入框。disabled 时等待用户打开开关，发送 enable。

```jsonl
{"jsonrpc":"2.0","id":202,"method":"voice.chat","params":{"op":"enable"}}
{"jsonrpc":"2.0","id":202,"result":{"enabled":true,"state":"checking","activation_code":null,"error":null,"turn":null}}
```

2. 轮询 status。如果设备已经绑定，通常会进入 connecting 和 ready。**只有**收到 needs_binding 且码符合六位数字格式时才显示绑定卡片。示例码不可用于真实绑定。

```jsonl
{"jsonrpc":"2.0","id":203,"method":"voice.chat","params":{"op":"status"}}
{"jsonrpc":"2.0","id":203,"result":{"enabled":true,"state":"needs_binding","activation_code":"001234","error":null,"turn":null}}
```

3. 页面提示“请打开小智控制台，选择智能体，添加设备并输入上面的六位设备码”。提供 [打开小智控制台](https://xiaozhi.me/) 和「已绑定，重新检查」按钮。登录和输入设备码由用户在网页完成，App 不收集账号密码，不把码再作为参数提交。
4. 跳转浏览器后隐藏设备码、暂停轮询。返回前台先查 status。用户完成绑定后点击「重新检查」，只发一次 restart。**轮询 status 本身不能完成绑定复查。** 不调用系统重启接口。

```jsonl
{"jsonrpc":"2.0","id":204,"method":"voice.chat","params":{"op":"restart"}}
{"jsonrpc":"2.0","id":204,"result":{"enabled":true,"state":"checking","activation_code":null,"error":null,"turn":null}}
```

5. 立即移除旧码，等新状态。若仍为 needs_binding，仅显示此次的码。若状态为 ready，则恢复发送。码的本地显示上限为 300 秒，实际有效期可能更短。没有剩余秒数字段，不能从 App 打开页面的时间推断精确倒计时。CODE_EXPIRED 时隐藏码，允许重新检查。

不要用手机的“首次运行”标记判断小智是否已绑定。换手机不等于换设备，曾绑定的设备也可能被用户解绑。网络错误不代表未绑定。

已绑定设备可以跳过绑定页。用户完成绑定后，`restart` 返回 `checking` 也只代表重新检查已开始。继续查 `status`，直到可发送或明确报错。

```jsonl
{"jsonrpc":"2.0","id":205,"method":"voice.chat","params":{"op":"status"}}
{"jsonrpc":"2.0","id":205,"result":{"enabled":true,"state":"ready","activation_code":null,"error":null,"turn":null}}
```

### 3.4 提交、更新字幕和查询指定轮

发送前保存草稿和 turn_id。这里用 chat-001 作为一个演示 ID。

```jsonl
{"jsonrpc":"2.0","id":208,"method":"voice.chat","params":{"op":"submit","turn_id":"chat-001","text":"一加一等于几？"}}
{"jsonrpc":"2.0","id":208,"result":{"turn_id":"chat-001","state":"thinking","reply_text":"","truncated":false,"emotion":null,"failure":null}}
```

收到受理结果后，用户气泡可以从“发送中”变成“已提交”。回复气泡显示“正在思考”。随后服务可能返回以下状态。

```jsonl
{"jsonrpc":"2.0","id":209,"method":"voice.chat","params":{"op":"status"}}
{"jsonrpc":"2.0","id":209,"result":{"enabled":true,"state":"speaking","activation_code":null,"error":null,"turn":{"turn_id":"chat-001","state":"speaking","reply_text":"一加一","truncated":false,"emotion":"happy","failure":null}}}
```

如果要确认指定轮次的最终结果，传相同 turn_id 调 turn。返回的字幕已经包含先前的“一加一”。

```jsonl
{"jsonrpc":"2.0","id":210,"method":"voice.chat","params":{"op":"turn","turn_id":"chat-001"}}
{"jsonrpc":"2.0","id":210,"result":{"turn_id":"chat-001","state":"completed","reply_text":"一加一等于二。","truncated":false,"emotion":"happy","failure":null}}
```

最后再读 status 确认整机可发送。若最新服务快照的 turn_id 不等于正在追踪的 ID，再单独查 turn，不把别人的消息覆盖成本机用户的回答。

### 3.5 打断当前轮与关闭整个功能

假设 chat-002 是用户当前看到的活动轮。cancel 返回 **Status**，其中上一轮已取消，服务可能正处于 checking。此时等待服务恢复。

```jsonl
{"jsonrpc":"2.0","id":214,"method":"voice.chat","params":{"op":"cancel","turn_id":"chat-002"}}
{"jsonrpc":"2.0","id":214,"result":{"enabled":true,"state":"checking","activation_code":null,"error":null,"turn":{"turn_id":"chat-002","state":"cancelled","reply_text":"","truncated":false,"emotion":null,"failure":null}}}
```

关闭时可以在任意阶段直接 disable，不必先调用 cancel。该操作对整台设备生效，不会解绑。关闭后的 turn 可能仍有值。

```jsonl
{"jsonrpc":"2.0","id":217,"method":"voice.chat","params":{"op":"disable"}}
{"jsonrpc":"2.0","id":217,"result":{"enabled":false,"state":"disabled","activation_code":null,"error":null,"turn":{"turn_id":"chat-002","state":"cancelled","reply_text":"","truncated":false,"emotion":null,"failure":null}}}
```

### 3.6 轮询与按钮联动

| App 事件 | 处理顺序 |
| --- | --- |
| 控制通道打开、回到前台或切回设备 | 先禁用旧状态的发送按钮，立即查一次 `status`，不自动开关或重启 |
| 收到 `submit` 的 Turn | 用 `turn_id` 关联消息。新轮受理后锁住重复发送，允许打断。按活动状态间隔查 `status`，不要等上一轮空闲计时器 |
| 收到 `status` 的 Status | 同步开关、绑定卡和可用按钮。用 `turn.turn_id` 更新对应回复，有终态仍要看服务状态决定能否再发 |
| 追踪的 ID 与 `Status.turn` 不同，或提交结果不确定 | 额外调用一次 `turn` 查询指定 ID。正常情况下不用同时循环查 `status` 和 `turn` |
| 点击打断、关闭、重新检查 | 使上一次状态查询失效。只发相应操作，使用其 Status 重新安排轮询 |
| 进入后台、切换账号或机器人、断开连接 | 取消手机录音、停计时器、隐藏设备码，废弃旧连接的迟到结果。不自动发送 `disable` |

每次查询完成后再启动下一次计时，控制页和功能页共享一个轮询器。用连接代次和请求序号忽略过期回包。已确认可发时，语音最终结果不应因为 `status` 正在查询而丢失。可使该只读查询失效，再提交。已有小智写请求时禁止再提交新问题，原动作控制仍可独立工作。

## 4. 失败处理、重连与多端操作

### 4.1 先区分三种结果

**明确被拒绝。** 下例的顶层 `error` 表明机器人正忙。保留草稿，刷新状态，不为本次新提交创建等待字幕的气泡。

```jsonl
{"jsonrpc":"2.0","id":225,"method":"voice.chat","params":{"op":"submit","turn_id":"c","text":"你好"}}
{"jsonrpc":"2.0","id":225,"error":{"code":1,"message":"BUSY"}}
```

**受理后失败。** 下例的 `status` 查询成功，但上一轮失败。查看 `result.error` 和 `result.turn.failure`。若通过 `turn` 查询，直接读 `result.failure`。把失败定位到对应的用户消息。

```jsonl
{"jsonrpc":"2.0","id":219,"method":"voice.chat","params":{"op":"status"}}
{"jsonrpc":"2.0","id":219,"result":{"enabled":true,"state":"error","activation_code":null,"error":"TEXT_UNSUPPORTED","turn":{"turn_id":"chat-003","state":"failed","reply_text":"","truncated":false,"emotion":null,"failure":"TEXT_UNSUPPORTED"}}}
```

**请求发出后没有收到确认。** 可能已受理。先标记“结果待确认”，用原 `turn_id` 核实。禁止把本地超时解释为未执行，禁止自动换 ID 重发。

### 4.2 断线与轮次恢复

1. 采用“上一次响应完成后再计时”的轮询。每个设备只保留一个有效状态轮询，操作前暂停轮询，操作后重新查询。忽略旧计时器和过期连接回包，不让慢响应把新状态回滚。
2. 单次 RPC 超时可沿用 4500 ms。整轮回答可能持续数十秒。不要用 4.5 秒作为对话超时。服务端单轮处理有约 90 秒超时，重连会增加等待，客户端以返回的终态为准。
3. 发出 submit 后超时或断线时先标记“结果待确认”。重连同一机器人后先 status，再用原 ID 查 turn。若已受理则恢复原气泡。查不到时告知“无法确认上一条是否播放”，由用户决定是否重新发送。禁止自动生成新 ID 补发。
4. 已明确获得 BUSY、INVALID_TEXT_OR_ID 等拒绝时，保留草稿。不要为其他设备的活动轮显示本机的打断按钮。多个客户端共享开关，关闭前应让用户明白会停止机器人当前对话。
5. App 退后台和断开连接不自动结束板端播报。取消手机听写，只保留用户可控的本地草稿。换机器人时重置页面，绝不将旧草稿、绑定码或回复带到新设备。
6. 参考客户端在关闭状态不持续轮询，其他终端开启后可通过手动刷新或重新入前台同步。用户需要主动打开开关时才发 enable。不要每隔几秒调用 enable 或 restart。

一台机器人只有一个当前对话。`Status.turn` 是整机最近一轮，可能来自另一台手机。建议在本机维护“机器人标识 → 本机提交的 turn_id → 用户原文及状态”。无法确认来源时只展示设备正在对话，不把内容归到自己的消息下。只有明确的用户操作才能打断或关闭。`restart` 同样会中断活动轮，不能在回到前台时自动发送。

明确收到参数或业务拒绝时，解除“发送中”并保留原文。若查询 `turn` 已返回 `completed`、`cancelled`、`failed`，直接展示该终态。若设备已重启、记录被淘汰而返回 `TURN_NOT_FOUND`，告知用户“无法确认上条是否已播报”，由用户决定是否重新发起一轮。

### 4.3 RPC 错误

先按 `error.code` 分类，有稳定业务字符串时再按 `error.message` 细分。旧客户端或设备可能返回描述性文本。请求解析失败时 id 可能为 null，不能把它强行匹配到最近一条动作请求。

| code | message 或场景 | 客户端处理 |
| --- | --- | --- |
| -32700 / -32600 | 无法解析 JSON、ID_REQUIRED、请求不合法 | 检查 JSON、版本和请求 id，修正序列化。不要自动补发 |
| -32601 | 方法未实现 | 对话卡片提示“当前设备暂不支持小智对话”，保留其他功能 |
| -32602 | 参数解析错误、未知字段、INVALID_PARAMS | 核对 op、大小写与必填字段。标准 status 仍报此错误时，提示版本不匹配并联系板端同事 |
| -32602 | INVALID_TEXT_OR_ID | 检查 UTF-8 字节数、控制字符和 turn_id 格式 |
| -32602 | TURN_CONFLICT | 同一 turn_id 已用于另一段文字。不要覆盖旧记录，用户确认新轮后再分配新 ID |
| -32602 | TURN_NOT_FOUND | 缓存中查不到。按第 4.2 节核对是否已受理 |
| -32602 | NOT_ACTIVE | 打断时该轮已结束或不匹配，刷新当前状态 |
| -32603 | 服务不可用或转发失败 | 暂停自动重试，提供“刷新状态”，保持原控制连接 |
| 1 | DISABLED | 开关关闭，提示用户先开启。关闭时 restart 也会触发 |
| 1 | NEEDS_BINDING | 查 status 并显示绑定页 |
| 1 | NOT_READY / BUSY | 前者等待就绪，后者已有对话进行中。刷新状态，避免重复提交 |
| 1 或 -32603 | WORKER_DOWN | 暂停发送。查询状态，提示用户重新连接小智 |
| 无 code | 本地方法白名单拒绝、通道未建立、断开、超时 | 检查本地白名单、连接和请求是否已发出。没有确认时不要自动重播 |

### 4.4 服务和单轮错误

服务错误读 `Status.error`，单轮失败读 `Turn.failure`。服务处于 error 时保留关闭按钮，展示“重新连接小智”。用户点击后发 restart。若已 disabled，则用 enable。

| 原因 | 建议给用户的提示和动作 |
| --- | --- |
| CODE_EXPIRED | “设备码已过期，请重新获取。”清空旧码 |
| OTA_UNAVAILABLE、OTA_HTTP、OTA_INVALID | “暂时无法检查设备绑定，请检查机器人网络后重试。”不能假设未绑定 |
| WS_AUTH | “设备认证失败，请联系设备支持人员。”不要要求用户输入对话密钥 |
| WS_CONFIG、WS_UNAVAILABLE、HELLO_TIMEOUT、BAD_HELLO | “暂时无法连接小智。”提供重试入口 |
| TEXT_UNSUPPORTED | “小智暂不支持这条文字。重新连接后，可以试试较短的问法。”保留原文 |
| CLOUD_REJECTED | “小智未接受本次请求。”不要错误提示为已经完成 |
| DISCONNECTED、WRONG_SESSION、BAD_EVENT、TURN_TIMEOUT | “本次对话中断或超时。”标记失败，允许用户主动重新连接 |
| NO_AUDIO、BAD_AUDIO_FORMAT、BAD_OPUS、OPUS_MISSING、OPUS_INIT、PLAYBACK_FAILED | “这次没有正常播报。”保留已有字幕，提示稍后再试 |
| 未识别的错误 | 记录非敏感错误码、版本、状态和操作顺序，显示通用重试提示。不要上传明文对话、身份、设备码或整个回包 |

## 5. 在原控制连接上联调

### 5.1 先用模拟结果验证分流，无需机器人

在 App 最终识别结果回调处注入第 1.2 节的样例。把原口令执行函数和对话提交函数替换为只记录参数的测试函数。首先模拟 `ready`，再模拟 `disabled`、`needs_binding`、`speaking`。每条输入分别统计“原处理函数调用次数”和“新 `submit` 次数”，不要把后台 `status` 算作提问。

参考 Android 项目还可以在 WebView 调试控制台单独验证匹配器。下面只返回分类，不调用动作或对话接口。其他语言用相同的输入与预期写单元测试。

```js
const routeCases = [
  ['小鸭，请坐下！', 'command'],
  ['前进两步', 'command'],
  ['前进101步', 'reject'],
  ['你会坐下吗？', 'chat'],
  ['不要坐下', 'chat'],
  ['讲个笑话', 'chat'],
  ['   ', 'reject']
]
for (const [text, expected] of routeCases) {
  const actual = window.DuckPhoneVoice.routeSpeech(text, {}).kind
  console.assert(actual === expected, text, expected, actual)
}
```

再用第 3、4 节中每组 JSONL 的第二行模拟服务响应。按实际请求替换 `id` 和对应的 `turn_id`。重点验证前导零、字幕覆盖、同一轮从进行中变为失败，以及旧设备的迟到响应被丢弃。

### 5.2 在 App 或原控制页面上测试七个操作

**只选一个调试入口。** 两种方式共用后面的测试指令。直接发送 `voice.chat` 会跳过 App 语音分流，不能用 `submit` 发送“坐下”来验证动作。

- 在 App 已有 `rtc` 对象可用的调试作用域，执行第 2.1 节的 `chat` 定义。如果 `rtc` 只存在于模块内部，在该作用域打断点或用下方控制页。
- 用同一可信网络的浏览器打开原控制页，例如 `http://192.168.1.50:8080/`，将示例地址换成机器人的实际地址。连接并等待 control 就绪，打开开发者工具控制台，执行下面两行。`call` 由控制页提供，第三个参数关闭正常请求日志。

```js
const chat = (op, fields = {}) => call('voice.chat', {op, ...fields}, true)
await chat('status')
```

**逐步操作，先读结果再执行下一步。** `submit` 会向真实对话服务提问，可能立即从机器人扬声器出声。请使用获准的测试设备，先检查音量，确认没有其他用户正在对话。以下示例假定测试前开关关闭。若原本已开启，跳过开启步骤，并在测试后恢复原状态。

**步骤一　检查开关和绑定。** 已是 `ready` 或 `standby` 直接到步骤二。仅 `disabled` 时调用 `enable`。检查中重复查询 `status`，不用重复开启。

```js
await chat('enable')
await chat('status')
```

如果是 `needs_binding`，按第 3.3 节到网页完成绑定后再执行下面两行。已绑定设备可跳过。若要在已绑定设备单独验证 `restart`，只在没有活动轮且功能已开启时执行。

```js
await chat('restart')
await chat('status')
```

**步骤二　提交短句，检查字幕和终态。** 等到可发后执行。`firstId` 只生成一次。实际 App 用第 2.4 节的随机 ID。这里用时间戳便于手动核对，同一设备不能复用旧测试 ID。

```js
const firstId = 'test-a-' + Date.now()
await chat('submit', {turn_id:firstId, text:'一加一等于几？'})
await chat('status')
await chat('turn', {turn_id:firstId})
```

重复最后两行直到这一轮 `completed`、`cancelled` 或 `failed`。不能循环执行 `submit`。确认同一聊天气泡采用最新字幕，若有声音则由机器人播放。下一轮前再查服务状态。若失败，按第 4 节处理。

**步骤三　验证打断。** 等 `ready` 或 `standby` 后再发一条。在 `thinking` 或 `speaking` 期间立即执行 `cancel`。若收到 `NOT_ACTIVE`，先查 `turn` 核对是否已结束。

```js
const nextId = 'test-b-' + Date.now()
await chat('submit', {turn_id:nextId, text:'讲个故事'})
await chat('cancel', {turn_id:nextId})
await chat('turn', {turn_id:nextId})
await chat('status')
```

预期打断成功后旧轮为 `cancelled`，开关仍为 `true`，随后重新就绪。不得把 `cancel` 用作停止运动的命令。

**步骤四　验证复用同一连接。** 在控制页执行下列命令。在 App 调试作用域将第二项改为 `rtc.rpc('robot.health', {})`。检查两条请求共用同一 control 且按各自 ID 返回。全程无需下发真实动作。

```js
await Promise.allSettled([chat('status'), call('robot.health', {}, true)])
```

**步骤五　关闭并确认。** 测试开始前若已开启，请与设备使用者协调关闭测试，最后恢复原开关。

```js
await chat('disable')
await chat('status')
```

期望 `enabled=false`、`state="disabled"`、`activation_code=null`。保留最近一轮属正常现象。关闭后不再自动轮询，不影响原控制连接。

### 5.3 客户端验收清单

以下为验收要求。设备码过期、双端竞争、超时和参数边界建议先用模拟数据验证。无需为测试主动解绑已有设备。

| 编号 | 操作或前提 | 通过标准 |
| --- | --- | --- |
| A01 | 原控制连接建立且服务关闭 | 自动一次 status，显示已关闭。无额外 WebSocket、密钥弹窗或自动 enable |
| A02 | 已绑定设备开启，检查中重复点开关 | 防双击，checking → connecting → ready，允许跳过短暂状态。无多余绑定页 |
| A03 | 未绑定设备，模拟 001234，切到网页再返回 | 前导零保留。后台隐藏码并停轮询。点重新检查才发一次 restart，新码替换旧码 |
| A04 | 模拟 CODE_EXPIRED 和网络检查失败 | 前者清码，后者显示网络异常，两者都没有假设备码 |
| A05 | 发送短句，轮询不同阶段 | submit 立即返回 Turn。只显示一个气泡，字幕覆盖，终态后按服务状态恢复发送 |
| A06 | 小智 ready，按住说“坐下”，再说“讲个笑话” | 第一次只进入原姿态流程，submit 为 0。第二次自动 submit 一次，无动作、无音频上传、无需再点发送 |
| A07 | 输入空白、含 NUL、341 和 342 个“鸭” | 空白、非法控制字符、超长均本地拒绝。341 个通过本地长度校验，字节边界用模拟数据验证 |
| A08 | 双击发送、同 ID 同文、同 ID 改文 | 不重复播报，改文得到 TURN_CONFLICT |
| A09 | 活动轮中用另一 ID 提交、打断错误 ID | 分别收到 BUSY 和 NOT_ACTIVE，原活动轮保持 |
| A10 | 正在生成或播放时取消，随后再查询 | 原轮 cancelled。服务仍开启，等待 ready。过早结束时允许 NOT_ACTIVE 后刷新 |
| A11 | 绑定期间或播放中关闭，再次关闭 | enabled=false、disabled、隐藏码、停止轮询。进行中的轮次可查 cancelled |
| A12 | submit 已送达但响应丢失，恢复同一设备连接 | 先查 status 与原 turn_id，不自动重发。切换到另一台时旧回包不会污染新视图 |
| A13 | 模拟受理后 TEXT_UNSUPPORTED | 提示失败，保留问题。用户重连后 ready，旧轮失败不锁死新输入 |
| A14 | standby 下发新轮，回复为空或字幕截断 | 不自动 restart，无字幕仍可完成，truncated 时显示提示且不重复朗读 |
| A15 | 模拟旧设备、不可用、与 robot.health 交错响应 | 仅对话入口提示兼容问题。原功能正常，按 id 正确匹配，失败不会新建连接 |
| A16 | 模拟两台手机，另一台开启 / 关闭或提交 | 手动刷新或回前台后同步全机状态。不同轮次不串气泡，不自动取消他人轮次 |
| A17 | 小智关闭、待绑定、异常、正在回答时分别说“坐下” | 原指令照常判断，不等待小智，不调用 enable、cancel 或 submit |
| A18 | 上述不可发状态说“讲个笑话”，随后恢复 ready | 提示原因，不提交、不排队、不补发 |
| A19 | 语音“不要坐下”“你会坐下吗？”“前进然后停止” | 均不执行动作。ready 下每句只发一次，保留整句 |
| A20 | 模拟已坐下、姿态被拒、动作超时、关机取消确认 | 不改发对话，不重复动作，不跳过原确认流程 |
| A21 | 默认上限下说“前进101步”或“左移两步” | 提示参数无效，两路都不执行 |
| A22 | 取消录音、未松手、临时字幕、重复最终回调、切设备后迟到 | 前三项和过期结果均丢弃，同一合法最终结果只处理一次 |
| A23 | 聊天框手打“坐下”，小智回复也含“坐下” | 手动点击发送才产生一次 submit。输入和回复均不触发动作 |
| A24 | 手动草稿未发，语音提问和 status 查询重叠 | 语音只提交一次，草稿保留。迟到的状态不会回滚新轮，控制页可查看状态并打断 |

**验收边界**　短句已通过原控制通道和真实服务的无声验证。长句曾失败，必须实现上述失败路径。另行记录手机实测、真实出声及长文本服务能力，不要用 Mock 通过代替这三项。提交问题时请附 App 版本、设备软件版本、操作顺序、请求 id、脱敏轮次标识、耗时、状态和错误码。
