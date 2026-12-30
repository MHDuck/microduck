# Prepare the ignored Vosk assets for a clean checkout or an offline build with cached archives.
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
# A PowerShell 7 parent launching WSL can pass a module path without the
# Windows PowerShell utility module. Load its built-in checksum command explicitly.
if (-not (Get-Command Get-FileHash -ErrorAction SilentlyContinue)) {
    Import-Module (Join-Path $PSHOME 'Modules\Microsoft.PowerShell.Utility\Microsoft.PowerShell.Utility.psd1')
}
Add-Type -AssemblyName System.IO.Compression.FileSystem
$vendor = Join-Path $PSScriptRoot 'third_party'
$assets = Join-Path $PSScriptRoot 'app/src/main/assets'

function Get-VerifiedArchive([string]$Url, [string]$Hash) {
    $file = Join-Path $vendor ([IO.Path]::GetFileName($Url))
    if (-not [IO.File]::Exists($file)) {
        $download = Join-Path $vendor (([guid]::NewGuid()).ToString() + '.part')
        try {
            Write-Host "Downloading $Url"
            Invoke-WebRequest -UseBasicParsing -Uri $Url -OutFile $download
            if ((Get-FileHash -LiteralPath $download -Algorithm SHA256).Hash -ne $Hash) {
                throw "Checksum mismatch: $Url"
            }
            if (-not [IO.File]::Exists($file)) { [IO.File]::Move($download, $file) }
        } finally {
            if ([IO.File]::Exists($download)) { [IO.File]::Delete($download) }
        }
    }
    if ((Get-FileHash -LiteralPath $file -Algorithm SHA256).Hash -ne $Hash) {
        throw "Checksum mismatch for cached dependency: $file"
    }
    return $file
}

function Restore-Entry($Entry, [string]$Path) {
    if ([IO.File]::Exists($Path)) {
        if ((Get-Item -LiteralPath $Path).Length -ne $Entry.Length) { throw "Incomplete dependency: $Path" }
        return
    }
    [void][IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($Path))
    $part = $Path + '.' + ([guid]::NewGuid()).ToString() + '.part'
    try {
        [IO.Compression.ZipFileExtensions]::ExtractToFile($Entry, $part)
        if (-not [IO.File]::Exists($Path)) { [IO.File]::Move($part, $Path) }
    } finally {
        if ([IO.File]::Exists($part)) { [IO.File]::Delete($part) }
    }
}

$maven = 'https://repo.maven.apache.org/maven2'
$deps = @(
    @{ Url="$maven/com/alphacephei/vosk-android/0.3.75/vosk-android-0.3.75.aar"; Hash='ab2f8b91ac8051561aa325546b35fed9a68b36b8121bac5c6fb927525c4adfad' },
    @{ Url="$maven/net/java/dev/jna/jna/5.18.1/jna-5.18.1.aar"; Hash='7f053e3ec99e14dd71259c82c1c8a02738d64a13c31226b2acc170f3060951e0' },
    @{ Url='https://alphacephei.com/vosk/models/vosk-model-small-cn-0.22.zip'; Hash='3af8b0e7e0f835ae9d414ce5df580237a3cfb08d586c9fbbb0f7ff29ad5b14ba'; Model='speech-model-cn' },
    @{ Url='https://alphacephei.com/vosk/models/vosk-model-small-en-us-0.15.zip'; Hash='30f26242c4eb449f948e42cb302dd7a686cb29a3423a8367f99ff41780942498'; Model='speech-model-en' }
)
foreach ($dep in $deps) {
    $archive = Get-VerifiedArchive $dep.Url $dep.Hash
    $name = [IO.Path]::GetFileNameWithoutExtension($archive)
    $zip = [IO.Compression.ZipFile]::OpenRead($archive)
    try {
        if (!$dep.Model) {
            Restore-Entry $zip.GetEntry('classes.jar') (Join-Path $vendor "$name/classes.jar")
            continue
        }
        $modelDir = [IO.Path]::GetFullPath((Join-Path $assets $dep.Model))
        foreach ($entry in $zip.Entries) {
            if (!$entry.Name) { continue }
            if (!$entry.FullName.StartsWith("$name/", [StringComparison]::Ordinal)) {
                throw "Unexpected entry in $archive"
            }
            $relative = $entry.FullName.Substring($name.Length + 1)
            $target = [IO.Path]::GetFullPath((Join-Path $modelDir $relative))
            if (!$target.StartsWith($modelDir + [IO.Path]::DirectorySeparatorChar, [StringComparison]::OrdinalIgnoreCase)) {
                throw "Invalid model entry: $relative"
            }
            Restore-Entry $entry $target
        }
    } finally { $zip.Dispose() }
}
