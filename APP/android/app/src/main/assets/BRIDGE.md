# DUCK WebView bridge

本地 `index.html` 调用 `window.DuckNative.send(JSON.stringify({id,op,...}))`。
原生通过主线程 `evaluateJavascript` 返回 `window.duckNativeResult({id,result,error?})`；错误用中文字符串。
`id` 原样返回，每次调用必须完成一次。结果可以是 JSON 对象，避免二次 JSON 编码。

| op | 参数 | 结果 / 事件 |
| --- | --- | --- |
| scan | 无 | 扫描 DUCK 服务 3 秒，界面独立合并本机当前已握手的蓝牙连接；事件 `scanResult {devices:[{address,name,rssi}]}`、`scanDone {devices?,error?,cancelled?}`；也支持直接返回 `{devices}` |
| connect | address | 直接建立 BLE 连接，返回 `{host,name,serial,system,network}`；UI 自动调用无 PIN 的 login |
| disconnect | 无 | 断开 BLE 与 HTTP 登录 |
| login | host?,mode?,pin? | 默认 `mode:web` 只读8080网页，返回 `{host,mode,signallingPort,apiVersion?,network,networkGeneration,discoveryWarning?}`；显式 `service` 才调用8081 `/api/session`，token保存在原生 |
| releaseNetwork | host,generation | 仅本次匹配的LAN代际释放网络绑定和令牌，保留BLE；旧代际不能解绑新会话 |
| setIdentity | host,serial | 校验host仍为当前连接，将网页system.info序列号用于按鸭保存设置 |
| request | method,path,body?,modelLibrary?,modelPin? | 扩展服务请求使用8081与Bearer；只读诊断、网页音频库及模型库使用8080，其余网页控制使用WebRTC JSON-RPC |
| controlEnvelope | body | 校验前台并分配共享单调序号，返回 `{token,command:{...body,seq}}`，供一次 `app.control` RPC 使用 |
| bleRpc | method,params,useSaved?,useDeviceProfile? | `net.connect` 成功后返回 outcome 和最新 ssids，本机保存失败时返回 profileWarning。快捷切换带 useSaved=true 和 params.ssid，原生层查找密码。ESP32 重连带 useDeviceProfile=true，仅提交 net.scan 中标记 saved 的 SSID，复用板载凭据，不改本机历史。其他方法返回 JSON-RPC 结果对象 |
| wifiProfiles | 无 | 返回本机最近成功配网的 `{ssids:[...]}`，最近使用的排在前面，最多 5 条 |
| forgetWifiProfile | ssid | 仅删除本机对应记录，返回更新后的 `{ssids:[...]}`，不向鸭子发送指令 |
| wifiInfo | requestPermission? | 默认不弹权限，返回 `{ssid,ip4,connected,transport,reason?}`；仅用户显式请求时授权读取SSID，未知名称为空 |
| openWifiSettings | 无 | 打开 Android Wi-Fi 设置 |
| pickUpload | kind:model/audio,slot?,training?,modelPin? | 原生文件选择、音频转换、上传，成功后 UI 刷新库；取消可以返回错误 `已取消选择` |
| saveSettings | value | 手机保存动作排布对象 |
| loadSettings | 无 | 已保存的排布对象，首次返回 `{}` |
| appInfo | 无 | `{version}` / `{versionName}` |

蓝牙连接不显示PIN输入，也不向原生传pin。默认网页模式通过8080读取模型库。仅模型写操作发送 X-Duck-Pin 请求头，留空使用默认 PIN，自定义 PIN 在模型卡片填写，连接结束时清空。仅显式扩展服务模式使用默认`000000`兼容已有会话认证；自定义服务PIN在高级连接填写，空值省略，非空才校验。

原生事件入口 `window.duckNativeEvent({type,...})`：`disconnected` 表示 BLE 已断开；`pause` 表示应用切入后台，UI 立即归零；`error {message}` 用于异步错误。蓝牙断开不等同 HTTP 已断开。Wi-Fi 改动后，确认手机和鸭子处于同一网络，点击连接局域网即可。

`networkLost {reason}` 表示已选局域网路径失效，原生释放绑定，UI关闭RTC并取消控制，但保留BLE及最近读到的鸭子SSID/状态/IP和时间。普通局域网先选已有Wi-Fi，不要求Internet/Validated；默认VPN保持原路径。HTTP捕获所选Network，WebView新连接使用同一进程绑定；失败和切换按代际释放。仅typed连接拒绝/超时允许同IP的8443回退；不吞HTTP状态、无效HTML或权限错误。

BLE后优先呈现鸭子网络，手机网络独立读取。SSID不同或鸭子没有已连接网络/IP时先弹配网，不先等待HTTP失败；同名SSID仅表示名称一致。弹窗与设置页共用net.connect，失败不清掉鸭子信息，密码在发送前及关闭时清空。首页/系统板载温度统一为health.cpu_temp_c，缺失不回退舵机温度。

初始化及意外断线后，有 ESP32 蓝牙连接时，UI 通过 net.status 更新 IP，等待 DHCP 或手机同网期间每 5 秒检查一次，不消耗登录次数。其他情况沿用上次 IP/模式。首次等待 2 秒，每次失败结束后再等 2 秒，最多 10 次，后台暂停。点击连接入口、扫描或主动断开即取消，包括忽略在途旧响应。自动重连不扫描 BLE、不重发控制或重启指令；扩展服务自定义 PIN 仅在内存中复用。

