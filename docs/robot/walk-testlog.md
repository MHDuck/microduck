# MicroDuck master 起身、Walk、轮滑和前翻滚诊断

## 在个人鸭上开关自动采集

先停止动作、托稳鸭子并退出旧的键盘控制进程。在 WSL 仓库目录执行 `sh xh_push.sh --build --testlog`。这会离线构建四个服务，上传当前程序、`policies/*.onnx`、`deploy/robotd.toml` 和控制脚本，并重启 robotd。指定其他主板时，在命令末尾加 `用户名@主板IP`。

脚本会核对新日志的 robotd 进程号和策略维度。看到 `verified automatic testlog` 后，直接用 APP 控制即可。键盘控制也按平常方式启动。

```bash
sudo python3 /opt/robot/daemon/current/scripts/keyboard-control.py
```

测试结束后执行 `sh xh_push.sh --build`，完整部署普通版并停止自动采集。已保存的文件保留，系统服务的常规日志照常运行。诊断版和普通版分别构建到 `target/native-testlog/` 和 `target/native/`。不带构建参数的 `sh xh_push.sh` 只上传已有产物。

单独使用 `sh xh_push.sh --testlog` 会备份并替换 robotd 和键盘脚本，保留板上的配置和模型，服务状态不变。自动采集在下次 robotd 启动后生效。只编译诊断程序可用 `bash build.sh --offline --testlog -p robotd`。

## 复现与记录

robotd 每次启动在登录用户的 `~/log/` 创建 `walk-testlog-YYYYMMDD-HHMMSS-ffffff.jsonl`，默认账户为 `radxa`。首行含 `"recorder":"robotd"`，第二行记录进程号、版本、关节顺序和维度。每个文件约 64 MiB 后分段，各段可单独分析。只有实际执行对应模型时才有推理帧，空闲时可能只有文件头和硬件诊断。关闭 APP 不会关闭采集，重启 robotd 会自动另开文件。

键盘按 Enter 重启 robotd 并起身。起身失败时可直接按 Esc 或 Ctrl+C 退出。对比前翻滚时，站稳后短按一次 X，等翻滚结束再退出。排查步态时，保留几秒固定速度的直行，用空格停住，再退出。

### 换轮滑硬件时先选模式

1. 托稳并卸力后更换硬件。**在起身之前**，用 APP 选择轮滑，或在键盘控制中长按 M 约 3 秒切换，等模式确认。卸力时切换不会给身体上电。改回鞋子时同样先卸力、换鞋、选择步行。
2. 托住机身，让轮子和腿部有活动空间，摇杆回中。点 APP 起身或按 Enter。轮滑模式先用 2 秒从实测位置回到 15 个固定角，再根据 IMU 判断是否放直。回位前没有直立角度要求。摆放时保持固定目标，等待期间由人支撑。过流锁定需要先排查故障。
3. 回位后扶正机身并保持稳定 0.5 秒，APP 报告完成后再试小幅前进或后退。等待摆放没有倒计时限制。确认直立后恢复正常跌倒保护。首次有效指令才开始轮滑推理，随后零速继续使用模型的滑行控制。换回鞋子后，原有起身、坐站、踢腿和其他动作恢复。

`deploy/robotd.toml` 的 `[policy].mode` 是首次启动模式。`remember_mode = true` 时，机器人将成功切换的结果保存在 `/var/lib/robot/robotd-config/drive-mode`，服务重启和更新后仍然生效。查看实际模式用 `robot.mode`。关闭记忆时按配置文件的 `mode` 启动。修改 `roller_home` 后需要更新配置并重启服务。角度为弧度，依次对应 ID 20–24、30–34、10–14，嘴部 34 不进入策略的 14 个动作。

轮滑时 `robot.subscribe` 的 `stand` 返回 `fixed_roller_home`，这是给现有 APP 识别的固定回位动作名。此时仅加载轮滑 ONNX。日志中的 `roller_home` 的 `policy` 分别为 `homing`（固定回位）、`roller_wait`（保持固定角等待放直）和 `stand`（待命）。每条含时间、15 路实测位置、目标、写入结果、电流和 IMU。该记录没有推理输入输出，重放时只选 `roller` 帧。

鞋子模式的自动采集包含 `standup_status` 和 `standup`。前者记录手动或自动起身的开始、进度、成功、超时、拒绝和中断，附带重力、角速度、直立计时、IMU 新鲜度、舵机读数和保护原因。后者记录起身模型的完整推理、下发目标和反馈。只有需要键盘端的 `standup_client`、终端报错或系统日志里的 CRC 线索时，才给 `keyboard-control.py` 单独加 `--testlog`。它会额外生成一份键盘记录，分析时避免重复统计。

`roller` 记录轮滑逐帧 ONNX 输入和输出、`drive_mode`、原始和实际采用的速度指令、关节目标和反馈，以及推理和写入错误。`model` 包含实际模型路径、SHA-256 和可用的关节 HOME 与偏移。`roller_feedback` 记录控制用 IMU、滤波前 IMU、序号、舵机反馈新鲜度及最近的电压。

