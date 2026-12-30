# Local HD1910 deployment rules

- **第一原则是让用户按预期顺利完成操作。** 能自动处理的就自动处理。只保留用户明确要求或功能、安全所必需的校验和确认。确需拦截时，简要说明原因和解决办法。

- Upstream is `https://gitee.com/moheng_robot/microduck_rust.git`; keep `origin` unchanged.
- Preserve the 61D observation / 14D action policy contract. There are 15 servos; the mouth's
  bus ID is 34 (verified on hardware 2026-10-31), not 15, and it is never a policy action.
- Local scope is deliberately narrow: standalone voice + isolated beak, walking random voice, and
  read-only camera/detector diagnostics. Do not re-import the old repository's experimental motor,
  HOME, fall, policy-path, model, or safety edits.
- `--sound-only` must send no `robot.mouth` command at all. Mouth-enabled standalone voice may power
  only the beak while the body is limp.
- Camera detection tests must not connect to robotd or move servos.
- Run Python unit tests, Rust format/check/tests, and review `git diff` after every upstream rebase.

## OTA 权限与升级回归

- **每次发布客户稳定版前，必须从客户在用的旧版本实机升级一次。** 让旧版 `updaterd` 安装本次签名候选包，确认安装钩子、服务重启和健康检查通过，核对运行版本且无自动回退。记录起止版本、包哈希和结果。个人 SSH 部署和工厂安装通过，仍须单独验证 OTA。未通过或未验证时暂停转正。
- 安装钩子继承旧版 `updaterd` 的 systemd 限制。即使以 root 运行，也可能没有切换用户的 `CAP_SETUID` 或切换组的 `CAP_SETGID`。排查时核对运行进程的 `/proc/<PID>/status` 中的 `CapEff` 和实际服务配置。修复必须能由旧更新器直接执行，不能依赖先更新自身或让客户手动改权限。
- 按服务实际用户、主组和附加组检查父目录通行、程序执行、配置读取和套接字访问。仅在切换身份阶段遇到 `EPERM` 时，允许通过 `systemd-run` 以相同服务身份重做检查，设置超时并核对退出码。真实访问被拒绝或检查无法完成时，保留失败回退，记录失败阶段、账号、路径和原因。禁止用 root 代测、放宽文件权限、关闭沙箱或跳过检查。
- 修改安装器、钩子、服务账号或权限时，同步检查个人、工厂和 Gitee 三个入口。在受限 systemd 环境回归验证正常访问、无法直接切换身份、真实权限不足三种情况，确认失败时恢复原文件、`chattr +i` 状态和服务状态。保留 0.10.12 的回归用例，覆盖 `voiced` 执行程序、读取配置和 `mediad` 写入语音套接字。
