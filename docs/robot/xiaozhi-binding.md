# 小智设备首次绑定 · App 方案与已实现范围

## 用户流程

1. 用户连接这只鸭子。控制通道就绪后，App 自动读取对话状态。在「功能 → 小智对话」可以直接操作开关或使用已开启的对话。单纯查询不会向云端申请设备码。
2. 开关关闭时，用户点一次开启。App 看到 checking 后每 500 ms 查询一次。板端以持久的 device_id 和 client_id 请求小智 OTA。若已经绑定，建立 WSS 并收到合法 hello 后直接进入 ready，不显示绑定页。
3. 若 OTA 明确返回六位 `activation.code`，板端返回 `needs_binding` 和字符串 `activation_code`。App 展示前导零完整保留的设备码，以及网页操作说明。此时不接受聊天，不播放设备码。
4. 用户在浏览器打开 [小智控制台](https://xiaozhi.me/)，登录个人账号，选择或新建智能体，使用添加设备功能输入该码。App 不收集小智密码。在 Android 上切到浏览器时 App 隐藏码并暂停查询，切回时在相同连接上重新查询。
5. 用户点「已绑定，重新检查」。App 只发一次 `restart`。板端清除旧码，沿用同一身份再次请求 OTA。若仍未绑定，显示此次返回的码。若云端已认可且完成 hello，就出现对话框。新码也可通过重新检查获取。整个过程不会调用 `system.restartRobot`。
6. 点击关闭可立即退出检查、等待绑定或对话。下次开启再次核验云端状态。关闭和重启均不删除身份、不解绑云端账户。

```mermaid
sequenceDiagram
    participant A as 手机 App
    participant V as 板端 mediad 与 voiced
    participant C as 小智 OTA 与 WSS
    participant U as 用户浏览器
    Note over A,V: 所有操作复用原 control 通道，mediad 通过本机 Unix socket 转发
    A->>V: voice.chat status
    V-->>A: 当前开关与对话状态
    A->>V: voice.chat enable（用户开启时）
    V-->>A: checking
    V->>C: OTA 请求，使用本机身份
    alt 需要绑定
        C-->>V: activation.code
        A->>V: status
        V-->>A: needs_binding 和六位码
        U->>C: 个人账号添加设备
        A->>V: restart
        V->>C: 同一身份重查 OTA
    end
    C-->>V: 可用的设备配置
    V->>C: WSS hello
    C-->>V: hello 和 session_id
    A->>V: status
    V-->>A: ready
```

## 判定与异常

| 情况 | 板端和 App 的处理 |
| --- | --- |
| 首次安装、替换硬件、用户自行解绑 | 每次开启都以 OTA 为准。新安装并不必然未绑定，配置文件存在也不代表已绑定。 |
| 已有单机版使用记录 | 首装导入该板自己的 `xiaozhi_config.json`。保留原 device_id、client_id 及网络字段。禁止整批复制身份。 |
| 旧码失效、重查得到不同码 | 只展示本次码。本地显示上限 300 秒，云端可以更早失效。重新检查会先清空旧码。 |
| 断网、OTA 错误、未知挑战、认证失败 | 进入 error，显示故障，允许重新检查。不能根据超时或空响应展示“未绑定”或“已绑定”。 |
| 切换设备、连接更换 | App 清空草稿、设备码和字幕，忽略旧连接返回值，自动向当前设备查询状态。 |
| 自建服务设置 ota_url 为 null | 显式跳过官方绑定，直接连接配置的 WSS。设备授权及账户归属由自建服务管理。 |

## 出厂建议与边界

- 六位设备码只用于在小智网页绑定智能体。云端令牌和设备身份不会出现在状态响应里。设备码只在内存中保留，CLI 会在终端输出结果，避免保存日志或将码发给别人。
- 每台设备应独立生成并保存 device_id 和 client_id。量产镜像不要预置样机的 voiced.json 或 xiaozhi_config.json。升级保留本机身份，正常情况下无需再次绑定。
- 每台板当前共享一个会话。能建立原控制连接的其他客户端也可以查看待绑定的设备码和最近回答、按轮次 ID 查询历史、关闭或打断对话。不要把板端控制服务直接暴露到互联网。正式发布前需要加密和认证的配对、换绑时撤销原访问权、配额与隐私控制，以及确认官方云的商用条款和文本能力。
- 仅支持上游 Linux 客户端使用的六位码流程。其他需要设备证书、挑战响应或厂商授权的激活流程须按获授权的接口接入。没有自动代为登录、绑定或绕过配额的逻辑。

参考 [上游激活实现](https://github.com/haoyn231/xiaozhi_linux_rs/blob/57981916aafc91b66bba3fc658f7a6be0789c3b6/src/activation.rs) 和 [身份初始化](https://github.com/haoyn231/xiaozhi_linux_rs/blob/57981916aafc91b66bba3fc658f7a6be0789c3b6/src/main.rs)。
