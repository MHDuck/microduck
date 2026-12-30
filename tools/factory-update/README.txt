MicroDuck 工厂全量升级与小智对话自测

本次请用 Update-MicroDuck.cmd 完整安装，包含 updaterd、robotctl 和启动配置恢复脚本。Quick 不升级 updaterd 和 voiced。
适用于已刷标准 MicroDuck 0.10.x、可 SSH 登录的鸭子。空白板需先刷系统。
板端无需另装或手动启动 xiaozhi_linux_rs。手机端使用 APK 目录内的 Android 测试包或已接入 API 25 的 App。
接口、消息示例、错误码和逐项联调见 docs/robot/app-xiaozhi-protocol.md。

一、在 Windows 上升级

1. 完整解压 ZIP。确认目标板 IP、供电和网络。让鸭子停稳并解除使能，退出遥控。如果旧版独立小智仍在运行，请先正常退出它。
2. 完整包会更新服务、随包模型和 /etc/robot/robotd.toml。更新会保留 App 已绑定且存在的自训模型，其他定制参数请事先另存。升级中控制和视频会断开。如遇意外停电，恢复供电后托稳鸭子，再用同一个完整包安装，程序会读取中断前的服务及写保护记录。
3. 双击 Update-MicroDuck.cmd，核对提示的主板地址。直接回车默认连接 radxa@radxa.local。若无法解析主机名或同一网络有多台鸭子，请输入目标 IP（默认用户 radxa）或 用户名@IP。也可用环境变量 MICRODUCK_BOARD 更改默认地址。确认目标后输入板端密码。不要在脚本中保存密码。
4. 新机自动准备 voiced 账号和配置。缺少 aplay 或 libopus.so.0 时，板端会用 apt 补装缺失的 alsa-utils 或 libopus0，需软件源可达。补装失败会在停服前中止。
5. 同时看到 “XiaoZhi ready: voiced active, enabled at boot, voice.chat status=disabled” 和 “[3/3] 更新完成” 才算本地安装通过。服务已开机自启，对话开关每次启动默认关闭。安装检查不调用云端、不录音也不播放。

二、App 联调与验收

1. 在手机安装测试 APK，按原方式连接到控制通道。确认能读取机器人状态。在「功能 → 小智对话」点刷新状态，再打开开关。板端须能访问小智云端。无需开启「板载语音控制」。
2. 新机若出现六位设备码，登录 https://xiaozhi.me 在目标智能体中添加设备，完整输入设备码并保留前导零。返回 App 点「重新连接小智」。已绑定的鸭子一般会直接就绪。请勿对外分享设备码。
3. 就绪后在「发给小智的文字」发送“一加一等于几？”，确认字幕、鸭子播报以及结束后可再次发送。测试会使用云端额度。播报时点「打断」，确认可重新提问。
4. 控制页按住说话，问“你是谁”，手机识别后仅把文字交给小智。完整动作口令仍走原动作控制。手动在聊天框输入“坐下”只聊天。动作口令分流建议先用模拟器验证。
5. 关闭小智，确认还能刷新机器人状态。正常重启后重连，检查初始开关关闭，再次开启应沿用原身份。新鸭子的首次绑定需用未绑定的设备验证，不要清除已绑定样机的身份模拟新机。
6. 如短句成功但长句出现 TEXT_UNSUPPORTED，保留原文并提示用户。云端曾拒绝较长文本，不能凭短句通过判定长句可用。

三、排查

可选的板端只读检查命令如下，不影响对话开关。
  systemctl is-enabled voiced.service
  systemctl is-active voiced.service mediad.service
  sudo journalctl -u voiced.service -n 40 --no-pager
前两条应分别输出 enabled 和两行 active。若服务正常但 App 不可用，先确认使用完整包、控制连接已就绪、系统时间正确、板端可联网。
服务程序在 /opt/robot/voice/bin/voiced，身份在 /etc/robot/voiced.json，升级优先沿用此文件的身份与播放设置。
仅在缺少此文件时尝试导入本板 /home/radxa/xiaozhi/xiaozhi_config.json。两者都不存在时使用物理网卡地址和新 UUID。
若出现 XiaoZhi skipped，安装程序会保留损坏的身份文件，跳过小智服务的安装，继续更新其他程序。修复原绑定后再运行完整更新。不要把身份文件、备份、日志或开发签名私钥放进交付包。

四、Windows 工具与精简更新