`roulade` 记录前翻滚逐帧 ONNX 输入和输出、下发目标、关节位置和速度、电流、限幅及写入错误。`roll_feedback` 同时记录控制用 IMU、滤波前 IMU、序号、舵机反馈新鲜度及最近的电压。分析器可用 `--model policies/roulade_v3.22.onnx` 重放与日志哈希匹配的前翻滚模型。

后台线程负责序列化和写盘，有新记录时约每 0.5 秒同步一次。正常停止服务时会写完队列中的记录并同步，突然断电仍可能丢失末尾数据。写盘跟不上时，`dropped.count` 记录跳过的条数。可用空间低于 512 MiB 或写入失败时，自动采集停止，控制继续运行。通过 `journalctl -u robotd -n 100` 查看原因，处理后重启 robotd 恢复。历史日志不会自动删除。

master 的 `cached_battery_v` 来自 robotd 已有的舵机总线电压平滑值。master_v2 使用其配置选中的电压来源。两者都是慢速采样。

`servo_error` 记录出错操作、总线原始错误和可定位的舵机总线 ID、关节名及证据。单舵机事务、回包 ID 不匹配、无效反馈和现有逐颗只读探测都可以提供 ID。整条总线写入失败或短暂丢包且没有设备证据时，报告显示「舵机 ID 待定位」。采集从启动开始，舵机报错发生时可以还没有运动帧。

`imu_diagnostic` 区分初始化、读错、重复样本、因舵机读错跳过 IMU 读取、无效数据和疑似突变。master 的 BNO085 记录本拍实际使用的机身角速度、主机解算的重力和四元数，以及读数序号。它没有 BOT 的三样本中值滤波阶段，因此 `imu_before_filter` 为 `null`。V2 BOT 的该字段是中值滤波前的读数。BNO085 的序号随传感器线程发布而增加，50 Hz 控制循环可能间隔多个序号。连续复用通过 `imu_stale_run` 判断。检测比较间隔在 60 ms 内的连续有效样本。姿态或重力方向变化超过 15° 且超过按陀螺估计的转角加 8°，或陀螺变化超过 `max(3, 160 × 采样间隔秒数)` rad/s 时记为疑似突变，并保存前后样本及变化量。真实撞击或急转也可能出现突变。检测阈值只用于记录。

## 下载给 microduck_rl 分析

停止动作并卸力后，等至少 1 秒再下载。如果需要完整的结束标记，先切回普通版。按测试时间选择文件，长时间采集时带上相邻分段。提供 JSONL 原文件、对应的 ONNX、异常发生时间、速度和地面条件。日志保存在本地，需自行交给训练工程。

在 Windows 双击 `Get-Walk-TestLog.bat`，用系统 OpenSSH 从 `radxa@radxa.local` 下载到批处理旁边的 `logs` 目录。也可在 CMD 中运行 `Get-Walk-TestLog.bat radxa@主板IP`。

在 Linux 或 WSL 运行 `sh Get-Walk-TestLog.sh`，从同一地址下载到脚本旁边的 `logs/`。按 `xh_push.sh` 当前默认地址可直接运行 `sh Get-Walk-TestLog.sh radxa@192.168.2.248`。

用 Python 输出 Markdown 报告或重放模型。

```powershell
python -X utf8 scripts/analyze-walk-testlog.py 'logs/实际文件名.jsonl' > walk-report.md
# 可选。用日志内 SHA-256 匹配的 ONNX 离线重放，环境需已有 numpy 和 onnxruntime。
python -X utf8 scripts/analyze-walk-testlog.py 'logs/实际文件名.jsonl' --model 'policies/日志中记录的模型.onnx'
```

每条 Walk 记录有 Unix 微秒时间戳、单调时间、帧号、模型路径及 SHA-256。每段连接开头记录 robotd 版本、编译身份和舵机顺序。`observation` 是送入模型的 61 个原始 `f32`，`action` 是返回的 14 个原始 `f32`。位置、速度、上一拍动作和指令分别在观测索引 `6..20`、`20..34`、`34..48`、`48..61`，区间右端不含。JSON 把非有限浮点值表示为 `null`，推理出错时记录错误。

分析先比较左腿 ID 20–24 与右腿 ID 10–14 在相同速度指令下的相邻拍变化，再沿原始动作、缩放目标、滤后目标、安全层写入、HD1910 编码器目标和实测反馈追踪异常。反馈在当前拍写入之前读到，跟踪误差使用上一拍目标和当前拍反馈。同步写入成功代表总线驱动返回成功，实际舵机响应由位置和电流反馈判断。掉帧事件、传感器复用、推理错误和写入错误单独标出。

个人调试可用 `xh_push.sh --testlog` 启用采集。工厂入口 `xh_push_factory.sh` 编译时固定关闭 `testlog`，即使当前终端设置了 `DUCK_BUILD_TESTLOG=1` 也会关闭。使用 `--artifact` 时直接复用指定包，保留它原有的编译特性。Gitee 构建默认关闭采集，仅在明确需要诊断版且获准重新构建时才设置 `DUCK_BUILD_TESTLOG=1`。
