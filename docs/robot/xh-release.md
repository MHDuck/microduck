# XH 用户发布与工厂打包

本项目是 MicroDuck 复刻版。维护者在 WSL 中先用 `bash xh_push.sh` 更新自己的 Duck 并调试，通过后用 `bash xh_push_factory.sh` 生成工厂包；工厂测试通过后，再用 `bash xh_push_gitee.sh` 发布客户稳定版。生成的工厂包里的 `Update-MicroDuck.cmd` 在 Windows 双击运行，用于安装到主板。

用户 OTA 与工厂包用途不同：用户 OTA 保留签名和哈希；工厂包允许直接替换 ONNX 和 `deploy/robotd.toml`，不要求重算校验码。

## 发布用户更新到 Gitee

1. 将根 `Cargo.toml` 的 `[workspace.package].version` 改成新的三段版本号；同步 `Cargo.lock`，编写 `docs/releases/daemon-v<版本>.md`（UTF-8，最多 4096 字节），提交准备发布的源代码和说明。既有正式版本禁止覆盖。
2. 使用现有 Linux/WSL 编译环境，并准备 `python3` 的 `requests`、`minisign`。本机已有这两个工具。签名默认沿用历次发布使用的 `~/.duck-keys/local.dev.key` 和对应 `.pub`；这要求目标主板已经信任该公钥及其开发密钥策略。部署到不同信任配置的主板时，用 `DUCK_DEV_SECRET_KEY` 和 `DUCK_RELEASE_PUBLIC_KEY` 指定该批主板已信任的密钥，不要临时生成替代密钥。
3. Gitee 令牌放在仓库外的 `~/.gitee-ota-token`，或通过 `GITEE_TOKEN_FILE` 指定。当前 WSL 也会读取 Windows 的 `C:\Users\Administrator\.gitee-ota-token`。令牌需要仓库/发行版写权限，不会装进更新包。
4. 执行：

```bash
# 重建主板全量包和 APK，再上传并发布。
bash xh_push_gitee.sh

# 使用已经调试好的指定 APK，重建主板包后发布。
bash xh_push_gitee.sh --apk APP/dist/MicroDuck-0.1.16.apk

# 先只制作并验签，不发布；无需连接机器人。
bash xh_push_gitee.sh --package-only --apk APP/dist/MicroDuck-0.1.16.apk

# 检查已有 dist 后发布；网络失败可用相同命令续传预发布。
bash xh_push_gitee.sh --publish-only
```

默认 APK 构建调用 Windows PowerShell 的 `APP/android/build-apk.ps1`；纯 Linux 必须用 `--apk` 指定现成 APK。`--notes 文件` 可指定其它更新说明。脚本不自动提交任何代码，也不改 `origin`。发布时要求工作区干净、包版本/源码提交/说明匹配；源码提交由新标签推到 Gitee，不会强制更新分支或旧标签。

产物位于 `dist/`：主板完整 `.tar.zst`、在线和离线 manifest 及各自签名、一个明确选定的 APK。构建先在临时目录完成，成功后复制客户发布文件，保留已有工厂目录、ZIP 和备份。APK 是发行版附件，手机需要单独安装；主板 OTA 不会替换手机应用。主板包按既有清单携带守护程序、servo-web、语音/视觉、模型、服务和配置。

发布先创建预发布，上传全部附件，再匿名下载逐件核对后转正式版本。已经上传的同名附件只能复用且必须字节一致，不能覆盖。遇到 Gitee 限流时保留预发布，稍后运行 `--publish-only` 继续；正式版本已成功发布后再次执行会明确拒绝，需查看发行版结果或使用新版本号。

用户 OTA 沿用现有 `robot-sync-config` 权限处理：临时解除目标配置原有的 `chattr +i`，成功或失败后恢复原保护；原先可写的配置仍保持可写。发布脚本不会连接机器人或执行主板安装。

## 工厂更新

使用根目录的 `xh_push_factory.sh`，运行 `bash xh_push_factory.sh --help` 查看参数。工厂目录中的 `README.txt` 说明 Windows 双击入口、模型与配置的编辑位置。快速更新包含机器人程序、配置、策略模型和包内的 servo-web。工厂包不会发布到用户 OTA 源，安装前可以手动替换文件。

