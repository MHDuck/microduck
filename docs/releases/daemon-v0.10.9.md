# MicroDuck 主板 0.10.9

- 主板更新包包含 `master` 的守护程序、配置、全部 ONNX 策略和 servo-web。加入 `handstand.onnx` 和 `hop_stable.onnx`，8080 控制页和 Android APP 均可触发倒立和向前跳跃。策略保持 61 维观测、14 维动作，嘴部舵机 ID 34 独立控制。
- 更新 `walk_v2.14`、`standup_v3.4` 和左踢腿策略，包含起身恢复、倾倒保护及地面拾取修复。servo-web 支持 BNO085 多面加速度计校准及实时俯仰、横滚显示。
- 随附 `MicroDuck-0.1.23.apk`。APP 支持 HD1910 舵机卸力后的一键校零、兼容板端的 ESPDL 模型导入，以及 8080 连接下的 ONNX 模型管理。

升级前请托稳鸭子，停止遥控和板载语音，关闭 servo-web，并备份自行修改的 `robotd.toml`。客户可在 APP 中安装主板签名 OTA，安装程序会更新配置并重启相关服务。若连接断开，待主板服务恢复后重新连接并查询版本。手机 APK 需要单独覆盖安装。