在 Windows 双击 Update-MicroDuck.cmd 更新包内保留的全部业务文件，或双击 Update-MicroDuck-Quick.cmd 精简更新。
主板地址格式为 用户名@IP 或 用户名@主机名。
命令行也可通过 -Board 指定地址，例如 .\Update-MicroDuck.ps1 -Board radxa@radxa.local。
仅输入一次主板密码，SSH 和 sudo 共用。需要 Windows PowerShell 5.1、OpenSSH 客户端。
首次连接时会自动保存该主板的 SSH 主机密钥。已保存的密钥发生变化时，更新会中止。

精简更新发送 bin/robotd、bin/mediad、bin/configd、systemd/configd.service、deploy/robotd.toml、scripts/keyboard-control.py、scripts/robot-sync-config、policies 目录中的全部 .onnx 文件，以及包内的 tools/servo-web。
若包中带有 scripts/duck_app_server.py，已安装 8081 扩展服务的主板也会更新此文件，恢复原有写保护及服务运行状态。
请保留上述七个文件及策略配置引用的模型。工具会重新加载 systemd，恢复更新前正在运行的 robotd、configd、mediad、padd、vision-follow 和随本次更新的 servo-web，并重试此次替换且原本启动失败的守护进程。
也可运行 .\Update-MicroDuck.ps1 -Quick。

主板应有标准系统运行依赖和 systemd 服务，/opt/robot/daemon/current 指向 /opt/robot/daemon/releases/ 下的已安装版本。

执行流程：
1. 连接主板，上传本目录中保留的文件到临时目录。
2. 停止正在运行的机器人相关服务。
3. 备份要覆盖的文件，临时解除这些文件原有的 +i 写保护。
4. 将文件写入板端对应位置，显示每个文件的进度和目标路径。
5. 恢复更新前的 +i 状态，包括 ONNX 和 robotd.toml；原本可写的文件保持可写。
6. 完整更新会重载 systemd，启动并检查随包的 voiced，恢复原本运行的其他服务。完整和精简更新都会检查重新启动的 robotd。若出现 robotd degraded，当前硬件状态不足以验证动作，请修复硬件后复测。
   自训模型文件缺失时会选用同槽位随包模型。若 robotd 报策略加载失败，安装程序会回退报错的自训槽位并重试。无法定位具体槽位时会重试随包配置。原配置备份和自训文件都会保留。
7. 显示完成或失败结果，并保留日志。

制作局部更新包时可删除无关文件。更新小智须同时保留 bin/mediad、bin/voiced、systemd/voiced.service。
包里没有的文件不会从板子删除，也不会要求补齐全部程序、模型或脚本。
请保留 Update-MicroDuck.ps1、Install-Board.py 和 MicroDuck.SshSession.exe。
Update-MicroDuck.cmd 是方便双击的入口。APK 如存在，需要在手机单独安装。
使用诊断版采集前翻滚日志后，可双击 docs\walk-testlog\Get-Walk-TestLog.bat 下载。

目标位置：
- bin、policies、models、speech、vision_follow、tools、scripts、docs、deploy：
  /opt/robot/daemon/current/ 下的对应目录。
- deploy/robotd.toml：同时更新 /etc/robot/robotd.toml。
- systemd/*.service、*.timer：同时更新 /etc/systemd/system/。
- systemd/sysusers.d/*.conf：同时更新 /usr/lib/sysusers.d/。
- 已安装 servo-web 时，其保留的代码文件也更新到服务实际工作目录；用户数据不清理。
- 调试台改名需要保留 tools/servo-web/name-access.sh。完整和精简更新都会为已安装的调试台配置读写蓝牙名称的权限。

设置蓝牙名称
托稳鸭子，按原流程启动调试台。打开 http://主板IP:8081，在「板端硬件测试 → 蓝牙名称」输入每台鸭子的名称，
点击「保存名称」，几秒后用手机重新扫描核对。最多 24 个字符，建议用短名称。更新包不会统一改写每台鸭子的名称。

日志：Windows logs/update-日期时间.log 保存本地操作记录；SSH 输出实时显示。
主板 /var/backups/microduck-direct-*/update.log 保存详细安装日志，旁边保留被替换文件的备份。
写入失败时尝试恢复旧文件、原写保护和服务状态；出现错误请查看日志，不把失败当成完成。
自动回滚针对替换文件、写保护及相关服务状态。已补装的系统依赖和创建的服务账号会保留。
此工具不修改原 OTA 版本身份，也不发布 Gitee。
