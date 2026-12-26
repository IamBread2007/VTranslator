param(
    [string]$Repo = "IamBread2007/VTranslator",
    [switch]$Force,
    [string]$LocalZip = "",
    [string]$LocalChecksums = ""
)

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path

function Resolve-DistDir {
    param([string]$BaseDir)
    $nested = Join-Path $BaseDir "dist"
    if (Test-Path (Join-Path $nested "manifest.json")) {
        return $nested
    }
    if (Test-Path (Join-Path $BaseDir "manifest.json")) {
        return $BaseDir
    }
    return $nested
}

function Parse-VersionParts {
    param([string]$Raw)
    if ([string]::IsNullOrWhiteSpace($Raw)) {
        return @(0, 0, 0)
    }
    $clean = ($Raw.Trim() -replace '^[vV]', '')
    $match = [regex]::Match($clean, '^\d+(?:\.\d+)*')
    if (-not $match.Success) {
        return @(0, 0, 0)
    }
    return @($match.Value.Split('.') | ForEach-Object { [int]$_ })
}

function Compare-VersionStrings {
    param([string]$Left, [string]$Right)
    $a = Parse-VersionParts $Left
    $b = Parse-VersionParts $Right
    $len = [Math]::Max($a.Count, $b.Count)
    for ($i = 0; $i -lt $len; $i++) {
        $va = if ($i -lt $a.Count) { $a[$i] } else { 0 }
        $vb = if ($i -lt $b.Count) { $b[$i] } else { 0 }
        if ($va -lt $vb) { return -1 }
        if ($va -gt $vb) { return 1 }
    }
    return 0
}

function Read-ManifestVersion {
    param([string]$DistDir)
    $manifestPath = Join-Path $DistDir "manifest.json"
    if (-not (Test-Path $manifestPath)) {
        return ""
    }
    $manifest = Get-Content -Path $manifestPath -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($manifest -and $manifest.version) {
        return ([string]$manifest.version).Trim()
    }
    return ""
}

function Get-FileSha256Hex {
    param([string]$FilePath)
    # Dùng trực tiếp .NET SHA256 thay cho Get-FileHash để không phụ thuộc PSModulePath giữa PS 5.1 và PS 7.
    $sha = [System.Security.Cryptography.SHA256]::Create()
    $stream = [System.IO.File]::OpenRead($FilePath)
    try {
        $bytes = $sha.ComputeHash($stream)
    }
    finally {
        $stream.Dispose()
        $sha.Dispose()
    }
    return ([System.BitConverter]::ToString($bytes) -replace '-', '').ToLowerInvariant()
}

function New-GitHubClient {
    # Dùng trực tiếp .NET WebClient thay cho Invoke-WebRequest để tránh lỗi IE parsing của PS 5.1.
    $client = New-Object System.Net.WebClient
    $client.Encoding = [System.Text.Encoding]::UTF8
    $client.Headers.Add("User-Agent", "MangaTranslator-Extension-Updater")
    $client.Headers.Add("Accept", "application/vnd.github+json")
    return $client
}

function Verify-ZipChecksum {
    param([string]$ZipPath, [string]$ChecksumsPath, [string]$AssetName)
    if (-not (Test-Path $ChecksumsPath)) {
        return
    }
    $lines = Get-Content -Path $ChecksumsPath -Encoding UTF8
    $expected = $null
    foreach ($line in $lines) {
        $m = [regex]::Match($line.Trim(), '^([0-9a-fA-F]{64})\s+\*?(.+)$')
        if ($m.Success -and $m.Groups[2].Value.Trim() -eq $AssetName) {
            $expected = $m.Groups[1].Value.ToLowerInvariant()
            break
        }
    }
    if (-not $expected) {
        throw "Không tìm thấy mã SHA-256 cho $AssetName trong SHA256SUMS.txt."
    }
    $actual = Get-FileSha256Hex $ZipPath
    if ($actual -ne $expected) {
        throw "Sai mã kiểm tra SHA-256! Bản tải về có thể bị hỏng (expected $expected, got $actual)."
    }
}

