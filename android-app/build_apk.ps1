$ErrorActionPreference = 'Stop'

$appDir = $PSScriptRoot
$rootDir = Split-Path -Parent $appDir
$sdk = 'E:\AndroidSDK'
$bt = "$sdk\build-tools\36.0.0"
$androidJar = "$sdk\platforms\android-34\android.jar"
$jbrHome = 'E:\Android Studio\jbr'
$jbrBin = "$jbrHome\bin"

$env:JAVA_HOME = $jbrHome
$env:PATH = "$jbrBin;$env:PATH"

$assetsDir = Join-Path $appDir 'assets'
$buildDir = Join-Path $appDir 'build'
$genDir = Join-Path $buildDir 'gen'
$objDir = Join-Path $buildDir 'obj'
$dexDir = Join-Path $buildDir 'dex'
$resBuildDir = Join-Path $buildDir 'res'
$keystoreDir = Join-Path $appDir 'keystore'
$keystorePath = Join-Path $keystoreDir 'ugphone-setup.jks'

New-Item -ItemType Directory -Force -Path $assetsDir, $keystoreDir | Out-Null
Copy-Item -LiteralPath (Join-Path $rootDir 'openUI.html') -Destination (Join-Path $assetsDir 'openUI.html') -Force

if (Test-Path $buildDir) {
    Remove-Item -Recurse -Force $buildDir
}
New-Item -ItemType Directory -Force -Path $genDir, $objDir, $dexDir, $resBuildDir | Out-Null

Write-Host "[1/6] Compiling resources with aapt2..."
& "$bt\aapt2.exe" compile --dir (Join-Path $appDir 'res') -o (Join-Path $resBuildDir 'compiled.zip')
if ($LASTEXITCODE -ne 0) { throw "aapt2 compile failed" }

Write-Host "[2/6] Linking APK & generating R.java..."
$unalignedApk = Join-Path $buildDir 'unaligned.apk'
& "$bt\aapt2.exe" link -I $androidJar --manifest (Join-Path $appDir 'AndroidManifest.xml') -A $assetsDir --java $genDir -o $unalignedApk (Join-Path $resBuildDir 'compiled.zip')
if ($LASTEXITCODE -ne 0) { throw "aapt2 link failed" }

Write-Host "[3/6] Compiling Java sources..."
$javaFiles = @(Get-ChildItem -Path $genDir, (Join-Path $appDir 'src') -Filter '*.java' -Recurse | ForEach-Object { $_.FullName })
& "$jbrBin\javac.exe" -encoding UTF-8 -source 1.8 -target 1.8 -Xlint:-options -classpath $androidJar -d $objDir $javaFiles
if ($LASTEXITCODE -ne 0) { throw "javac failed" }

Write-Host "[4/6] Converting .class files to DEX with d8..."
$classFiles = @(Get-ChildItem -Path $objDir -Filter '*.class' -Recurse | ForEach-Object { $_.FullName })
& "$bt\d8.bat" --min-api 24 --lib $androidJar --output $dexDir $classFiles
if ($LASTEXITCODE -ne 0) { throw "d8 failed" }

Write-Host "[5/6] Packaging classes.dex & aligning APK..."
Add-Type -AssemblyName System.IO.Compression
Add-Type -AssemblyName System.IO.Compression.FileSystem
$zip = [System.IO.Compression.ZipFile]::Open($unalignedApk, [System.IO.Compression.ZipArchiveMode]::Update)
try {
    [System.IO.Compression.ZipFileExtensions]::CreateEntryFromFile($zip, (Join-Path $dexDir 'classes.dex'), 'classes.dex', [System.IO.Compression.CompressionLevel]::Optimal) | Out-Null
} finally {
    $zip.Dispose()
}

$alignedApk = Join-Path $buildDir 'aligned.apk'
& "$bt\zipalign.exe" -f -p 4 $unalignedApk $alignedApk
if ($LASTEXITCODE -ne 0) { throw "zipalign failed" }

Write-Host "[6/6] Signing APK..."
if (-not (Test-Path $keystorePath)) {
    & "$jbrBin\keytool.exe" -genkeypair -v -keystore $keystorePath -alias ugphone -keyalg RSA -keysize 2048 -validity 10000 -storepass ugphone123 -keypass ugphone123 -dname "CN=Ho Tro Setup Ugphone, O=UgPhone Setup, C=VN"
    if ($LASTEXITCODE -ne 0) { throw "keytool failed" }
}

$finalApk = Join-Path $buildDir 'HoTroSetupUgphone.apk'
& "$bt\apksigner.bat" sign --ks $keystorePath --ks-key-alias ugphone --ks-pass pass:ugphone123 --key-pass pass:ugphone123 --out $finalApk $alignedApk
if ($LASTEXITCODE -ne 0) { throw "apksigner sign failed" }

& "$bt\apksigner.bat" verify --print-certs $finalApk
if ($LASTEXITCODE -ne 0) { throw "apksigner verify failed" }

$sizeKB = [Math]::Round((Get-Item $finalApk).Length / 1KB, 1)
Write-Host "`nBUILD SUCCESS: $finalApk ($sizeKB KB)"
