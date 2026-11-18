# XH 用户发布与工厂打包

两个打包脚本在本仓库目录用 Linux/WSL 的 Bash 执行，例如 `bash xh_push_update.sh`。直接用 `sh` 会忽略首行解释器声明；当前版本会先自动转到 Bash，旧版会报 `Bad substitution` 或 `[[: not found`。生成的工厂包里的 `Update-MicroDuck.cmd` 则在 Windows 双击运行，用于安装到主板。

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
bash xh_push_gitee.sh --apk APP/dist/MicroDuck-0.1.15.apk

# 先只制作并验签，不发布；无需连接机器人。
bash xh_push_gitee.sh --package-only --apk APP/dist/MicroDuck-0.1.15.apk

# 检查已有 dist 后发布；网络失败可用相同命令续传预发布。
bash xh_push_gitee.sh --publish-only
```

默认 APK 构建调用 Windows PowerShell 的 `APP/android/build-apk.ps1`；纯 Linux 必须用 `--apk` 指定现成 APK。`--notes 文件` 可指定其它更新说明。脚本不自动提交任何代码，也不改 `origin`。发布时要求工作区干净、包版本/源码提交/说明匹配；源码提交由新标签推到 Gitee，不会强制更新分支或旧标签。

产物位于 `dist/`：主板完整 `.tar.zst`、在线和离线 manifest 及各自签名、一个明确选定的 APK。APK 是发行版附件，手机需要单独安装；主板 OTA 不会替换手机应用。主板包按既有清单携带守护程序、servo-web、语音/视觉、模型、服务和配置。

发布先创建预发布，上传全部附件，再匿名下载逐件核对后转正式版本。已经上传的同名附件只能复用且必须字节一致，不能覆盖。遇到 Gitee 限流时保留预发布，稍后运行 `--publish-only` 继续；正式版本已成功发布后再次执行会明确拒绝，需查看发行版结果或使用新版本号。

用户 OTA 沿用现有 `robot-sync-config` 权限处理：临时解除目标配置原有的 `chattr +i`，成功或失败后恢复原保护；原先可写的配置仍保持可写。发布脚本不会连接机器人或执行主板安装。

## 工厂更新

使用根目录的 `xh_push_update.sh`，先运行 `bash xh_push_update.sh --help` 查看参数。工厂目录中的 `README.txt` 说明 Windows 双击入口、模型与配置的编辑位置。工厂包不会发布到用户 OTA 源，安装前可以手动替换文件。

```bash
# 重新编译完整工厂包与 APK，不需要签名密钥或 Gitee 令牌。
bash xh_push_update.sh

# 复用刚生成的全量包和已调试 APK。
bash xh_push_update.sh --artifact dist/daemon-0.10.6.tar.zst --apk APP/dist/MicroDuck-0.1.15.apk
```

默认在仓库上两级目录生成 `MicroDuck-<版本>-Direct-Update/` 和同名 ZIP；已有目录不会覆盖，重复制作同一版本时用 `--output /新的输出目录`，避免丢失工厂手动修改的文件。原 `MicroDuck-0.10.4-Direct-Update` 不变。

工厂包中的 `deploy/robotd.toml`、`policies/*.onnx` 和其它模型可直接编辑或替换，不带更新包签名或哈希清单。也可删掉不需要更新的业务文件或目录：只上传仍保留的内容，板端其它文件保留。安装后所有目标均恢复原有 `+i` 状态，包括模型和配置；原本可写的文件保持可写。Windows 解压后双击 `Update-MicroDuck.cmd`，一次输入 SSH/sudo 共用密码，按包内说明设置主板地址，APK 单独安装到手机。本地日志在 `logs/`，详细安装日志和备份在主板 `/var/backups/microduck-direct-*/`。
