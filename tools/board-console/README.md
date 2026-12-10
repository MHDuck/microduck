# MicroDuck Master 板端调试工具

在 Windows x64 双击本目录 `dist/MicroDuck-Board-Console-Master.exe`。窗口标题显示 **MicroDuck Master**。工具适用于使用 `/dev/ttyS4` 舵机总线和 `/opt/robot/daemon/current` 安装路径的 Master 主板。单文件版内置 Python、运行依赖、键盘采集脚本和默认的 servo-web 文件。

从源码启动时，双击 [Start-Board-Console.cmd](Start-Board-Console.cmd)。首次运行需要联网。启动器会检查本机 Python，缺少兼容版本时会安装官方 Python x64，随后自动安装工具依赖。ONNX Runtime 缺少微软 VC++ 运行库时会尝试补装，Windows 可能弹出管理员授权窗口。

源码启动器的运行环境保存在 `%LOCALAPPDATA%\MicroDuckBoardConsoleMaster`。安装失败时，详细信息保存在同一目录下的 `launcher.log` 和 `pip.log`。

输入板端 IP、`radxa.local` 或 `radxa@主板IP`，点 **连接**。工具使用板端镜像的默认 SSH 和 sudo 凭据。新地址首次连接时确认 SSH 主机密钥指纹。地址和已确认的主机密钥保存在 `%LOCALAPPDATA%\MicroDuckBoardConsoleMaster`。

## 板端调试

- 连接栏的 **关机** 和 **重启板端** 在确认后执行板端电源操作，随后断开 SSH。板端重启完成后可点 **连接**。
- **启动 servo-web** 会重启板端服务。点 **打开网页** 访问服务的 8081 端口。
- **更换 robotd / mediad** 选择已有的 Linux ARM64 程序，支持单选，也可以从同一构建目录同时选中两个文件。仓库中的工具默认打开 `target/native/aarch64-unknown-linux-gnu/release/`。旧程序备份在 `/var/backups/microduck-daemons-*`。工具校验 SHA-256、恢复写保护并重启原先运行的相关服务，启动验证失败时回滚。
- **启动键盘控制** 会先停止占用舵机总线的 servo-web，再打开板端键盘脚本。就绪后会聚焦 **键盘输入** 框。在框内按 Enter 或点击 **起身（发送回车）**，等待「起身完成」。按 W/A/S/D/Q/E 即时控制速度，按空格归零，按 Esc 或 **退出键盘控制** 退出。输入框失焦时速度归零。框旁的「本机收到」显示 Windows 捕获的按键，下一行显示板端返回的速度指令。退出会卸力，操作前请托稳机器人。
  键盘字符、输入法提交和粘贴内容按 UTF-8 原样发给板端，由板端解释。Enter 和「起身」都发送回车字节。
- **循环播放测试** 最长播放 10 秒，可以随时点 **停止播放**。优先播放 `~/hello_loud.wav`，找不到时读取 servo-web 随附的示例音频。**录音 5 秒并回放** 会写入 `~/mic.wav`。
- 三个 I²C 按钮分别显示板载 IMU、BNO085 和 ToF 的检测结果。总线扫描中的 `UU` 表示地址已被内核驱动占用。

## 采集轮滑诊断日志

1. 在 WSL 仓库根目录运行 `bash build.sh --offline --testlog -p robotd`，生成 `target/native-testlog/aarch64-unknown-linux-gnu/release/robotd`。
2. 在工具中点 **安装 --testlog 诊断版**，选择上一步生成的 `robotd`。工具一并安装键盘采集脚本、校验两个文件并恢复写保护。此时运行中的服务仍使用已启动的程序。
3. 点 **启动键盘采集**，等键盘就绪后按 Enter 起身并加载新版。如果当前是步行，长按 M 切到轮滑。复现后按空格停车、按 Esc 退出。
4. 点 **保存诊断日志**。工具将板端 `~/log/` 最新一份 `walk-testlog-*.jsonl` 保存到 EXE 所在目录，窗口会显示完整路径。采集流程见 [轮滑与步态诊断](../../docs/robot/walk-testlog.md)。

## 文件与 ONNX

- 打开 **ONNX 槽位** 查看每个槽位在板端配置中的文件名和 `robotd` 当前加载的文件名。步行与轮滑分别显示。切换模式或更换文件后可以点 **刷新槽位** 查看当前状态。
- 切换 **家目录 ~** 或 **策略目录**，双击目录进入。按住 Ctrl 点选多项，或按住 Shift 选择连续多项。右键点其中一个已选项目，选择 **删除选中的项目** 并确认。删除通过 sudo 执行，选中的目录及其内容会一并删除。板端保护配置引用的策略，输出区会显示删除结果。
- 选策略槽位，再选择本机 ONNX 或选中策略目录顶层的板端 ONNX。校验通过后，工具在 `/opt/robot/daemon/current/policies/` 安装模型，并修改 `/etc/robot/robotd.toml` 的对应项。修改时会备份，并恢复已有的文件写保护。选 **重启 robotd 生效**，或在键盘控制中按 Enter 进入原来的重启和起身流程。
- **更新本机 servo-web** 默认选本仓库的 `tools/servo-web`。程序使用官方打包清单更新已安装的调试台，保留板上的标定、姿态和录音。运行中的服务会重启，已停止的服务保持停止。

## 构建 Windows EXE

开发者在 Windows x64 的 Python 虚拟环境中安装 `requirements.txt` 和 PyInstaller，然后从仓库根目录运行 `python tools/board-console/build-exe.py`。EXE 写入工具自己的 `dist/`。普通板端二进制仍在 WSL 用 `bash build.sh --offline -p robotd -p mediad` 构建，完整部署沿用个人、工厂和稳定版入口。
