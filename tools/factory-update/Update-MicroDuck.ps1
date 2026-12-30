#Requires -Version 5.1
param([string]$Board = '', [switch]$Quick)
$ErrorActionPreference = 'Stop'
$defaultBoard = ([string]$env:MICRODUCK_BOARD).Trim()
if (-not $defaultBoard) { $defaultBoard = 'radxa@radxa.local' }
$transcriptStarted = $false

try {
    Import-Module (Join-Path $PSHOME 'Modules\Microsoft.PowerShell.Utility\Microsoft.PowerShell.Utility.psd1')
    try {
        $logDirectory = Join-Path $PSScriptRoot 'logs'
        [void][IO.Directory]::CreateDirectory($logDirectory)
        $logFile = Join-Path $logDirectory ('update-' + (Get-Date -Format 'yyyyMMdd-HHmmss-fff') + '.log')
        Start-Transcript -LiteralPath $logFile -NoClobber | Out-Null
        $transcriptStarted = $true
        Write-Host "过程日志：$logFile"
    } catch { Write-Warning "本地日志无法保存：$($_.Exception.Message)；请保留窗口输出。" }
    Write-Host '[1/3] 检查现有更新文件'
    $helper = Join-Path $PSScriptRoot 'MicroDuck.SshSession.exe'
    $installer = Join-Path $PSScriptRoot 'Install-Board.py'
    foreach ($file in @($helper, $installer)) {
        if (-not (Test-Path -LiteralPath $file -PathType Leaf)) { throw "缺少安装入口文件 $file。" }
    }
    $packageVersion = '未标注'
    $versionFile = Join-Path $PSScriptRoot 'version.toml'
    if ((Test-Path -LiteralPath $versionFile -PathType Leaf) -and
        ([IO.File]::ReadAllText($versionFile) -match '(?m)^version\s*=\s*"([^"]+)"')) { $packageVersion = $Matches[1] }
    $files = @(
        Get-Item -LiteralPath $installer
        if ($Quick) {
            Write-Host '精简更新模式会跳过小智服务。首次安装或升级小智，请使用 Update-MicroDuck.cmd 全量更新。' -ForegroundColor Yellow
            foreach ($name in @('bin/robotd', 'bin/mediad', 'bin/configd', 'systemd/configd.service', 'deploy/robotd.toml',
                'scripts/keyboard-control.py', 'scripts/robot-sync-config')) {
                $path = Join-Path $PSScriptRoot $name
                if (-not (Test-Path -LiteralPath $path -PathType Leaf)) { throw "缺少精简更新文件 $name。" }
                Get-Item -LiteralPath $path
            }
            $folder = Join-Path $PSScriptRoot 'policies'
            if (-not (Test-Path -LiteralPath $folder -PathType Container)) { throw '缺少 policies 目录。' }
            $models = @(Get-ChildItem -LiteralPath $folder -File -Force |
                Where-Object { $_.Extension -eq '.onnx' } | Sort-Object Name)
            if ($models.Count -eq 0) { throw 'policies 目录没有 ONNX 文件。' }
            $models
            $companion = Join-Path $PSScriptRoot 'scripts/duck_app_server.py'
            if (Test-Path -LiteralPath $companion -PathType Leaf) { Get-Item -LiteralPath $companion }
        }
    )
    if ($Quick) {
        foreach ($file in $files) {
            if ($file.Length -eq 0) { throw "更新文件为空：$($file.FullName)" }
        }
    }
    $folders = if ($Quick) { 'tools/servo-web' } else {
        'bin', 'deploy', 'models', 'policies', 'speech', 'vision_follow', 'tools', 'scripts', 'systemd', 'docs'
    }
    $files += @(
        foreach ($name in $folders) {
            $folder = Join-Path $PSScriptRoot $name
            if (Test-Path -LiteralPath $folder -PathType Container) {
                Get-ChildItem -LiteralPath $folder -Recurse -File -Force |
                    Where-Object {
                        $relative = $_.FullName.Substring($folder.Length + 1)
                        $_.FullName -notmatch '[\\/](__pycache__|\.venv)[\\/]' -and
                            (-not $Quick -or $relative -notmatch '^(poses|calib|logs|data)([\\/]|$)|^directions\.json$|(^|[\\/])offset\.json$')
                    } | Sort-Object FullName
            }
        }
    )
    if ($files.Count -le 1) { throw '没有可更新文件；请在 bin、deploy、policies 等目录中保留需要更新的文件。' }
    if (-not $Quick -and ((Test-Path -LiteralPath (Join-Path $PSScriptRoot 'bin/voiced')) -or
            (Test-Path -LiteralPath (Join-Path $PSScriptRoot 'systemd/voiced.service')))) {
        foreach ($name in @('bin/mediad','bin/voiced','systemd/voiced.service')) {
            $path = Join-Path $PSScriptRoot $name
            if (-not (Test-Path -LiteralPath $path -PathType Leaf) -or (Get-Item -LiteralPath $path).Length -eq 0) {
                throw "小智组件不完整，请重新解压完整包。缺少或为空的文件为 $name"
            }
        }
        Write-Host '将安装并启动小智服务，重启后自动运行。对话由 App 开启。'
    }
    Write-Host '请确认机器人已停稳、解除使能并保持供电。更新会断开控制连接，使用包内配置并保留可用的 App 自训模型绑定。'
    if ([string]::IsNullOrWhiteSpace($Board)) {
        $Board = Read-Host "主板地址（IP 或 用户名@主机名，回车使用 $defaultBoard）"
        if ([string]::IsNullOrWhiteSpace($Board)) { $Board = $defaultBoard }
    }
    $Board = $Board.Trim()
    if ($Board -match '^[0-9]{1,3}(\.[0-9]{1,3}){3}$') { $Board = "radxa@$Board" }
    if ($Board -notmatch '^[a-zA-Z0-9_][a-zA-Z0-9_-]*@[a-zA-Z0-9][a-zA-Z0-9.-]*$') {
        throw '请填写目标板 IP 或 用户名@主机名。未连接任何设备。'
    }
    Write-Host "更新包 $packageVersion：目标 $Board，更新 $($files.Count - 1) 个现有文件。"
    $payload = @($files | ForEach-Object { $_.FullName })
    # FileInfo.FullName expands Windows 8.3 names. Derive both sides from FileInfo.
    $rootPrefix = (Get-Item -LiteralPath $installer).DirectoryName.TrimEnd('\') + '\'
    $receive = foreach ($file in $files) {
        if (-not $file.FullName.StartsWith($rootPrefix, [StringComparison]::OrdinalIgnoreCase)) {
            throw "文件路径超出更新目录 $($file.FullName)"
        }
        $name = $file.FullName.Substring($rootPrefix.Length).Replace('\', '/')
        Write-Host "  $name ($($file.Length) bytes)"
        $encodedName = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($name))
        "receive $encodedName $($file.Length)"
    }
    $ssh = Get-Command ssh.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $ssh) { throw '缺少 ssh.exe。请在 Windows 的可选功能中启用 OpenSSH 客户端。' }

    $remote = @'
set -eu
umask 077
upload_dir=$(mktemp -d -p "$HOME" duck-direct.XXXXXXXX)
cleanup_upload() {
    rm -rf -- "$upload_dir" || echo "Could not remove temporary directory: $upload_dir" >&2
}
trap cleanup_upload EXIT
trap 'exit 1' HUP INT TERM
echo "Uploading replacement files to $upload_dir"
IFS= read -r framing
IFS= read -r update_password
receive() {
    name=$(printf '%s' "$1" | base64 -d)
    printf 'Receiving: %s (%s bytes)\n' "$name" "$2"
    mkdir -p "$(dirname "$upload_dir/$name")"
    head -c "$2" > "$upload_dir/$name"
    if [ "$(wc -c < "$upload_dir/$name")" -ne "$2" ]; then
        echo "Incomplete upload: $name" >&2
        exit 1
    fi
    printf 'Received: %s\n' "$name"
}
__RECEIVE__
if [ "$(head -c 1 | wc -c)" -ne 0 ]; then
    echo 'Upload changed while it was being sent.' >&2
    exit 1
fi
echo 'Upload complete; installing files and restoring permissions/services'
printf '%s\n' "$update_password" | sudo -S -p '' /usr/bin/python3 -I "$upload_dir/Install-Board.py" "$upload_dir"__INSTALL_ARGS__
unset update_password
'@
    $installArgs = if ($Quick) { ' --quick' } else { '' }
    $command = $remote.Replace("`r", '').Replace('__INSTALL_ARGS__', $installArgs).Replace('__RECEIVE__', ($receive -join "`n"))
    [void][Reflection.Assembly]::Load([IO.File]::ReadAllBytes($helper))
    Write-Host "目标 $Board。请输入 SSH 和 sudo 共用的主板密码。"
    $password = Read-Host '主板密码' -AsSecureString
    try {
        Write-Host '[2/3] 建立 SSH 连接并上传文件；随后由主板停止相关服务、更新文件、恢复权限和服务'
        $status = [MicroDuck.SshSession]::Run($ssh.Source, $helper, $Board, $command, $payload, $password)
    } finally {
        $password.Dispose()
    }
    if ($status -ne 0) { throw "板端未确认完成（SSH 退出码 $status）。请保留上面的提示和备份路径。" }

    Write-Host '[3/3] 更新完成，已恢复原有文件保护。请保留过程日志及板端备份路径。' -ForegroundColor Green
    if ($Quick) {
        Write-Host '本次精简更新未安装或升级小智服务（voiced）。' -ForegroundColor Yellow
    } elseif (Test-Path -LiteralPath (Join-Path $PSScriptRoot 'bin/voiced')) {
        Write-Host '请核对上方 XiaoZhi ready。若提示 XiaoZhi skipped，原绑定已保留，需修复本机身份后再安装小智。'
    }
    exit 0
} catch {
    Write-Host "更新未确认成功。$($_.Exception.Message)" -ForegroundColor Red
    exit 1
} finally {
    if ($transcriptStarted) { Stop-Transcript | Out-Null }
}
