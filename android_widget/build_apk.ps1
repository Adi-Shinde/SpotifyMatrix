$ErrorActionPreference = 'Stop'

$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
$Build = Join-Path $Root "build"
$OutApk = Join-Path $Root "SpotifyMatrixWidget.apk"

# Locate JDK 17+
$JavaBin = $null
if (Get-Command javac -ErrorAction SilentlyContinue) {
    $JavaBin = Split-Path -Parent (Get-Command javac).Source
} else {
    $jdk = Get-ChildItem "C:\Program Files\Eclipse Adoptium\jdk-17*","C:\Program Files\Java\jdk-17*","C:\Program Files\Microsoft\jdk-17*" -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($jdk) { $JavaBin = Join-Path $jdk.FullName "bin" }
}
if (-not $JavaBin -or -not (Test-Path (Join-Path $JavaBin "javac.exe"))) {
    throw "JDK 17 (javac.exe) not found."
}
$JavaHome = Split-Path -Parent $JavaBin
$env:JAVA_HOME = $JavaHome
$env:PATH = "$JavaBin;$env:PATH"

$SdkRoot = if ($env:ANDROID_SDK_ROOT) { $env:ANDROID_SDK_ROOT } elseif ($env:ANDROID_HOME) { $env:ANDROID_HOME } else { "C:\Android\Sdk" }
$AndroidJar = Join-Path $SdkRoot "platforms\android-34\android.jar"
$BuildTools = Join-Path $SdkRoot "build-tools\34.0.0"

foreach ($p in @($AndroidJar, (Join-Path $BuildTools "aapt2.exe"), (Join-Path $BuildTools "d8.bat"), (Join-Path $BuildTools "zipalign.exe"), (Join-Path $BuildTools "apksigner.bat"))) {
    if (-not (Test-Path $p)) { throw "Missing Android SDK tool/file: $p" }
}

if (Test-Path $Build) { Remove-Item -Recurse -Force $Build }
New-Item -ItemType Directory -Force -Path "$Build\gen", "$Build\classes", "$Build\dex" | Out-Null

Write-Host "[1/6] aapt2 compile resources..."
& (Join-Path $BuildTools "aapt2.exe") compile --dir (Join-Path $Root "res") -o "$Build\res.zip"
if ($LASTEXITCODE -ne 0) { throw "aapt2 compile failed" }

Write-Host "[2/6] aapt2 link resources + manifest..."
& (Join-Path $BuildTools "aapt2.exe") link `
    -o "$Build\base.apk" `
    -I $AndroidJar `
    --manifest (Join-Path $Root "AndroidManifest.xml") `
    --java "$Build\gen" `
    --auto-add-overlay `
    "$Build\res.zip"
if ($LASTEXITCODE -ne 0) { throw "aapt2 link failed" }

Write-Host "[3/6] javac compile sources..."
$JavaFiles = @(Get-ChildItem -Path (Join-Path $Root "src"), "$Build\gen" -Recurse -Filter "*.java" | ForEach-Object { $_.FullName })
& (Join-Path $JavaBin "javac.exe") --release 11 -encoding UTF-8 -classpath $AndroidJar -d "$Build\classes" @JavaFiles
if ($LASTEXITCODE -ne 0) { throw "javac failed" }

Write-Host "[4/6] d8 dex..."
$ClassFiles = @(Get-ChildItem -Path "$Build\classes" -Recurse -Filter "*.class" | ForEach-Object { $_.FullName })
& (Join-Path $BuildTools "d8.bat") --lib $AndroidJar --min-api 26 --output "$Build\dex" @ClassFiles
if ($LASTEXITCODE -ne 0) { throw "d8 failed" }

Write-Host "[5/6] Add classes.dex & zipalign..."
Copy-Item "$Build\base.apk" "$Build\unsigned.apk" -Force
Add-Type -AssemblyName System.IO.Compression
Add-Type -AssemblyName System.IO.Compression.FileSystem
$zip = [System.IO.Compression.ZipFile]::Open("$Build\unsigned.apk", [System.IO.Compression.ZipArchiveMode]::Update)
[System.IO.Compression.ZipFileExtensions]::CreateEntryFromFile($zip, "$Build\dex\classes.dex", "classes.dex", [System.IO.Compression.CompressionLevel]::Optimal) | Out-Null
$zip.Dispose()

& (Join-Path $BuildTools "zipalign.exe") -f -p 4 "$Build\unsigned.apk" "$Build\aligned.apk"
if ($LASTEXITCODE -ne 0) { throw "zipalign failed" }

Write-Host "[6/6] apksigner sign APK..."
$KeystoreDir = Join-Path $env:USERPROFILE ".android"
New-Item -ItemType Directory -Force -Path $KeystoreDir | Out-Null
$Keystore = Join-Path $KeystoreDir "spotifymatrix-widget.jks"
if (-not (Test-Path $Keystore)) {
    & (Join-Path $JavaBin "keytool.exe") -genkeypair -v `
        -keystore $Keystore `
        -storepass android -keypass android `
        -alias spotifymatrix `
        -keyalg RSA -keysize 2048 -validity 10000 `
        -dname "CN=SpotifyMatrix Widget, O=Local, C=US"
    if ($LASTEXITCODE -ne 0) { throw "keytool failed" }
}

& (Join-Path $BuildTools "apksigner.bat") sign `
    --ks $Keystore --ks-pass pass:android --key-pass pass:android --ks-key-alias spotifymatrix `
    --out $OutApk "$Build\aligned.apk"
if ($LASTEXITCODE -ne 0) { throw "apksigner sign failed" }

Write-Host "Verifying APK..."
& (Join-Path $BuildTools "apksigner.bat") verify --verbose $OutApk
if ($LASTEXITCODE -ne 0) { throw "apksigner verify failed" }

& (Join-Path $BuildTools "aapt2.exe") dump badging $OutApk | Select-Object -First 8
$info = Get-Item $OutApk
Write-Host "Built APK: $($info.FullName) ($($info.Length) bytes)"

# Emit version.json alongside APK for the in-app 1-tap updater
$manifestText = Get-Content (Join-Path $Root "AndroidManifest.xml") -Raw
$vCode = [int]([regex]::Match($manifestText, 'android:versionCode="(\d+)"').Groups[1].Value)
$vName = [regex]::Match($manifestText, 'android:versionName="([^"]+)"').Groups[1].Value
$verJson = @{ versionCode = $vCode; versionName = $vName } | ConvertTo-Json -Compress
$verPath = Join-Path $Root "version.json"
[System.IO.File]::WriteAllText($verPath, $verJson + "`n", (New-Object System.Text.UTF8Encoding($false)))
Write-Host "Wrote $verPath : $verJson"
