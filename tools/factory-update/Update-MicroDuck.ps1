#Requires -Version 5.1
param([string]$Board = 'radxa@192.168.3.182')
$ErrorActionPreference = 'Stop'

try {
    Import-Module (Join-Path $PSHOME 'Modules\Microsoft.PowerShell.Utility\Microsoft.PowerShell.Utility.psd1')
    $helper = Join-Path $PSScriptRoot 'MicroDuck.SshSession.exe'
    $installer = Join-Path $PSScriptRoot 'Install-Board.py'
    foreach ($file in @($helper, $installer)) {
        if (-not (Test-Path -LiteralPath $file -PathType Leaf)) { throw "缺少 $file。请解压整个 ZIP。" }
    }
    $files = @(
        foreach ($name in @('bin/robotd', 'deploy/robotd.toml', 'tools/servo-web/server.py')) {
            $path = Join-Path $PSScriptRoot $name
            if (-not (Test-Path -LiteralPath $path -PathType Leaf)) { throw "缺少 $name。" }
        }
        foreach ($name in @('bin', 'deploy', 'models', 'policies', 'speech', 'vision_follow', 'tools', 'scripts', 'systemd', 'docs')) {
            $folder = Join-Path $PSScriptRoot $name
            if (Test-Path -LiteralPath $folder -PathType Container) {
                Get-ChildItem -LiteralPath $folder -Recurse -File -Force |
                    Where-Object { $_.FullName -notmatch '[\\/](__pycache__|\.venv)[\\/]' } | Sort-Object FullName
            }
        }
    )
    $payload = @($files | ForEach-Object { $_.FullName })
    $receive = foreach ($file in $files) {
        $name = $file.FullName.Substring($PSScriptRoot.Length).TrimStart([char[]]@('\', '/')).Replace('\', '/')
        $encodedName = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($name))
        "receive $encodedName $($file.Length)"
    }
    $ssh = Get-Command ssh.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $ssh) { throw '缺少 ssh.exe。请在 Windows 的可选功能中启用 OpenSSH 客户端。' }

    $remote = @'
set -eu
umask 077
upload_dir=$(mktemp -d -p "$HOME" duck-direct.XXXXXXXX)
echo "Uploading replacement files to $upload_dir"
IFS= read -r framing
IFS= read -r update_password
receive() {
    name=$(printf '%s' "$1" | base64 -d)
    mkdir -p "$upload_dir/${name%/*}"
    head -c "$2" > "$upload_dir/$name"
    if [ "$(wc -c < "$upload_dir/$name")" -ne "$2" ]; then
        echo "Incomplete upload: $name" >&2
        exit 1
    fi
}
__RECEIVE__
if [ "$(head -c 1 | wc -c)" -ne 0 ]; then
    echo 'Upload changed while it was being sent.' >&2
    exit 1
fi
installer=$(printf '%s' '__INSTALLER__' | base64 -d)
printf '%s\n' "$update_password" | sudo -S -p '' /usr/bin/python3 -I -c "$installer" "$upload_dir"
unset update_password
rm -rf -- "$upload_dir" || echo "Could not remove temporary directory: $upload_dir" >&2
'@
    $installerBase64 = [Convert]::ToBase64String([IO.File]::ReadAllBytes($installer))
    $command = $remote.Replace("`r", '').Replace('__RECEIVE__', ($receive -join "`n")).Replace('__INSTALLER__', $installerBase64)
    [void][Reflection.Assembly]::Load([IO.File]::ReadAllBytes($helper))
    Write-Host "目标 $Board。请输入 SSH 和 sudo 共用的主板密码。"
    $password = Read-Host '主板密码' -AsSecureString
    try {
        $status = [MicroDuck.SshSession]::Run($ssh.Source, $helper, $Board, $command, $payload, $password)
    } finally {
        $password.Dispose()
    }
    if ($status -ne 0) { throw "板端未确认完成（SSH 退出码 $status）。请保留上面的提示和备份路径。" }

    Write-Host '全量替换完成。ONNX 和 robotd.toml 保持可写；备份路径已在窗口中显示。APK 请在安卓手机上单独安装。' -ForegroundColor Green
    exit 0
} catch {
    Write-Host "更新未确认成功。$($_.Exception.Message)" -ForegroundColor Red
    exit 1
}
