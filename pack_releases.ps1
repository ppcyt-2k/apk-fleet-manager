param(
    [string]$SourceDir = "",

    [string]$OutDir = ".\dist"
)

$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.IO.Compression
Add-Type -AssemblyName System.IO.Compression.FileSystem

if (-not [string]::IsNullOrWhiteSpace($SourceDir)) {
    $SourceDir = $SourceDir.Trim().Trim('"', "'").Trim()
} else {
    try {
        Add-Type -AssemblyName System.Windows.Forms
        $dialog = New-Object System.Windows.Forms.FolderBrowserDialog
        $dialog.Description = 'Select the parent folder containing branch subfolders with .apk files'
        $dialog.ShowNewFolderButton = $false
        if ($dialog.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK) {
            $SourceDir = $dialog.SelectedPath
        }
    } catch {
        # WinForms dialog unavailable in non-interactive/headless session
    }

    if ([string]::IsNullOrWhiteSpace($SourceDir)) {
        $entered = Read-Host 'Enter source folder path'
        if (-not [string]::IsNullOrWhiteSpace($entered)) {
            $SourceDir = $entered.Trim().Trim('"', "'").Trim()
        }
    }

    if ([string]::IsNullOrWhiteSpace($SourceDir)) {
        Write-Host "No folder selected. Exiting."
        exit 0
    }
}

function Get-NaturalSortKey {
    param([string]$Text)
    $parts = [regex]::Split($Text, '(\d+)')
    $keyParts = foreach ($p in $parts) {
        if ($p -match '^\d+$') {
            $p.PadLeft(12, '0')
        } else {
            $p.ToLowerInvariant()
        }
    }
    return ($keyParts -join '')
}

function ConvertTo-SafeBranchId {
    param(
        [string]$Name,
        [System.Collections.Generic.HashSet[string]]$UsedIds
    )
    $normalized = $Name.Normalize([System.Text.NormalizationForm]::FormD)
    $sb = New-Object System.Text.StringBuilder
    foreach ($ch in $normalized.ToCharArray()) {
        $cat = [System.Globalization.CharUnicodeInfo]::GetUnicodeCategory($ch)
        if ($cat -ne [System.Globalization.UnicodeCategory]::NonSpacingMark) {
            [void]$sb.Append($ch)
        }
    }
    $ascii = $sb.ToString() -replace '[^\x00-\x7F]', '-'
    $safe = ($ascii -replace '[^A-Za-z0-9._-]+', '-') -replace '-{2,}', '-'
    $safe = $safe.Trim('-', '.')
    if ([string]::IsNullOrWhiteSpace($safe)) {
        $safe = 'branch'
    }

    $candidate = $safe
    $suffix = 2
    while ($UsedIds.Contains($candidate)) {
        $candidate = "$safe-$suffix"
        $suffix++
    }
    [void]$UsedIds.Add($candidate)
    return $candidate
}

if (-not (Test-Path -LiteralPath $SourceDir -PathType Container)) {
    throw "SourceDir not found: $SourceDir"
}

$subDirs = Get-ChildItem -LiteralPath $SourceDir -Directory | Sort-Object { Get-NaturalSortKey $_.Name }
if ($subDirs.Count -eq 0) {
    throw "No subfolders found inside: $SourceDir"
}

if (-not (Test-Path -LiteralPath $OutDir)) {
    New-Item -ItemType Directory -Force -Path $OutDir | Out-Null
}
$resolvedOut = (Resolve-Path -LiteralPath $OutDir).Path

$usedIds = New-Object 'System.Collections.Generic.HashSet[string]'
$branchLines = New-Object 'System.Collections.Generic.List[string]'
$checksumLines = New-Object 'System.Collections.Generic.List[string]'
$utf8NoBom = New-Object System.Text.UTF8Encoding($false)

Write-Host "Packing subfolders from: $SourceDir"
Write-Host "Output directory:        $resolvedOut`n"

