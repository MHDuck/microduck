#Requires -Version 5.1
param([string]$PackageRoot)
$ErrorActionPreference = 'Stop'
$testAppEntry = -not $PackageRoot
$launcher = Join-Path $PSScriptRoot 'Update-MicroDuck.ps1'
$scratch = Join-Path ([IO.Path]::GetTempPath()) ('microduck-launcher-test-' + [Guid]::NewGuid().ToString('N'))
[void][IO.Directory]::CreateDirectory($scratch)
try {
    if ($testAppEntry) {
        # Simulate a clean branch checkout. The mock compares every byte to an independent extraction.
        Add-Type -AssemblyName System.IO.Compression.FileSystem
        $PackageRoot = Join-Path $scratch 'app bundle'
        [IO.Compression.ZipFile]::ExtractToDirectory((Join-Path $PSScriptRoot '..\..\app-test\board.zip'), $PackageRoot)
    }
    $PackageRoot = (Resolve-Path -LiteralPath $PackageRoot).Path
    # This executable receives the real helper's arguments and stdin; it has no network code.
    $code = @'
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Text;
using System.Text.RegularExpressions;
public static class FakeSsh {
    static void Check(bool ok, string message) { if (!ok) throw new Exception(message); }
    public static int Main(string[] args) {
        try {
            var callLog = Environment.GetEnvironmentVariable("XH_TEST_SSH_LOG");
            if (!String.IsNullOrEmpty(callLog)) File.AppendAllText(callLog, "called\n");
            var board = Environment.GetEnvironmentVariable("XH_TEST_EXPECTED_BOARD");
            if (!String.IsNullOrEmpty(board)) Check(Array.IndexOf(args, board) >= 0, "Incorrect target board");
            int hostKeyMode = Array.IndexOf(args, "StrictHostKeyChecking=accept-new");
            Check(hostKeyMode > 0 && args[hostKeyMode - 1] == "-o", "SSH must accept only previously unseen host keys");
            if (Environment.GetEnvironmentVariable("XH_TEST_CHANGED_HOST_KEY") == "1") {
                Console.Error.WriteLine("Host key verification failed.");
                return 255;
            }
            string askpass = Environment.GetEnvironmentVariable("SSH_ASKPASS");
            Check(Environment.GetEnvironmentVariable("SSH_ASKPASS_REQUIRE") == "force", "Missing password helper policy");
            var askpassStart = new ProcessStartInfo(askpass, "\"test@invalid.example's password:\"");
            askpassStart.UseShellExecute = false;
            askpassStart.RedirectStandardOutput = true;
            using (Process passwordRequest = Process.Start(askpassStart)) {
                string answer = passwordRequest.StandardOutput.ReadToEnd();
                passwordRequest.WaitForExit();
                Check(passwordRequest.ExitCode == 0 && answer == "factory-test-only\n", "Password helper failed");
            }
            Check(Environment.CommandLine.Length < 30000, "SSH command line approaches the Windows limit");
            var encoded = Regex.Match(String.Join(" ", args), @"echo ([A-Za-z0-9+/=]+) \| base64 -d");
            Check(encoded.Success, "Missing helper command encoding");
            var command = Encoding.UTF8.GetString(Convert.FromBase64String(encoded.Groups[1].Value));
            bool quick = Environment.GetEnvironmentVariable("XH_TEST_QUICK") == "1";
            var install = "python3 -I \"$upload_dir/Install-Board.py\" \"$upload_dir\"" + (quick ? " --quick" : "");
            Check(command.Contains(install + "\n"), "Incorrect installer file or arguments");
            Check(!command.Contains("__INSTALLER__") && !command.Contains("-I -c"), "Inline installer remains");
            var receives = Regex.Matches(command, @"(?m)^receive ([A-Za-z0-9+/=]+) ([0-9]+)\r?$");
            Check(receives.Count > 1, "Missing payload receive commands");
            var root = new FileInfo(Path.Combine(Environment.GetEnvironmentVariable("XH_TEST_FIXTURE"), "Install-Board.py")).DirectoryName;
            var uploaded = new HashSet<string>();
            using (var input = Console.OpenStandardInput()) {
                Check(input.ReadByte() == 10, "Missing framing newline");
                int passwordLength = 0, value;
                while ((value = input.ReadByte()) != 10 && value != -1) ++passwordLength;
                Check(value == 10 && passwordLength > 0, "Missing password framing");
                var actual = new byte[65536];
                var expected = new byte[65536];
                for (int i = 0; i < receives.Count; ++i) {
                    var entry = receives[i];
                    var name = Encoding.UTF8.GetString(Convert.FromBase64String(entry.Groups[1].Value));
                    Check(uploaded.Add(name), "Duplicate payload file: " + name);
                    if (i == 0) Check(name == "Install-Board.py", "Installer must be the first payload file, got " + name);
                    var source = Path.GetFullPath(Path.Combine(root, name.Replace('/', Path.DirectorySeparatorChar)));
                    Check(source.StartsWith(root + Path.DirectorySeparatorChar, StringComparison.OrdinalIgnoreCase), "Unexpected payload path");
                    long remaining = Int64.Parse(entry.Groups[2].Value);
                    using (var file = File.OpenRead(source)) {
                        Check(file.Length == remaining, "Incorrect payload length: " + name);
                        while (remaining > 0) {
                            int count = (int)Math.Min(remaining, actual.Length), read = 0;
                            while (read < count) { int n = input.Read(actual, read, count - read); Check(n > 0, "Truncated payload: " + name); read += n; }
                            Check(file.Read(expected, 0, count) == count, "Fixture changed: " + name);
                            for (int j = 0; j < count; ++j) if (actual[j] != expected[j]) throw new Exception("Payload mismatch: " + name);
                            remaining -= count;
                        }
                    }
                }
                Check(input.ReadByte() == -1, "Unexpected trailing payload bytes");
            }
            if (quick) {
                var expected = new HashSet<string> { "Install-Board.py", "bin/robotd", "bin/mediad",
                    "bin/configd", "systemd/configd.service", "deploy/robotd.toml", "scripts/keyboard-control.py",
                    "policies/first.onnx", "policies/second model.onnx" };
                if (Environment.GetEnvironmentVariable("XH_TEST_QUICK_WEB") == "1") {
                    expected.Add("scripts/duck_app_server.py");
                    expected.UnionWith(new[] { "tools/servo-web/server.py", "tools/servo-web/vendor/local lib.js",
                        "tools/servo-web/assets/empty.txt", "tools/servo-web/defaults/directions.json",
                        "tools/servo-web/defaults/poses/default.json" });
                }
                Check(uploaded.SetEquals(expected), "Unexpected Quick payload: " + String.Join(", ", uploaded));
            } else {
                foreach (var folder in new[] { "bin", "deploy", "models", "policies", "speech", "vision_follow", "tools", "scripts", "systemd", "docs" }) {
                    var directory = Path.Combine(root, folder);
                    if (!Directory.Exists(directory)) continue;
                    foreach (var path in Directory.GetFiles(directory, "*", SearchOption.AllDirectories)) {
                        if (Regex.IsMatch(path, @"[\\/](__pycache__|\.venv)[\\/]")) continue;
                        var name = path.Substring(root.Length + 1).Replace('\\', '/');
                        Check(uploaded.Contains(name), "Existing payload was skipped: " + name);
                    }
                }
            }
            Console.WriteLine("FAKE_SSH_PASS: {0} payload files, command line {1} characters", receives.Count, Environment.CommandLine.Length);
            return 0;
        } catch (Exception error) { Console.Error.WriteLine(error.Message); return 1; }
    }
}
'@
    Add-Type -TypeDefinition $code -OutputAssembly (Join-Path $scratch 'ssh.exe') -OutputType ConsoleApplication
    # The former inline installer crossed CreateProcess's 32K command-line limit.
    $helperPath = Join-Path $PackageRoot 'MicroDuck.SshSession.exe'
    [void][Reflection.Assembly]::Load([IO.File]::ReadAllBytes($helperPath))
    $dummy = ConvertTo-SecureString 'factory-test-only' -AsPlainText -Force
    $limitReproduced = $false
    try {
        [void][MicroDuck.SshSession]::Run((Join-Path $scratch 'ssh.exe'), $helperPath,
            'test@invalid.example', ('x' * 25000), [string[]]@(), $dummy)
    } catch {
        $errorDetail = $_.Exception
        while ($errorDetail) {
            if ($errorDetail -is [ComponentModel.Win32Exception] -and $errorDetail.NativeErrorCode -eq 206) {
                $limitReproduced = $true
            }
            $errorDetail = $errorDetail.InnerException
        }
        if (-not $limitReproduced) { throw }
    } finally { $dummy.Dispose() }
    if (-not $limitReproduced) { throw 'Expected Windows to reject the oversized inline command' }
    Write-Output 'WINDOWS_LIMIT_REPRODUCED: oversized inline command rejected with error 206'
    $runner = @'
$ErrorActionPreference = 'Stop'
function Read-Host {
    param([string]$Prompt, [switch]$AsSecureString)
    if (-not $AsSecureString) {
        if ($env:XH_TEST_PROMPT_BOARD -ne '1') { throw 'Unexpected interactive input' }
        return $env:XH_TEST_BOARD_ANSWER
    }
    ConvertTo-SecureString 'factory-test-only' -AsPlainText -Force
}
if ($env:XH_TEST_APP_ENTRY -eq '1') {
    if ((Get-Command ssh.exe -CommandType Application | Select-Object -First 1).Source -ne $env:XH_TEST_FAKE_SSH) {
        throw 'Unexpected SSH helper in test'
    }
    & $env:XH_TEST_LAUNCHER -AppTest -Board 'test@invalid.example'
    exit $LASTEXITCODE
}
$source = [IO.File]::ReadAllText($env:XH_TEST_LAUNCHER)
$launch = [scriptblock]::Create($source.Replace('$PSScriptRoot', '$env:XH_TEST_FIXTURE'))
if ($env:XH_TEST_QUICK -eq '1') { & $launch -Board 'test@invalid.example' -Quick }
elseif ($env:XH_TEST_PROMPT_BOARD -eq '1') { & $launch }
else { & $launch -Board 'test@invalid.example' }
'@
    $runnerPath = Join-Path $scratch 'run.ps1'
    [IO.File]::WriteAllText($runnerPath, $runner, (New-Object Text.UTF8Encoding($true)))
    $start = New-Object Diagnostics.ProcessStartInfo
    $start.FileName = Join-Path $env:SystemRoot 'System32/WindowsPowerShell/v1.0/powershell.exe'
    $start.Arguments = '-NoProfile -ExecutionPolicy Bypass -File "' + $runnerPath + '"'
    $start.UseShellExecute = $false
    $start.CreateNoWindow = $true
    $start.RedirectStandardOutput = $true
    $start.RedirectStandardError = $true
    $start.EnvironmentVariables['PATH'] = $scratch + ';' + $env:PATH
    $start.EnvironmentVariables['XH_TEST_FIXTURE'] = $PackageRoot
    $start.EnvironmentVariables['XH_TEST_LAUNCHER'] = Join-Path $PackageRoot 'Update-MicroDuck.ps1'
    if ($testAppEntry) {
        $start.EnvironmentVariables['XH_TEST_LAUNCHER'] = $launcher
        $start.EnvironmentVariables['XH_TEST_APP_ENTRY'] = '1'
        $start.EnvironmentVariables['XH_TEST_FAKE_SSH'] = Join-Path $scratch 'ssh.exe'
    }
    $start.EnvironmentVariables['XH_TEST_EXPECTED_BOARD'] = 'test@invalid.example'
    $process = [Diagnostics.Process]::Start($start)
    $stdout = $process.StandardOutput.ReadToEndAsync()
    $stderr = $process.StandardError.ReadToEndAsync()
    if (-not $process.WaitForExit(60000)) { $process.Kill(); throw 'Launcher regression test timed out' }
    $output = $stdout.Result + $stderr.Result
    if ($process.ExitCode -ne 0 -or $output -notmatch 'FAKE_SSH_PASS:') { throw $output }
    Write-Output ($output -split "`r?`n" | Where-Object { $_ -match 'FAKE_SSH_PASS:' })
    $start.EnvironmentVariables['XH_TEST_LAUNCHER'] = $launcher
    $start.EnvironmentVariables.Remove('XH_TEST_APP_ENTRY')
    $minimalRoot = Join-Path $scratch 'minimal package'
    [void][IO.Directory]::CreateDirectory((Join-Path $minimalRoot 'bin'))
    Copy-Item -LiteralPath $helperPath -Destination (Join-Path $minimalRoot 'MicroDuck.SshSession.exe')
    [IO.File]::WriteAllText((Join-Path $minimalRoot 'Install-Board.py'), '# fixture installer')
    [IO.File]::WriteAllText((Join-Path $minimalRoot 'bin/configd'), 'fixture binary')
    $sshLog = Join-Path $scratch 'ssh-called'
    $start.EnvironmentVariables['XH_TEST_FIXTURE'] = $minimalRoot
    $start.EnvironmentVariables['XH_TEST_SSH_LOG'] = $sshLog
    foreach ($empty in @($false, $true)) {
        if ($empty) {
            [IO.File]::Delete((Join-Path $minimalRoot 'bin/configd'))
            [IO.File]::Delete($sshLog)
        }
        $process = [Diagnostics.Process]::Start($start)
        $stdout = $process.StandardOutput.ReadToEndAsync()
        $stderr = $process.StandardError.ReadToEndAsync()
        if (-not $process.WaitForExit(10000)) { $process.Kill(); throw 'Minimal package regression test timed out' }
        $output = $stdout.Result + $stderr.Result
        if ($empty) {
            if ($process.ExitCode -eq 0 -or (Test-Path -LiteralPath $sshLog)) { throw "Empty package was not rejected before SSH: $output" }
        } else {
            if ($process.ExitCode -ne 0 -or $output -notmatch 'FAKE_SSH_PASS: 2 payload files') { throw $output }
            $logs = @(Get-ChildItem -LiteralPath (Join-Path $minimalRoot 'logs') -Filter '*.log')
            if ($logs.Count -ne 1) { throw 'Missing process transcript' }
            $log = [IO.File]::ReadAllText($logs[0].FullName)
            if ($log.Contains('factory-test-only') -or -not $log.Contains('bin/configd') -or -not $log.Contains('[3/3]')) { throw 'Transcript lacks progress or leaks the password' }
        }
    }
    Write-Output 'MINIMAL_PACKAGE_PASS: one payload file accepted, empty package rejected before SSH, progress logged without password'
    [IO.File]::WriteAllText((Join-Path $minimalRoot 'bin/configd'), 'fixture binary')
    $start.EnvironmentVariables['XH_TEST_CHANGED_HOST_KEY'] = '1'
    $process = [Diagnostics.Process]::Start($start)
    $stdout = $process.StandardOutput.ReadToEndAsync()
    $stderr = $process.StandardError.ReadToEndAsync()
    if (-not $process.WaitForExit(10000)) { $process.Kill(); throw 'Host key verification regression test timed out' }
    $output = $stdout.Result + $stderr.Result
    if ($process.ExitCode -eq 0 -or $output -notmatch 'Host key verification failed' -or $output -match '\[3/3\]') {
        throw "Host key verification failure was not reported correctly: $output"
    }
    $start.EnvironmentVariables.Remove('XH_TEST_CHANGED_HOST_KEY')
    Write-Output 'HOST_KEY_PASS: new keys accepted by SSH policy; changed key failure reported without update success'
    $start.EnvironmentVariables['XH_TEST_PROMPT_BOARD'] = '1'
    $start.EnvironmentVariables['MICRODUCK_BOARD'] = 'radxa@192.0.2.12'
    foreach ($answer in @(' factory@192.0.2.123 ', '', '192.0.2.16', '-invalid')) {
        [IO.File]::Delete($sshLog)
        $start.EnvironmentVariables['XH_TEST_BOARD_ANSWER'] = $answer
        $expectedBoard = $answer.Trim()
        if (-not $expectedBoard) { $expectedBoard = 'radxa@192.0.2.12' }
        if ($expectedBoard -eq '192.0.2.16') { $expectedBoard = 'radxa@192.0.2.16' }
        $start.EnvironmentVariables['XH_TEST_EXPECTED_BOARD'] = $expectedBoard
        $process = [Diagnostics.Process]::Start($start)
        $stdout = $process.StandardOutput.ReadToEndAsync()
        $stderr = $process.StandardError.ReadToEndAsync()
        if (-not $process.WaitForExit(10000)) { $process.Kill(); throw 'Board prompt regression test timed out' }
        $output = $stdout.Result + $stderr.Result
        if ($answer -eq '-invalid') {
            if ($process.ExitCode -eq 0 -or (Test-Path -LiteralPath $sshLog)) { throw "Invalid board was not rejected before SSH: $output" }
        } elseif ($process.ExitCode -ne 0 -or $output -notmatch 'FAKE_SSH_PASS: 2 payload files') { throw $output }
    }
    Write-Output 'BOARD_PROMPT_PASS: custom and default targets received by SSH; invalid option rejected before SSH'

    $quickRoot = Join-Path $scratch ('quick package ' + [char]0x9E2D)
    foreach ($directory in @('bin', 'deploy', 'models', 'systemd', 'scripts', 'policies/subfolder', 'tools/other')) {
        [void][IO.Directory]::CreateDirectory((Join-Path $quickRoot $directory))
    }
    Copy-Item -LiteralPath $helperPath -Destination (Join-Path $quickRoot 'MicroDuck.SshSession.exe')
    foreach ($relative in @('Install-Board.py', 'bin/robotd', 'bin/mediad', 'bin/configd', 'systemd/configd.service', 'deploy/robotd.toml',
        'scripts/keyboard-control.py', 'policies/first.onnx', 'policies/second model.onnx', 'policies/notes.txt',
        'policies/subfolder/unused.onnx', 'models/unused.onnx', 'tools/other/unused.py')) {
        [IO.File]::WriteAllText((Join-Path $quickRoot $relative), "fixture $relative")
    }
    $start.EnvironmentVariables['XH_TEST_FIXTURE'] = $quickRoot
    $start.EnvironmentVariables['XH_TEST_EXPECTED_BOARD'] = 'test@invalid.example'
    $start.EnvironmentVariables['XH_TEST_QUICK'] = '1'
    foreach ($scenario in @('without web', 'with web', 'missing keyboard', 'missing binary', 'empty config', 'no policies')) {
        $start.EnvironmentVariables['XH_TEST_QUICK_WEB'] = if ($scenario -eq 'with web') { '1' } else { '0' }
        switch ($scenario) {
            'with web' {
                [IO.File]::WriteAllText((Join-Path $quickRoot 'scripts/duck_app_server.py'), 'fixture 8081 worker')
                foreach ($directory in @('vendor', 'assets', 'defaults/poses', 'poses', 'calib', 'logs', 'data', '.venv', '__pycache__')) {
                    [void][IO.Directory]::CreateDirectory((Join-Path $quickRoot "tools/servo-web/$directory"))
                }
                foreach ($relative in @('server.py', 'vendor/local lib.js', 'defaults/directions.json', 'defaults/poses/default.json',
                    'poses/user.json', 'calib/user.json', 'logs/user.log', 'data/private.wav', 'DIRECTIONS.json', 'offset.json', 'assets/offset.json',
                    '.venv/runtime', '__pycache__/ignored.pyc')) {
                    [IO.File]::WriteAllText((Join-Path $quickRoot "tools/servo-web/$relative"), "fixture $relative")
                }
                [IO.File]::WriteAllText((Join-Path $quickRoot 'tools/servo-web/assets/empty.txt'), '')
            }
            'missing keyboard' { [IO.File]::Delete((Join-Path $quickRoot 'scripts/keyboard-control.py')) }
            'missing binary' { [IO.File]::Delete((Join-Path $quickRoot 'bin/mediad')) }
            'empty config' { [IO.File]::WriteAllText((Join-Path $quickRoot 'deploy/robotd.toml'), '') }
            'no policies' {
                [IO.File]::WriteAllText((Join-Path $quickRoot 'deploy/robotd.toml'), 'fixture config again')
                Get-ChildItem -LiteralPath (Join-Path $quickRoot 'policies') -Filter '*.onnx' -File | Remove-Item
            }
        }
        [IO.File]::Delete($sshLog)
        $process = [Diagnostics.Process]::Start($start)
        $stdout = $process.StandardOutput.ReadToEndAsync()
        $stderr = $process.StandardError.ReadToEndAsync()
        if (-not $process.WaitForExit(10000)) { $process.Kill(); throw 'Quick package regression test timed out' }
        $output = $stdout.Result + $stderr.Result
        if ($scenario -in @('without web', 'with web')) {
            $expectedCount = if ($scenario -eq 'with web') { 15 } else { 9 }
            if ($process.ExitCode -ne 0 -or $output -notmatch "FAKE_SSH_PASS: $expectedCount payload files") { throw $output }
        } elseif ($process.ExitCode -eq 0 -or (Test-Path -LiteralPath $sshLog)) {
            throw "Quick package ($scenario) was not rejected before SSH: $output"
        }
        if ($scenario -eq 'missing keyboard') {
            [IO.File]::WriteAllText((Join-Path $quickRoot 'scripts/keyboard-control.py'), 'fixture keyboard again')
        }
        if ($scenario -eq 'missing binary') {
            [IO.File]::WriteAllText((Join-Path $quickRoot 'bin/mediad'), 'fixture mediad again')
        }
    }
    Write-Output 'QUICK_PACKAGE_PASS: core payload with and without Servo-Web, bundled defaults and runtime data exclusions in a Chinese/space path; invalid core rejected before SSH'
} finally {
    # Only delete the explicitly created temporary test directory, never the supplied package.
    $resolved = [IO.Path]::GetFullPath($scratch)
    $temporaryRoot = [IO.Path]::GetFullPath([IO.Path]::GetTempPath()).TrimEnd('\') + '\'
    if (-not $resolved.StartsWith($temporaryRoot, [StringComparison]::OrdinalIgnoreCase) -or
        [IO.Path]::GetFileName($resolved) -notlike 'microduck-launcher-test-*') { throw 'Unexpected test cleanup path' }
    Remove-Item -LiteralPath $resolved -Recurse -Force
}
