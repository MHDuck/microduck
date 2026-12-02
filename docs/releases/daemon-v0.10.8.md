# MicroDuck 主板 0.10.8

- servo-web 的 BNO085 面板支持 4–6 面加速度计芯片校准和实时俯仰、横滚。校准结果存到 BNO085 的 Flash，`robotd` 使用芯片输出。升级后旧的单面缩放系数停止生效，已有安装偏移可以继续使用。启动日志新增 IMU 姿态初始化诊断。
- 更新行走模型 `walk_v2.14` 和起身模型 `standup_v3.4`，加入左踢腿 `kick_left_net`。修复倾倒保护的恢复超时和地面拾取误报。策略保持 61 维观测、14 维动作，嘴部舵机 ID 34 独立控制。
- Windows 工厂包可双击 `Update-MicroDuck.cmd` 完整更新。`Update-MicroDuck-Quick.cmd` 精简更新 `robotd`、`mediad`、`robotd.toml`、策略模型和包内的 servo-web。首次 SSH 连接会自动保存主机密钥，已记录的密钥发生变化时会中止连接。已安装的客户主板可通过 APP 获取签名 OTA。

升级前请放稳鸭子，停止遥控和语音，关闭正在运行的 servo-web，并备份自行修改过的 `robotd.toml`。主板配置随包更新，板端 IMU 校准、照片、录音和调试数据会保留。若 APP 在主板重启期间断开，请重新连接后查询版本。
