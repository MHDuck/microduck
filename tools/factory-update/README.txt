MicroDuck 工厂全量 Direct Update（版本见 version.toml）

1. 解压整个 ZIP。包内 bin、servo-web、语音、视觉、模型、配置及系统服务均来自本次完整发行包。
2. 按生产需要直接修改 deploy/robotd.toml，替换或新增 policies、models、speech/models 内的 ONNX。
   不需要重新计算或更新校验码、签名或清单。语音模型还需与 catalog.json 的文件名/结构一致。
3. 让 Windows 与主板接入同一网络。按需修改 Update-MicroDuck.ps1 开头的 $Board。
4. 放稳机器鸭，停止遥控及语音，双击 Update-MicroDuck.cmd，输入 SSH/sudo 共用密码。
   首次连接核对 SSH 指纹。等待明确显示“全量替换完成”，保留窗口里的板端备份路径。
5. APK 文件夹中的 APK 需在安卓手机单独安装，主板安装脚本不会安装手机应用。

适用已按标准路径安装的 MicroDuck 0.10.x 主板，已有 ONNX Runtime、GStreamer、语音/视觉
Python 环境及 servo-web 依赖。新主板先完成基础部署；本包不自动联网安装系统依赖。
Windows 需要 PowerShell 5.1 与 OpenSSH 客户端。MicroDuck.SshSession.exe 沿用原工厂包的
辅助程序，密码只用于当前 SSH 会话，不写入包内或日志。

本安装器沿用原工厂 Direct Update 的就地覆盖方式；不更改 current 链接和 OTA 的 version.toml。
新包的 version.toml 用于标明打包来源。主板 OTA 版本切换仍通过正式 Gitee 更新器完成。
所有守护程序、系统服务、网页和资源会更新；已有服务保持原启停状态，不启用原本停止的服务。
servo-web 原部署的校准、姿态、日志、照片、录音和虚拟环境保留，入口跟随发行目录的最新代码。
未安装 servo-web 的主板仍需先通过开发仓库 scripts/web.sh --install 安装依赖和服务。
保留 /var/lib/robot 下的数据、音频库、网络凭据及自定义 systemd drop-in。

遇到旧工厂包留下的 chattr +i，会在替换前临时解除。成功后 ONNX 与 robotd.toml 保持可写；
其他文件只恢复原有 +i，不添加新保护。失败会恢复已备份文件及原保护状态；服务启动失败会
明确报错并保留新文件以便诊断。备份位于 /var/backups/microduck-direct-*。
如断电或 SSH 中断，不要直接认定成功；检查服务和备份记录再重试。本包不走 OTA 签名/健康回退。

也可上传整个解压目录，在主板执行：sudo python3 -I ./Install-Board.py .
本包不附 SHA256 或签名文件，不执行更新内容的哈希验证。ZIP 自身的传输格式不限制解压后修改。
