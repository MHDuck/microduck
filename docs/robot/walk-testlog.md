# MicroDuck master 起身、Walk、轮滑和前翻滚诊断

在 WSL 仓库目录执行 `bash build.sh --offline --testlog -p robotd` 编译诊断版，产物位于 `target/native-testlog/aarch64-unknown-linux-gnu/release/robotd`。个人鸭使用 `sh xh_push.sh --testlog radxa@主板地址` 重新构建、备份并安装 robotd 和键盘脚本，保留板上的配置、模型和校准。下次在键盘控制中按 Enter 重启 robotd 后生效。

退出旧的键盘控制进程，用 `radxa` 登录主板后运行：

```bash
sudo python3 /opt/robot/daemon/current/scripts/keyboard-control.py --testlog
```

按 Enter 起身。起身失败时可直接按 Esc 或 Ctrl+C 退出保存。对比前翻滚时，站稳后短按一次 X，等翻滚结束再退出。排查步态时，保留几秒固定速度的直行，用空格停住，再退出。每次运行生成一份 `~/log/walk-testlog-YYYYMMDD-HHMMSS-ffffff.jsonl`，经 `sudo` 启动也写入登录用户的家目录。样本不会打印到终端。键盘按 Enter 重启 robotd 后，同一个文件追加新的进程标识。

排查轮滑时，起身后如果当前是步行，长按 M 约 3 秒，等终端显示「轮滑（rollers）」和 ONNX 路径。先留几秒零速数据，短按一次 W 复现低速直行，再按空格停止。动作一旦异常就停下，托住机器人后按 Esc 退出保存。记录所按的键及异常出现的时机。

`standup_client` 记录每次键盘尝试的服务重启、健康检查、模型、起身请求结果和终端报错。`standup_status` 记录 robotd 对手动或自动起身的开始、进度、成功、超时、拒绝和中断，附带重力、角速度、直立计时、IMU 新鲜度、舵机读数和保护原因。`standup` 记录起身模型的完整推理、下发目标和反馈。即使一次 Walk 推理都没有发生，仍可用同一份 JSONL 查看起身过程。旧日志支持继续分析原有 Walk 帧。

`roller` 记录轮滑逐帧 ONNX 输入和输出、`drive_mode`、原始和实际采用的速度指令、关节目标和反馈，以及推理和写入错误。`model` 包含实际模型路径、SHA-256 和可用的关节 HOME 与偏移。`roller_feedback` 记录控制用 IMU、滤波前 IMU、序号、舵机反馈新鲜度及最近的电压。

`roulade` 记录前翻滚逐帧 ONNX 输入和输出、下发目标、关节位置和速度、电流、限幅及写入错误。`roll_feedback` 同时记录控制用 IMU、滤波前 IMU、序号、舵机反馈新鲜度及最近的电压。分析器可用 `--model policies/roulade_v3.22.onnx` 重放与日志哈希匹配的前翻滚模型。

采集线程在出现首条轮滑或前翻滚记录时同步日志到存储，之后只要持续收到这些帧或硬件诊断事件，每隔至少 0.5 秒同步一次，以缩短突发掉电时可能丢失的尾部。推理停下后继续用 `servo_error` 和 `imu_diagnostic` 对齐故障时间。

master 的 `cached_battery_v` 来自 robotd 已有的舵机总线电压平滑值。master_v2 使用其配置选中的电压来源。两者都是慢速采样。

`servo_error` 记录出错操作、总线原始错误和可定位的舵机总线 ID、关节名及证据。单舵机事务、回包 ID 不匹配、无效反馈和现有逐颗只读探测都可以提供 ID。系统服务记录了 CRC 错误回包时，采集脚本也会保存帧头上的候选 ID，供对照接线。整条总线写入失败或短暂丢包且没有设备证据时，报告显示「舵机 ID 待定位」。采集从启动开始，舵机报错发生时可以还没有运动帧。

`imu_diagnostic` 区分初始化、读错、重复样本、因舵机读错跳过 IMU 读取、无效数据和疑似突变。master 的 BNO085 记录本拍实际使用的机身角速度、主机解算的重力和四元数，以及读数序号。它没有 BOT 的三样本中值滤波阶段，因此 `imu_before_filter` 为 `null`。V2 BOT 的该字段是中值滤波前的读数。BNO085 的序号随传感器线程发布而增加，50 Hz 控制循环可能间隔多个序号。连续复用通过 `imu_stale_run` 判断。检测比较间隔在 60 ms 内的连续有效样本。姿态或重力方向变化超过 15° 且超过按陀螺估计的转角加 8°，或陀螺变化超过 `max(3, 160 × 采样间隔秒数)` rad/s 时记为疑似突变，并保存前后样本及变化量。真实撞击或急转也可能出现突变。检测阈值只用于记录。

在 Windows 双击 `Get-Walk-TestLog.bat`，用系统 OpenSSH 从 `radxa@radxa.local` 下载到批处理旁边的 `logs` 目录。主机名无法解析时可在 CMD 中运行 `Get-Walk-TestLog.bat radxa@主板IP`。退出键盘控制、保存完成后再下载。

在 Linux 或 WSL 运行 `sh Get-Walk-TestLog.sh`，从同一地址下载到脚本旁边的 `logs/`。主机名无法解析时可运行 `sh Get-Walk-TestLog.sh radxa@主板IP`。

把复现时的 JSONL 文件交给维护者，注明出现异常的大致时间、速度和地面条件。也可以用 Python 输出一份 Markdown 报告：

```powershell
python -X utf8 scripts/analyze-walk-testlog.py 'logs/实际文件名.jsonl' > walk-report.md
# 可选。用日志内 SHA-256 匹配的 ONNX 离线重放，环境需已有 numpy 和 onnxruntime。
python -X utf8 scripts/analyze-walk-testlog.py 'logs/实际文件名.jsonl' --model policies/rollerswalk_v1.18.onnx
```

每条 Walk 记录有 Unix 微秒时间戳、单调时间、帧号、模型路径及 SHA-256。每段连接开头记录 robotd 版本、编译身份和舵机顺序。`observation` 是送入模型的 61 个原始 `f32`，`action` 是返回的 14 个原始 `f32`。位置、速度、上一拍动作和指令分别在观测索引 `6..20`、`20..34`、`34..48`、`48..61`，区间右端不含。JSON 把非有限浮点值表示为 `null`，推理出错时记录错误。

分析先比较左腿 ID 20–24 与右腿 ID 10–14 在相同速度指令下的相邻拍变化，再沿原始动作、缩放目标、滤后目标、安全层写入、HD1910 编码器目标和实测反馈追踪异常。反馈在当前拍写入之前读到，跟踪误差使用上一拍目标和当前拍反馈。同步写入成功代表总线驱动返回成功，实际舵机响应由位置和电流反馈判断。掉帧事件、传感器复用、推理错误和写入错误单独标出。

个人、工厂和客户三端使用同一份 robotd/键盘采集代码。工厂与 Gitee 的共享构建默认关闭该编译特性。后续需要交付同一诊断能力时，可在获准构建的入口前加 `DUCK_BUILD_TESTLOG=1`。已存在的包使用其原有编译特性。签名发布与工厂安装步骤沿用各入口既有流程。
