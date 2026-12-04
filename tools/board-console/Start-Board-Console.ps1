param([switch]$SetupOnly)
$ErrorActionPreference = 'Stop'
$appData = Join-Path $env:LOCALAPPDATA 'MicroDuckBoardConsoleMaster'
$app = Join-Path $PSScriptRoot 'board_console.py'
$requirements = Join-Path $PSScriptRoot 'requirements.txt'
$transcript = $false
$setupLock = $null
$exitCode = 0

function Test-Python($path, $code) {
    $ErrorActionPreference = 'Continue'
    & $path -c $code 2>$null | Out-Null
    return $LASTEXITCODE -eq 0
}

function Invoke-Python($path, [string[]]$arguments, $failure) {
    $ErrorActionPreference = 'Continue'
    & $path @arguments
    if ($LASTEXITCODE -ne 0) { throw "$failure (exit code $LASTEXITCODE)." }
}

function Install-Dependency($name, $url, $arguments, $sha256, $publisher) {
    $installer = Join-Path $appData ("setup-$([guid]::NewGuid()).exe")
    try {
        Write-Host "Downloading $name ..."
        Invoke-WebRequest -UseBasicParsing -Uri $url -OutFile $installer -TimeoutSec 180
        if ($sha256) {
            if ((Get-FileHash -LiteralPath $installer -Algorithm SHA256).Hash -ne $sha256) {
                throw "$name download failed SHA-256 verification."
            }
        } else {
            $signature = Get-AuthenticodeSignature -FilePath $installer
            if ($signature.Status -ne 'Valid' -or $signature.SignerCertificate.Subject -notmatch $publisher) {
                throw "$name download failed publisher verification."
            }
        }
        Write-Host "Installing $name ..."
        $process = Start-Process -FilePath $installer -ArgumentList $arguments -WindowStyle Hidden -PassThru -Wait
        if ($process.ExitCode -eq 3010) { throw "$name installed. Restart Windows and run the launcher again." }
        if ($process.ExitCode -ne 0) { throw "$name installer exited with code $($process.ExitCode)." }
    } finally {
        Remove-Item -LiteralPath $installer -ErrorAction SilentlyContinue
    }
}

try {
    [IO.Directory]::CreateDirectory($appData) | Out-Null
    $log = Join-Path $appData 'launcher.log'
    Start-Transcript -Path $log -Append | Out-Null
    $transcript = $true
    if (-not [Environment]::Is64BitOperatingSystem) { throw 'This tool needs 64-bit Windows.' }
    foreach ($file in @($app, $requirements)) {
        if (-not (Test-Path -LiteralPath $file -PathType Leaf)) {
            throw "Missing $file. Extract the entire Board Console folder before launching."
        }
    }
    $setupLock = [IO.File]::Open((Join-Path $appData 'setup.lock'), 'OpenOrCreate', 'Write', 'None')
    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

    # Keep the environment on this PC. A venv copied from another PC contains absolute paths.
    $environment = Join-Path $appData 'venv'
    $python = Join-Path $environment 'Scripts\python.exe'
    $probe = "import platform,sys,tkinter,venv,ensurepip; assert sys.version_info >= (3,11) and platform.machine().upper()=='AMD64' and sys.maxsize > 2**32"
    $venvReady = $false
    if (Test-Path -LiteralPath $python) {
        $venvReady = Test-Python $python ($probe + '; import pip')
    }
    if (-not $venvReady) {
        $runtime = Join-Path $appData 'Python313'
        $basePython = Join-Path $runtime 'python.exe'
        $usable = $false
        $candidates = @($basePython)
        foreach ($command in @('py.exe', 'python.exe')) {
            $candidate = Get-Command $command -CommandType Application -ErrorAction SilentlyContinue
            if ($candidate -and $candidate.Source -notlike '*\Microsoft\WindowsApps\*') {
                $candidates += $candidate.Source
            }
        }
        foreach ($candidate in $candidates) {
            if (-not (Test-Path -LiteralPath $candidate)) { continue }
            if (Test-Python $candidate $probe) {
                $basePython = $candidate
                $usable = $true
                break
            }
        }
        if (-not $usable) {
            $options = "/quiet InstallAllUsers=0 TargetDir=`"$runtime`" Include_launcher=0 Include_test=0 Include_tcltk=1 Include_pip=1 PrependPath=0 Shortcuts=0"
            Install-Dependency 'Python 3.13 x64' 'https://www.python.org/ftp/python/3.13.14/python-3.13.14-amd64.exe' $options `
                'c54d9b9bbb8a36e6489363ddd01139707fd781d72f1f9e90c7ec65d0061368e0' $null
            $basePython = Join-Path $runtime 'python.exe'
        }
        if (Test-Path -LiteralPath $environment) {
            Move-Item -LiteralPath $environment -Destination ($environment + '.bak-' + [guid]::NewGuid())
        }
        Write-Host 'Creating Python environment ...'
        Invoke-Python $basePython @('-m', 'venv', $environment) 'Could not create the Python environment'
    }

    $imports = 'import tkinter,paramiko,onnxruntime'
    if (-not (Test-Python $python $imports)) {
        Write-Host 'Installing Python dependencies ...'
        Invoke-Python $python @('-m', 'pip', 'install', '--disable-pip-version-check', '--log',
                                (Join-Path $appData 'pip.log'), '-r', $requirements) 'Dependency installation failed. Check the PyPI connection and pip.log'
        $loadError = & $python -c @'
import traceback
try:
    import onnxruntime
except (ImportError, OSError):
    print(traceback.format_exc())
'@
        if ($loadError -match '(?i)DLL load failed|WinError (126|127)') {
            Install-Dependency 'Microsoft Visual C++ Runtime x64' 'https://aka.ms/vc14/vc_redist.x64.exe' '/install /quiet /norestart' $null 'CN=Microsoft Corporation(?:,|$)'
        }
        Invoke-Python $python @('-c', $imports) 'Python dependencies could not load. See the Python error above'
    }
    $setupLock.Dispose()
    $setupLock = $null
    Write-Host 'Environment ready.'
    if (-not $SetupOnly) {
        Invoke-Python $python @($app) 'Board Console could not run'
    }
} catch {
    Write-Host "Board Console: $($_.Exception.Message)" -ForegroundColor Red
    $exitCode = 1
} finally {
    if ($setupLock) { $setupLock.Dispose() }
    if ($transcript) { Stop-Transcript | Out-Null }
}
exit $exitCode