UI 不持久化 PIN、Wi-Fi 密码和 HTTP token。原生层使用 Android Keystore 密钥加密保存最近 5 组 Wi-Fi 信息，已存密码不回传 WebView。默认模式读取网页给出的WS端口，等待WebRTC控制通道打开并成功读取状态后才显示已连接；网页模式通过 WebRTC 控制，并在8080管理文件。扩展服务模式才使用`app.control`和HTTP备用，二者共用令牌和仲裁器，失败不重放旧运动。

初始化按钮通过已有 WebRTC control DataChannel 发送 `system.restartRobot`、空参数 `{}`，由 mediad 转发给 configd。该请求要求前台与控制通道已连接，不依赖 IMU/robotd 健康检查。收到回复或超时后再关闭旧控制会话，不会自动重发或回退到 HTTP、`robot.init`。返回 `accepted:true` 仅表示重启请求已提交，APP随后需手动重新连接。

独立相机通道初始化仍只发`media.video`。网页登录另外只读`system.info/net.status/robot.subscribe/robot.health/mode/speech/vision`，舵机面板只读`robot.joints{op:"status"}`，音频能力查询只读`robot.audio{op:"status"}`，控制白名单仅在用户操作时使用。后台释放舵机调节会话、清除勾选并取消待发旧摇杆；网页模式归零无需等待慢查询，扩展服务模式保持原有顺序和停止锁止。

网页模式在语音开启时拒绝非零摇杆和内置声音播放。0.1.19 通过 8080 的 `GET /api/models` 检测模型管理能力，写操作使用当前连接的六位鸭子 PIN。音频、嘴部联动与视觉开关继续按板端回报启用。显式扩展服务模式沿用原有文件库和控制仲裁。

前端离线测试：`node APP/android/app/src/main/assets/tests/duck-core.test.cjs`。测试文件与此文档可在 APK assets 打包时忽略。

0.1.16 控制页新增行走/轮滑模式。默认网页连接先发送 `robot.stop {}`，再发送 `robot.setMode {mode:"roller"}` 或 `{mode:"walk"}`；扩展服务统一使用控制命令 `{kind:"mode",mode:"roller"|"walk"}`，复用 `app.control` / `POST /api/control` 的鉴权、单调序号及前台检查。板载语音关闭后才允许切换。`accepted:true` 只代表请求已提交，只有最新 `/api/status` 中 `mode.mode` 与目标一致且遥测未过期才显示完成；最多等待 20 秒，不自动重发。运动清零、取消旧手机语音，切换期间暂停摇杆；连接/生命周期变化丢弃旧结果。`mode` 为传输模式之外的运动模式，线上规范名称仍是单数 `roller`。

全部舵机面板复用 RTC 的 `robot.joints`。勾选发送 `begin` 解锁，点「应用」才发送 `set` 和选中舵机的 ID、目标弧度。板端在开机待命、主动卸力或倾倒保护暂停策略时允许接管。实测角度缺失时继续接受目标。写入和心跳携带会话 token 及递增 seq，丢失回包时在 1500 毫秒租约内按 500 毫秒间隔重试同一请求。退出、后台或断开连接会释放本次会话。「功能 → 一键校零」经姿势确认后单次调用 `robot.calibrateServos`。

`GET /api/models` 返回所选槽位的配置和板端实际加载的文件名。新文件保存在 `models/<动作槽>/<原文件名>`。控件使用文件名展示版本。上传、应用和回滚继续使用现有鉴权及 API 字段。

0.1.5 默认网页模式使用 `robot.audio` 的 `status/play/stop`，播放参数为 `tag` 和布尔值 `mouth`；旧板端缺接口时保留 `robot.sound` 纯声音播放，并禁用未支持的联动/停止。张嘴/闭嘴使用 `robot.mouth{open:1/0}`，仍显示独立遥测角度。电源经过APP确认后只发一次 `system.reboot` 或 `robot.shutdown`；扩展模式映射至鉴权的 `POST /api/system/power{action:"reboot"|"shutdown"}`。电源请求不增加任意RPC或原生shell入口，断线不自动重试。

`DuckRTC.callbacks.controlReady` 在每次真正的DataChannel打开时触发，用于HTTP仍在线但RTC曾失败的扩展服务重连后恢复只读舵机状态。独立相机客户端的默认回调为空，初始化仍只有media.video。

0.1.4 settings新增`linearSpeed`和`turnSpeed`，分别为m/s和rad/s上限，默认均0.1。使用既有按serial保存/加载的原生JSON设置，不增加桥方法。仅连接完成后可保存速度；loadSettings完成前禁用摇杆，加载和保存后归零、需要新手势。C.settings验证保存值，C.velocity将归一化摇杆输入按所选上限缩放，两种传输模式共用；不改板端限幅。

运动模式回报新增 `mode.switching`：`true` 时仍在切换，APP 忽略上次模型加载的错误且不因模式名称相同而提前确认；完成或失败后恢复 `false`。模型不可用时允许点击当前模式重新加载。扩展服务接受请求后先标记等待，下一次真实遥测替换该标记，旧的在途状态不能覆盖新请求。
