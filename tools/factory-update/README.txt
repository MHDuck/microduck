MicroDuck Windows 更新工具

在 Windows 双击 Update-MicroDuck.cmd 更新包内保留的全部业务文件，或双击 Update-MicroDuck-Quick.cmd 精简更新。
按提示输入主板地址（用户名@IP 或主机名），直接回车使用 radxa@192.168.3.182，无需修改脚本。
命令行也可通过 -Board 指定地址，例如 .\Update-MicroDuck.ps1 -Board radxa@192.168.3.183。
仅输入一次主板密码，SSH 和 sudo 共用。需要 Windows PowerShell 5.1、OpenSSH 客户端。
首次连接时会自动保存该主板的 SSH 主机密钥。已保存的密钥发生变化时，更新会中止。

精简更新发送 bin/robotd、bin/mediad、bin/configd、systemd/configd.service、deploy/robotd.toml、scripts/keyboard-control.py、policies 目录中的全部 .onnx 文件，以及包内的 tools/servo-web。
若包中带有 scripts/duck_app_server.py，已安装 8081 扩展服务的主板也会更新此文件，恢复原有写保护及服务运行状态。
请保留上述六个文件和至少一个 ONNX 文件。工具会重新加载 systemd，恢复更新前正在运行的 robotd、configd、mediad、padd、vision-follow 和随本次更新的 servo-web。
也可运行 .\Update-MicroDuck.ps1 -Quick。

使用前请先给新 Duck 写入项目标准系统镜像，并确认主板已能通过 SSH 登录。
主板应已有标准 MicroDuck 0.10.x 安装、运行依赖和 systemd 服务，且
/opt/robot/daemon/current 指向 /opt/robot/daemon/releases/ 下的已安装版本。
本工具在此基础上部署更新；不负责给空白主板刷系统或安装基础运行环境。

执行流程：
1. 连接主板，上传本目录中保留的文件到临时目录。
2. 停止正在运行的机器人相关服务。
3. 备份要覆盖的文件，临时解除这些文件原有的 +i 写保护。
4. 将文件写入板端对应位置，显示每个文件的进度和目标路径。
5. 恢复更新前的 +i 状态，包括 ONNX 和 robotd.toml；原本可写的文件保持可写。
6. 完整更新会重载 systemd。更新后恢复原本运行的相关服务。
7. 显示完成或失败结果，并保留日志。

使用 Update-MicroDuck.cmd 时，可以删除不需要更新的文件或整个业务目录，只更新包内仍保留的文件。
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
此工具更新已有标准安装，不安装系统依赖、不修改 OTA 版本身份，也不发布 Gitee。
