# Gitee 主板 OTA 与安卓入口

Android、iOS 和其他客户端接入请看 [移动端 OTA 协议](app-ota-protocol.md)，包含 BLE 分包、认证、JSON-RPC 示例、错误处理和断线恢复。

Android APP 0.1.27 起可通过已连接的 WebRTC 控制通道调用 `update.status` 和 `update.check`。安装使用板端现有的蓝牙接口。Wi-Fi 查到新版本后，「连接蓝牙安装」会打开设备选择，连上所选设备后重新检查版本。

当前在线更新源是 `origin` 对应的 [microduck_rust 发行版](https://gitee.com/offerexe/microduck_rust/releases)。`origin` 保持 `https://gitee.com/offerexe/microduck_rust.git`。不再提供 GitHub Releases 或 Hugging Face 更新源；本地签名包 `--from` 保留用于首次迁移和离线恢复。

## APP 中使用

Android 源码在 `APP/android`，设置页最下面的「软件更新」升级**鸭子主板软件**。手机 APP 自身仍通过 APK 安装更新。

1. 通过蓝牙连接鸭子，确保鸭子自己的网络可以访问发行版地址。
2. 点击「检查更新 / 查询结果」，查看当前版本、可用版本和更新内容。
3. 放稳鸭子、停止运动并关闭语音，点击「安装更新」并确认版本。
4. APP 关闭当前遥控连接，通过现有 BLE `update.apply` 安装确认过的版本，显示下载进度和结果。板端仍执行签名、哈希、兼容性、运行状态检查与回退。
5. 安装过程中蓝牙断开不代表安装失败。重新连接后点击查询，读取主板记录的结果；APP 不会自动重试安装。

默认 `auto_apply = "off"`：定期检查不会自动安装。用户配置的自动升级策略不会在迁移中被改写。发布说明来自已验证签名的 manifest，按纯文本显示，不执行 HTML。

## 旧主板首次迁移

仅安装新版 APK 不能替换主板上的旧 `updaterd`。先使用现有本地签名包部署流程将本次完整 daemon 包安装到主板，之后才由主板在线检查 Gitee。

每个新包包含 `deploy/updater-source.toml`。新版 `updaterd` 从自己的发行版目录读取它，只在内存中替换 daemon 的更新源；`/etc/robot/updater.toml` 保留原样，旧版本回退时仍能读取原配置。单独复制 `updaterd` 二进制不能替代完整包迁移。

如果主板曾运行 `APP/board/install-runtime.sh`，先检查 `robotd`、`mediad` 的实际启动路径：该脚本生成的 `90-duck-app-runtime.conf` 会指向 `/opt/duck-app/bin`，覆盖标准发行版路径。正式启用 OTA 前，需备份并解除这两个临时运行时覆盖，使服务从 `/opt/robot/daemon/current/bin` 启动。不要删除其它硬件定制配置。

## 制作发行包

Linux/WSL 中复用 `scripts/dev-push.sh --package-only`，不需要 GitHub CI。构建工具和板端依赖准备沿用现有开发流程。

1. 修改根 `Cargo.toml` 的工作区版本，例如 `0.10.0`。正式标签采用 `daemon-v0.10.0`，使用三段数字版本；开发预发布不会出现在 APP 正式更新列表。
2. 编写 UTF-8 更新说明文件。不能为空，最多 4096 字节，以控制蓝牙消息大小。
3. 指定主板信任公钥所对应的签名私钥；私钥保存在仓库外。下面的私钥路径与说明文件路径需要替换为实际文件：

```sh
DUCK_RELEASE_VERSION=0.10.0 \
DUCK_CHANGELOG_FILE=/path/to/release-notes.txt \
DUCK_DEV_SECRET_KEY=/path/to/release.key \
sh scripts/dev-push.sh --package-only
```

脚本检查 `origin` 与已配置仓库一致，生成在线 manifest、供离线安装的版本 manifest 和签名文件。已有模型按原路径装入包，不改硬件参数、模型选择或 61D / 14D 合约。命令会重新生成工作区的 `staged/`、`dist/`，正式产物应另行留存。

准备好发行版后，在同一个标签下上传以下四个附件：

- `manifest.json`
- `manifest.json.minisig`
- `daemon-0.10.0.tar.zst`
- `daemon-0.10.0.tar.zst.minisig`

`0.10.0.manifest.json` 及其签名留作本地安装；APP 读取的是 `manifest.json`。不要在签名后直接修改更新说明或附件。发布后须从主板匿名读取发行版附件，验证完整在线下载链路。

Gitee 后端通过发行版标签 API 和 `attach_files` API 查找附件，不把 Gitee 的 `assets` 当作 GitHub 结构；manifest 中的发行版路径用于定位附件名称，实际下载地址由 Gitee 返回。公开读取不需要在 APK 或主板中放仓库令牌。扫描最多覆盖最近 500 个发行版，超出时需清理历史开发发行版或调整分页上限。

如果 Gitee 返回 `403 Forbidden (Rate Limit Exceeded)`，表示接口限流，不能据此判断仓库私有或更新器安装失败。暂停反复点击检查，稍后再试；没有 `Retry-After` 时无法确定恢复时间。更新器会识别这一响应，并在一次检查或升级中复用同一发行版的附件列表，减少重复请求；签名、哈希校验仍照常执行。

## 更新范围与依赖

daemon 包包含打包列表中的守护程序、编译进程序的网页、服务文件、安装钩子和已有策略文件。语音识别代码、关键词模型、`vision_follow` 视觉模块和 servo-web 调试台也随 daemon 目录切换；回退恢复上一版代码。用户数据和 Android APK 不会因此被整体替换。

本版本面向已部署语音和视觉环境的 radxa 主板：复用 `/home/radxa/microduck-speech/current/.venv` 与 `/home/radxa/microduck-vision/.venv` 的 Python 库，安装前加载新包语音模型并检查 OpenCV ArUco，失败则保留当前版本。安装钩子不会自动联网安装 Python 库；全新主板须先按语音和视觉部署文档准备运行环境。视觉服务通过固定启动脚本选择当前发行版；回退到尚未包含视觉模块的旧发行版时，恢复使用原来的独立部署目录。

若 APP 在「准备依赖与配置备份」显示 `Keywords changed; run prepare.py again`，表示新包中的两份语音词表逐字节不同。部分旧包的五条指令相同，仅 Windows 和 Linux 换行不同。此时主板仍运行原版本，客户可继续使用，待修复版发布后再在 APP 中检查更新。维护者可在 WSL 运行 `python3 speech/package.py --check-artifact <daemon包路径>` 检查留存包。新包会先核对模型哈希和词表内容，再把生成关键词识别文件时使用的词表原样装入两个位置。

系统库仍由已有安装钩子处理。第三方 ONNX Runtime / GStreamer 的安装脚本及其上游地址不属于 daemon 更新源，本次没有改写；已有本地依赖缓存可继续使用，缺失依赖仍可能需要外网或系统软件源。`apt` 等系统级变更不会随 daemon 目录回退而完全撤销。发布前应在相同板卡上验证依赖升级与回退，并检查发行包大小符合仓库的附件限制。

### servo-web 调试台

新包携带 servo-web 后端、网页、3D 模型、本地前端库和默认资源，与独立部署共用打包清单。已有 `servo-web.service` 时，保留服务用户、串口、端口及原虚拟环境，安装前用该环境检查新代码的依赖；缺少依赖会拒绝升级，先用 `scripts/web.sh --install` 修复环境。尚未安装调试台的主板跳过接入，首次安装仍使用该命令。

应用主板升级前须停止 servo-web；它与 robotd 等服务互斥，正在运行时安装检查会拒绝升级。OTA 不启动、不重启、不设置调试台开机自启。升级后按原方式手动启动 `servo-web.service`，便会加载当前发行版的代码；网页显示调试台版本，必要时刷新浏览器。

原部署目录（通常 `~/microduck/tools/servo-web`）继续存放 `directions.json`、`poses/`、`calib/`、`logs/`、照片和录音 `data/`；这些文件及 `/var/lib/robot/imu-calibration/offset.json` 都不会装入升级包或被覆盖。原 `server.py` 备份为 `.server-before-ota.py`，入口改为跟随 `/opt/robot/daemon/current`；回退到尚未携带调试台的旧包时，自动使用原独立部署代码。其它新版之间回退则使用所选版本的调试台代码。

源码修改不会改变已发布附件；servo-web OTA 需重新制作并发布新版本后生效。

## 本地验证

```sh
cargo check -p updater -p xtask
cargo test -p updater -p xtask
node --test APP/android/app/src/main/assets/tests/*.test.cjs
```

Windows 上设置 `DUCK_TEST_OTA_ONLY=1` 后运行 `APP/android/app/src/main/assets/tests/ui-smoke.cjs`，可用模拟蓝牙桥验证设置页、更新说明、确认/取消、进度与结果，不连接机器人。APK 用 `APP/android/build-apk.ps1` 生成。

`APP/` 当前由仓库 `.gitignore` 忽略。安卓源文件和 APK 已在本地修改，但普通 `git add` 不会包含它们；分享安卓源码时需按项目约定另行归档或调整跟踪范围。

## robotd 配置随 OTA 更新

后续重新打包的版本包含 `deploy/robotd.toml`，版本切换时完整写入主板 `/etc/robot/robotd.toml`。串口、IMU、策略及其它参数均以新包文件为准；此行为只针对 robotd 配置，不覆盖 updater.toml、网络凭据、摄像头方向 drop-in 或其它用户数据。

安装前检查 TOML 语法并保存旧配置，切换后在服务重启前原子替换。备份及进行中的事务记录保存在 `/var/lib/robot/robotd-config/state.json`（仅 root 可读写）。升级失败、手动回退或断电恢复时，robotd 和 mediad 的启动前检查会恢复所选版本对应的配置；首次回退到未携带配置的旧包，也能恢复安装前的板端配置。普通服务重启不覆盖板端手动修改。

从 0.10.5 起，配置同步兼容 Direct Update 留下的 `chattr +i`：只临时解锁目标配置，替换完成或失败后恢复原保护，原本可写的文件保持可写。事务记录保留恢复保护的要求，断电后重试或回退仍会恢复。音频库存放在发行目录之外，由 mediad 的 `StateDirectory=duck-audio` 授权写入；升级不清空音频库，也不对其添加不可变保护。

已发布的 0.10.0 / 0.10.1 附件不会随源码编辑改变。需要重新制作并发布新版本才能通过 APP 使用此配置更新机制。