function Find-ExtractedDist {
    param([string]$ExtractRoot)
    $directDist = Join-Path $ExtractRoot "dist"
    if (Test-Path (Join-Path $directDist "manifest.json")) {
        return @{ Dist = $directDist; Root = $ExtractRoot }
    }
    if (Test-Path (Join-Path $ExtractRoot "manifest.json")) {
        return @{ Dist = $ExtractRoot; Root = $ExtractRoot }
    }
    $children = @(Get-ChildItem -Path $ExtractRoot -Directory)
    if ($children.Count -eq 1) {
        $sub = $children[0].FullName
        $subDist = Join-Path $sub "dist"
        if (Test-Path (Join-Path $subDist "manifest.json")) {
            return @{ Dist = $subDist; Root = $sub }
        }
        if (Test-Path (Join-Path $sub "manifest.json")) {
            return @{ Dist = $sub; Root = $sub }
        }
    }
    throw "Gói tải về không chứa thư mục dist\manifest.json hợp lệ."
}

function Validate-DistFolder {
    param([string]$DistDir)
    $required = @(
        "manifest.json",
        "content.js",
        "background.js",
        "options.js",
        "options.html",
        "options.css",
        "layout.wasm"
    )
    foreach ($rel in $required) {
        if (-not (Test-Path (Join-Path $DistDir $rel))) {
            throw "Gói bản mới bị thiếu file bắt buộc: $rel"
        }
    }
}

function Swap-DistDirectory {
    param([string]$TargetDist, [string]$SourceDist)
    $parent = Split-Path -Parent $TargetDist
    if (-not (Test-Path $parent)) {
        New-Item -ItemType Directory -Path $parent -Force | Out-Null
    }
    $backup = "$TargetDist.bak"
    $staging = "$TargetDist.new"
    if (Test-Path $staging) { Remove-Item -Path $staging -Recurse -Force }
    if (Test-Path $backup) { Remove-Item -Path $backup -Recurse -Force }

    Copy-Item -Path $SourceDist -Destination $staging -Recurse -Force
    $hadOld = Test-Path $TargetDist
    try {
        if ($hadOld) {
            Move-Item -Path $TargetDist -Destination $backup -Force
        }
        Move-Item -Path $staging -Destination $TargetDist -Force
    }
    catch {
        # Khôi phục lại bản cũ nếu quá trình ghi đè bị gián đoạn.
        if ((Test-Path $backup) -and -not (Test-Path $TargetDist)) {
            Move-Item -Path $backup -Destination $TargetDist -Force
        }
        if (Test-Path $staging) {
            Remove-Item -Path $staging -Recurse -Force
        }
        throw
    }
    if (Test-Path $backup) {
        Remove-Item -Path $backup -Recurse -Force
    }
}

function Refresh-HelperFiles {
    param([string]$ExtractedRoot, [string]$InstallRoot)
    foreach ($helper in @("update-extension.ps1", "update-extension.bat", "README-CAI-DAT.txt")) {
        $src = Join-Path $ExtractedRoot $helper
        $dst = Join-Path $InstallRoot $helper
        if ((Test-Path $src) -and ($src -ne $dst)) {
            Copy-Item -Path $src -Destination $dst -Force
        }
    }
}

$targetDist = Resolve-DistDir $ScriptDir
$currentVersion = Read-ManifestVersion $targetDist
$tempDir = Join-Path $env:TEMP ("MangaTranslator-Update-" + [guid]::NewGuid().ToString("N"))

