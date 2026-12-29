# 小智对话联调

板端 0.10.10（ARM64） · App 接口 API 25 · Android 测试版 0.1.32

## 1. 拉取分支

第一次使用，在 Windows 的终端中执行。

```powershell
git clone --branch feature/xiaozhi-text --single-branch https://gitee.com/offerexe/microduck_rust.git
cd microduck_rust
```

已有仓库时，在仓库根目录执行。

```powershell
git fetch origin
git switch feature/xiaozhi-text
git pull --ff-only origin feature/xiaozhi-text
```

## 2. 更新鸭子

1. 确认板端已有标准 MicroDuck 0.10.x 镜像，电脑能通过 SSH 访问鸭子。Windows 需要 PowerShell 5.1 和 OpenSSH 客户端。无需 WSL、编译工具或单独安装小智客户端。
2. 保持供电，让机器人停稳、解除使能，关闭对话并退出遥控。如果独立版小智还在运行，先正常退出。**完整更新会替换模型、服务及 `/etc/robot/robotd.toml`**，请先备份自定义参数。升级中控制和视频会暂时断开。
3. 双击仓库根目录 [Update-MicroDuck.cmd](../Update-MicroDuck.cmd)。输入测试板 IP，默认用户为 `radxa`，也可输入 `用户名@IP`。核对目标，再输入 SSH 和 sudo 共用的主板密码。脚本自动校验并解压 [board.zip](board.zip)，缺少音频依赖时板端需要能访问软件源。
4. 出现 `XiaoZhi ready: voiced active, enabled at boot, voice.chat status=disabled` 和 `[3/3] 更新完成` 后即可连接。服务已运行，初始对话开关关闭。已有设备身份会保留。

## 3. 手机测试

1. 把 [MicroDuck-0.1.32.apk](MicroDuck-0.1.32.apk) 传到 Android 手机安装。此包使用开发签名，仅供联调。若安装时签名冲突，先核对手机上的版本和数据备份，或使用测试机。
2. 沿用原有 App 控制连接，确认能读取机器人状态。打开「功能 → 小智对话」，板端需能联网。首次出现六位设备码时，在 [小智控制台](https://xiaozhi.me/) 添加设备，返回 App 点「重新连接小智」。
3. 先在聊天框发送“一加一等于几？”，确认字幕和鸭子播报。再到控制页按住说话，问“你是谁”。手机识别出完整动作口令时只走原控制流程，其余话在小智就绪后以文本发出。关闭小智后应仍能查询机器人状态。
4. 详细联调见 [App 接口文档](../docs/robot/app-xiaozhi-protocol.md)。云端曾拒绝部分长句并返回 `TEXT_UNSUPPORTED`，请单独记录该结果。

本机日志在 `dist/app-test-logs/`，板端日志及备份在 `/var/backups/microduck-direct-*/`。若提示板端包校验失败，请检查工作区是否完整拉取。[manifest.json](manifest.json) 记录板端源码基线、文件名与 SHA-256。
