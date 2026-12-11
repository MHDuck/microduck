param(
    [string]$Sdk = 'D:\Android\SDK',
    [string]$Jdk = 'C:\Program Files\Eclipse Adoptium\jdk-21.0.3.9-hotspot',
    [string]$BuildTools = '36.0.0'
)
$ErrorActionPreference = 'Stop'
$projectDir = $PSScriptRoot
$buildDir = Join-Path $env:LOCALAPPDATA 'MicroDuck\build'
$originalSource = Join-Path $projectDir 'app\src\main'
$outputDir = Join-Path (Split-Path $projectDir -Parent) 'dist'
$sdkTools = Join-Path $Sdk "build-tools\$BuildTools"
$androidJar = Join-Path $Sdk 'platforms\android-36\android.jar'
if (-not (Test-Path -LiteralPath (Join-Path $Jdk 'bin\javac.exe'))) {
    $Jdk = 'D:\Android\android-studio\jbr'
}
$java = Join-Path $Jdk 'bin\java.exe'
$javac = Join-Path $Jdk 'bin\javac.exe'
foreach ($required in @($java, $javac, $androidJar, (Join-Path $sdkTools 'aapt2.exe'))) {
    if (-not (Test-Path -LiteralPath $required)) { throw "Missing build tool: $required" }
}
& (Join-Path $projectDir 'restore-dependencies.ps1')
function Run-Checked([string]$Program, [string[]]$Arguments) {
    & $Program @Arguments
    if ($LASTEXITCODE -ne 0) { throw "$Program exited with $LASTEXITCODE" }
}
# A fresh subdirectory avoids deleting any developer outputs.
$buildDir = Join-Path $buildDir ([DateTime]::UtcNow.ToString('yyyyMMdd-HHmmss-fff'))
$classes = Join-Path $buildDir 'classes'
$generated = Join-Path $buildDir 'generated'
$dex = Join-Path $buildDir 'dex'
New-Item -ItemType Directory -Force -Path $buildDir,$classes,$generated,$dex,$outputDir | Out-Null
# aapt2 on Windows does not reliably handle non-ASCII source paths.
$sourceDir = Join-Path $buildDir 'source'
Copy-Item -LiteralPath $originalSource -Destination $sourceDir -Recurse
Add-Type -AssemblyName System.IO.Compression.FileSystem
$dependencyJars = @()
$nativeLibraries = @()
foreach ($dependency in @('vosk-android-0.3.75', 'jna-5.18.1')) {
    $aar = Join-Path $projectDir ('third_party\' + $dependency + '.aar')
    $dependencyDir = Join-Path $buildDir $dependency
    New-Item -ItemType Directory -Path $dependencyDir | Out-Null
    $bundle = [System.IO.Compression.ZipFile]::OpenRead($aar)
    try {
        $jar = Join-Path $dependencyDir 'classes.jar'
        [System.IO.Compression.ZipFileExtensions]::ExtractToFile($bundle.GetEntry('classes.jar'), $jar)
        $dependencyJars += $jar
        foreach ($entry in $bundle.Entries) {
            if ($entry.FullName -match '^jni/(arm64-v8a|armeabi-v7a|x86|x86_64)/([a-zA-Z0-9_]+\.so)$') {
                $abi = $Matches[1]; $library = $Matches[2]
                $file = Join-Path $dependencyDir ($abi + '-' + $library)
                [System.IO.Compression.ZipFileExtensions]::ExtractToFile($entry, $file)
                $nativeLibraries += @{ File = $file; Entry = "lib/$abi/$library" }
            }
        }
    } finally { $bundle.Dispose() }
}
foreach ($modelName in @('speech-model-cn', 'speech-model-en')) {
    $modelRoot = Join-Path $sourceDir ('assets\' + $modelName)
    if (-not (Test-Path -LiteralPath (Join-Path $modelRoot 'am\final.mdl'))) { throw ('Bundled speech model is missing: ' + $modelName) }
}
$resources = Join-Path $buildDir 'resources.zip'
Run-Checked (Join-Path $sdkTools 'aapt2.exe') @('compile','--dir',(Join-Path $sourceDir 'res'),'-o',$resources)
$unsigned = Join-Path $buildDir 'unsigned.apk'
Run-Checked (Join-Path $sdkTools 'aapt2.exe') @('link','--debug-mode','-o',$unsigned,'--manifest',(Join-Path $sourceDir 'AndroidManifest.xml'),'-I',$androidJar,'--java',$generated,'--min-sdk-version','28','--target-sdk-version','36','--version-code','27','--version-name','0.1.26',$resources)
$javaSources = @(Get-ChildItem -LiteralPath (Join-Path $sourceDir 'java'),$generated -Recurse -Filter '*.java' | ForEach-Object { $_.FullName })
Run-Checked $javac (@('-encoding','UTF-8','--release','17','-classpath',((@($androidJar) + $dependencyJars) -join ';'),'-d',$classes) + $javaSources)
$classJar = Join-Path $buildDir 'classes.jar'
Run-Checked (Join-Path $Jdk 'bin\jar.exe') @('--create','--file',$classJar,'-C',$classes,'.')
Run-Checked $java (@('-cp',(Join-Path $sdkTools 'lib\d8.jar'),'com.android.tools.r8.D8','--lib',$androidJar,'--min-api','28','--output',$dex,$classJar) + $dependencyJars)
$archive = [System.IO.Compression.ZipFile]::Open($unsigned, [System.IO.Compression.ZipArchiveMode]::Update)
try {
    # Windows aapt2 -A writes backslashes in nested ZIP local headers; AssetManager cannot open them.
    $assetRoot = Join-Path $sourceDir 'assets'
    Get-ChildItem -LiteralPath $assetRoot -Recurse -File | ForEach-Object {
        $entryName = 'assets/' + $_.FullName.Substring($assetRoot.Length + 1).Replace('\', '/')
        [System.IO.Compression.ZipFileExtensions]::CreateEntryFromFile($archive, $_.FullName, $entryName, [System.IO.Compression.CompressionLevel]::Optimal) | Out-Null
    }
    Get-ChildItem -LiteralPath $dex -Filter '*.dex' | ForEach-Object {
        [System.IO.Compression.ZipFileExtensions]::CreateEntryFromFile($archive, $_.FullName, $_.Name, [System.IO.Compression.CompressionLevel]::Optimal) | Out-Null
    }
    foreach ($library in $nativeLibraries) {
        [System.IO.Compression.ZipFileExtensions]::CreateEntryFromFile($archive, $library.File, $library.Entry, [System.IO.Compression.CompressionLevel]::Optimal) | Out-Null
    }
} finally { $archive.Dispose() }
$aligned = Join-Path $buildDir 'aligned.apk'
Run-Checked (Join-Path $sdkTools 'zipalign.exe') @('-f','-p','4',$unsigned,$aligned)
$keyDir = Join-Path ([Environment]::GetFolderPath('LocalApplicationData')) 'MicroDuck\signing'
$key = Join-Path $keyDir 'development.jks'
if (-not (Test-Path -LiteralPath $key)) {
    New-Item -ItemType Directory -Force -Path $keyDir | Out-Null
    Run-Checked (Join-Path $Jdk 'bin\keytool.exe') @('-genkeypair','-keystore',$key,'-alias','microduck-dev','-storepass','android','-keypass','android','-keyalg','RSA','-keysize','2048','-validity','10000','-dname','CN=MicroDuck Development')
}
$apk = Join-Path $buildDir 'MicroDuck-0.1.26.apk'
Run-Checked $java @('-jar',(Join-Path $sdkTools 'lib\apksigner.jar'),'sign','--ks',$key,'--ks-key-alias','microduck-dev','--ks-pass','pass:android','--key-pass','pass:android','--out',$apk,$aligned)
Run-Checked $java @('-jar',(Join-Path $sdkTools 'lib\apksigner.jar'),'verify','--verbose',$apk)
$destination = Join-Path $outputDir 'MicroDuck-0.1.26.apk'
Copy-Item -LiteralPath $apk -Destination $destination -Force
Get-FileHash -LiteralPath $apk -Algorithm SHA256 | Format-List
Write-Output "APK: $destination"