try {
    New-Item -ItemType Directory -Path $tempDir -Force | Out-Null

    if ($LocalZip) {
        if (-not (Test-Path $LocalZip)) {
            throw "Không tìm thấy file ZIP: $LocalZip"
        }
        $zipPath = (Resolve-Path $LocalZip).Path
        $assetName = Split-Path -Leaf $zipPath
        $verMatch = [regex]::Match($assetName, 'v(\d+(?:\.\d+)*)\.zip$', 'IgnoreCase')
        $remoteVersion = if ($verMatch.Success) { $verMatch.Groups[1].Value } else { "" }
        if ($LocalChecksums) {
            Write-Host "Đang kiểm tra SHA-256..."
            Verify-ZipChecksum -ZipPath $zipPath -ChecksumsPath $LocalChecksums -AssetName $assetName
        }
    }
    else {
        Write-Host "Đang kiểm tra phiên bản mới nhất từ GitHub ($Repo)..."
        $apiUrl = "https://api.github.com/repos/$Repo/releases/latest"
        $client = New-GitHubClient
        try {
            $release = ($client.DownloadString($apiUrl)) | ConvertFrom-Json
            $zipAsset = $release.assets | Where-Object { $_.name -match '^manga-translator-extension-v.+\.zip$' } | Select-Object -First 1
            if (-not $zipAsset) {
                throw "Bản phát hành $($release.tag_name) trên GitHub chưa có file manga-translator-extension-v*.zip."
            }
            $assetName = [string]$zipAsset.name
            $verMatch = [regex]::Match($assetName, '^manga-translator-extension-v(.+)\.zip$', 'IgnoreCase')
            $remoteVersion = if ($verMatch.Success) {
                $verMatch.Groups[1].Value
            } else {
                ([string]$release.tag_name) -replace '^[vV]', ''
            }

            if ($currentVersion -and (-not $Force) -and ((Compare-VersionStrings $remoteVersion $currentVersion) -le 0)) {
                Write-Host "[OK] Bạn đang dùng phiên bản mới nhất (v$currentVersion)." -ForegroundColor Green
                exit 0
            }

            Write-Host "Tìm thấy phiên bản mới: v$remoteVersion (hiện tại: $(if ($currentVersion) { 'v' + $currentVersion } else { 'chưa cài' }))."
            # Bỏ header Accept JSON trước khi tải file nhị phân để tránh CDN từ chối.
            $client.Headers.Remove("Accept")
            $zipPath = Join-Path $tempDir $assetName
            Write-Host "Đang tải $assetName..."
            $client.DownloadFile([string]$zipAsset.browser_download_url, $zipPath)

            $sumAsset = $release.assets | Where-Object { $_.name -eq "SHA256SUMS.txt" } | Select-Object -First 1
            if ($sumAsset) {
                $sumPath = Join-Path $tempDir "SHA256SUMS.txt"
                Write-Host "Đang xác thực SHA-256..."
                $client.DownloadFile([string]$sumAsset.browser_download_url, $sumPath)
                Verify-ZipChecksum -ZipPath $zipPath -ChecksumsPath $sumPath -AssetName $assetName
            }
        }
        finally {
            $client.Dispose()
        }
    }

    $extractDir = Join-Path $tempDir "extracted"
    Write-Host "Đang giải nén và kiểm tra toàn vẹn..."
    # Dùng trực tiếp ZipFile::ExtractToDirectory (2 tham số) thay cho Expand-Archive
    # để tránh lỗi xung đột module Microsoft.PowerShell.Archive giữa PS 5.1 và PS 7.
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    [System.IO.Compression.ZipFile]::ExtractToDirectory($zipPath, $extractDir)
    $found = Find-ExtractedDist $extractDir
    Validate-DistFolder $found.Dist

    $newVersion = Read-ManifestVersion $found.Dist
    if (-not $newVersion) { $newVersion = $remoteVersion }

    if ($currentVersion -and (-not $Force) -and ((Compare-VersionStrings $newVersion $currentVersion) -le 0)) {
        Write-Host "[OK] Bạn đang dùng phiên bản mới nhất (v$currentVersion)." -ForegroundColor Green
        exit 0
    }

    Write-Host "Đang cập nhật thư mục dist..."
    Swap-DistDirectory -TargetDist $targetDist -SourceDist $found.Dist
    if ($targetDist -ne $ScriptDir) {
        Refresh-HelperFiles -ExtractedRoot $found.Root -InstallRoot $ScriptDir
    }

    Write-Host ""
    Write-Host "[OK] Đã cập nhật Manga Translator: $(if ($currentVersion) { 'v' + $currentVersion + ' -> ' } else { '' })v$newVersion" -ForegroundColor Green
    Write-Host "Bước cuối trong Chrome:"
    Write-Host "  1. Mở chrome://extensions"
    Write-Host "  2. Bấm nút Reload (biểu tượng vòng tròn) của Manga Translator"
    Write-Host "  3. Bấm F5 để tải lại các tab truyện đang mở"
}
finally {
    if (Test-Path $tempDir) {
        Remove-Item -Path $tempDir -Recurse -Force -ErrorAction SilentlyContinue
    }
}