foreach ($dir in $subDirs) {
    $apks = Get-ChildItem -LiteralPath $dir.FullName -File -Filter '*.apk' | Sort-Object { Get-NaturalSortKey $_.Name }
    if ($apks.Count -eq 0) {
        Write-Warning "Skipping empty folder (no .apk files): $($dir.Name)"
        continue
    }

    $branchId = ConvertTo-SafeBranchId -Name $dir.Name -UsedIds $usedIds
    $zipName = "$branchId.zip"
    $zipPath = Join-Path $resolvedOut $zipName
    if (Test-Path -LiteralPath $zipPath) {
        Remove-Item -LiteralPath $zipPath -Force
    }

    $slotEntries = New-Object 'System.Collections.Generic.List[object]'
    $slotId = 1
    foreach ($apk in $apks) {
        $apkHash = (Get-FileHash -LiteralPath $apk.FullName -Algorithm SHA256).Hash.ToLowerInvariant()
        $slotEntries.Add([PSCustomObject]@{
            id     = $slotId
            file   = $apk.Name
            size   = $apk.Length
            sha256 = $apkHash
        })
        $slotId++
    }

    $manifestObj = [PSCustomObject]@{
        branch       = $branchId
        label        = $dir.Name
        generated_at = (Get-Date).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ')
        slots        = $slotEntries
    }
    $manifestJson = ($manifestObj | ConvertTo-Json -Depth 4) -replace "`r`n", "`n"
    $tmpManifest = Join-Path ([System.IO.Path]::GetTempPath()) ("manifest_" + [guid]::NewGuid().ToString('N') + ".json")

    try {
        [System.IO.File]::WriteAllText($tmpManifest, $manifestJson + "`n", $utf8NoBom)

        $zip = [System.IO.Compression.ZipFile]::Open($zipPath, [System.IO.Compression.ZipArchiveMode]::Create)
        try {
            foreach ($apk in $apks) {
                [System.IO.Compression.ZipFileExtensions]::CreateEntryFromFile($zip, $apk.FullName, $apk.Name, [System.IO.Compression.CompressionLevel]::Optimal) | Out-Null
            }
            [System.IO.Compression.ZipFileExtensions]::CreateEntryFromFile($zip, $tmpManifest, 'manifest.json', [System.IO.Compression.CompressionLevel]::Optimal) | Out-Null
        } finally {
            $zip.Dispose()
        }
    } finally {
        if (Test-Path -LiteralPath $tmpManifest) {
            Remove-Item -LiteralPath $tmpManifest -Force
        }
    }

    $zipHash = (Get-FileHash -LiteralPath $zipPath -Algorithm SHA256).Hash.ToLowerInvariant()
    $zipSizeMB = [Math]::Round((Get-Item -LiteralPath $zipPath).Length / 1MB, 2)

    $checksumLines.Add("$zipHash  $zipName")
    $branchLines.Add("$branchId=$($dir.Name)")

    Write-Host ("OK  {0,-32} -> {1} ({2} APK(s), {3} MB)" -f $dir.Name, $zipName, $apks.Count, $zipSizeMB)
}

if ($branchLines.Count -eq 0) {
    throw "No branches were packed because no subfolder contained .apk files."
}

$branchesOutPath = Join-Path $resolvedOut 'branches.data'
$checksumsOutPath = Join-Path $resolvedOut 'checksums.sha256'

[System.IO.File]::WriteAllText($branchesOutPath, ($branchLines -join "`n") + "`n", $utf8NoBom)
[System.IO.File]::WriteAllText($checksumsOutPath, ($checksumLines -join "`n") + "`n", $utf8NoBom)

Write-Host "`nDone! Generated $($branchLines.Count) release package(s)."
Write-Host "Next steps:"
Write-Host "  1. Upload all *.zip and checksums.sha256 from '$resolvedOut' to your GitHub Release (e.g. tag 'base-release')."
Write-Host "  2. Copy '$branchesOutPath' to your repo root and push to GitHub 'main'."