```bash
# 重新编译完整工厂包与 APK，不需要签名密钥或 Gitee 令牌。
bash xh_push_factory.sh

# 重新编译主板全量包，携带已经调试好的 APK。
bash xh_push_factory.sh --apk APP/dist/MicroDuck-0.1.32.apk

# 已自行保留含 voiced 的工厂 tar.zst 时，可显式指定它。
bash xh_push_factory.sh --artifact /path/to/factory-daemon.tar.zst --apk APP/dist/MicroDuck-0.1.32.apk
```

默认生成仓库内的 `dist/MicroDuck-Factory/` 和 `dist/MicroDuck-Factory.zip`。包含程序、全部 `policies/*.onnx`、`deploy/robotd.toml`、服务、脚本、语音和视觉资源，以及 `APK/` 下的手机安装包。工厂版额外打入 `bin/voiced`、`systemd/voiced.service` 和 App 接口文档。缺少小智服务的旧包不能用作 `--artifact`。客户签名 OTA 流程保持原样。

首次部署或更新小智请用完整版。安装器自动准备音频依赖与账号，保留本机身份或为新机生成独立身份，启动 voiced 并验证初始对话开关关闭。手机首次开启时按提示绑定。Quick 模式不部署 voiced。详见[升级与自测](../../tools/factory-update/README.txt)。

重复运行时，先完成新目录和 ZIP，再把旧目录及 ZIP 移到 `dist/MicroDuck-Factory-backups/<时间戳>/`，最后替换当前工厂包。旧包里的手工修改和日志留在备份中，不自动混入新包；构建失败不会清空原工厂包或客户发布文件。可用 `--output /其他路径/MicroDuck-Factory` 改变输出位置，相关 ZIP 和备份也位于该目录旁。

把整个目录或 ZIP 交给工厂，ZIP 须先解压。Windows 端需要系统自带的 Windows PowerShell 5.1 和 OpenSSH 客户端，无需 WSL、Rust、Python 或编译环境；启动器会检查部署工具。新 Duck 应先刷好项目标准系统镜像，已有 MicroDuck 0.10.x、运行依赖、服务以及 `/opt/robot/daemon/current` 安装。本入口用于更新这套标准安装，不承担空白主板的系统初始化。

工厂包中的 `deploy/robotd.toml`、`policies/*.onnx` 和其它模型可直接编辑或替换。完整更新会覆盖板端配置，请先核对定制参数并让机器人停稳、解除使能。安装后恢复原有 `+i` 状态。Windows 双击 `Update-MicroDuck.cmd`，输入目标 IP 或 `用户名@IP` 和一次 SSH/sudo 共用密码。可在本机通过 `MICRODUCK_BOARD` 环境变量设置默认地址。APK 单独安装到手机。本地日志在 `logs/`，详细安装日志和备份在主板 `/var/backups/microduck-direct-*/`。

给 App 分支更新联调包时，先对完整工厂包验收。然后在仓库根目录用 Python 3.11+ 执行 `python3 tools/factory-update/export_app_test.py`，从验收过的 `dist/MicroDuck-Factory.zip` 导出 `app-test/board.zip`、测试 APK 和校验清单。使用 Windows PowerShell 5.1 运行 `tools\factory-update\test_windows_launcher.ps1` 验证传输。提交前检查版本号，移除过时的测试 APK 引用。根目录入口只部署分支所附的二进制包，修改源码后要重新编译、验收和导出。

首次连接时，Windows OpenSSH 自动记录该主板的 SSH 主机密钥。已保存的密钥发生变化时，更新会中止。

修改 `tools/factory-update/MicroDuck.SshSession.cs` 后，从仓库根目录用 Windows PowerShell 重建随包提供的程序。

```powershell
& "$env:WINDIR\Microsoft.NET\Framework\v4.0.30319\csc.exe" /nologo /optimize+ /target:exe /platform:anycpu '/out:tools\factory-update\MicroDuck.SshSession.exe' 'tools\factory-update\MicroDuck.SshSession.cs'
```
