MicroDuck 0.10.1 — ONNX HOME 与 servo-web 站姿对齐

- 以 servo-web 官方 DEFAULT_POSITION 站姿作为硬件 HOME，各 ONNX 网络从自身 default_joint_pos 元数据计算 offset。
- 下发关节目标时加 offset，关节反馈送入策略前减去 offset，保持训练坐标与实际站姿一致。
- 加载时校验 14 个策略关节的顺序和 HOME 数值，记录各模型的 HOME 与 offset，便于核对。
- 嘴巴 ID 34 不参与策略 offset，保留 61D 观测 / 14D 动作约定。

适用：已配置语音、视觉 Python 环境并信任现有开发签名公钥的 ARM64 radxa 测试主板。沿用 0.10.0 的 OTA 安装与回退流程，保留主板现有配置和用户数据；手机 APP 无需更新。

验证：HOME 双向换算单元测试、11 个现有 ONNX 模型及截图 HOME 模型副本的离线加载/推理通过。本版本待真机站姿与行走验证；仓库原有 5 个控制循环单元测试失败和全仓格式差异仍存在。
