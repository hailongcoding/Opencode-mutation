#Requires -Version 5.1
<#
.SYNOPSIS
    Recover a launcher whose local source edits broke startup or parsing.

.DESCRIPTION
    Self-contained on purpose: it does not dot-source update_lib.ps1 or the
    launcher, because either of those may be the edited file that broke.
    It detects tracked files that differ from .runtime\update\installed.json
    (or manifest.json), downloads the latest GitHub release zip, verifies it
    against SHA256SUMS and the release manifest, saves the user's edited files
    under .runtime\backup\local-modifications\<timestamp>\ (plain backup files,
    not a separate version), restores the tracked tree to the release, and
    updates the installed baseline/manifest.

    If GitHub is unreachable it falls back to .runtime\update\last.zip.
    Exit codes: 0 recovered, 2 nothing to recover, 1 failed.
#>
[CmdletBinding()]
param(
    [string]$Reason = ""
)

$ErrorActionPreference = "Stop"

$script:Root = Split-Path -Parent $PSScriptRoot
$script:Runtime = Join-Path $script:Root ".runtime"
$script:UpdateDir = Join-Path $script:Runtime "update"
$script:BaselinePath = Join-Path $script:UpdateDir "installed.json"
$script:StatePath = Join-Path $script:UpdateDir "state.json"
$script:ManifestPath = Join-Path $script:Root "manifest.json"
$script:BackupBase = Join-Path (Join-Path $script:Runtime "backup") "local-modifications"
$script:DefaultRepo = "hailongcoding/Opencode-mutation"

$script:TextExtensions = @(
    ".md", ".py", ".ps1", ".psm1", ".psd1", ".cmd", ".bat", ".json",
    ".txt", ".yml", ".yaml", ".toml", ".ini", ".cfg", ".xml", ".html",
    ".css", ".js", ".ts", ".csv", ".sh"
)
$script:TextNames = @(
    "VERSION", ".gitignore", ".gitattributes", ".editorconfig",
    "Computer-Use.sh"
)

function Write-Step { param([string]$Message) Write-Host ("  {0}" -f $Message) -ForegroundColor DarkGray }
function Write-Ok { param([string]$Message) Write-Host ("  [ok] {0}" -f $Message) -ForegroundColor Green }
function Write-Warn { param([string]$Message) Write-Host ("  [!!] {0}" -f $Message) -ForegroundColor Yellow }

function Get-TextPath {
    param([string]$RelativePath)
    $leaf = [IO.Path]::GetFileName($RelativePath)
    foreach ($name in $script:TextNames) {
        if ($leaf -ieq $name) { return $true }
    }
    $ext = [IO.Path]::GetExtension($leaf)
    if (-not $ext) { return $false }
    return ($script:TextExtensions -contains $ext.ToLowerInvariant())
}

function Get-NormalizedBytes {
    param([byte[]]$Bytes, [string]$RelativePath)
    if (-not (Get-TextPath $RelativePath)) { return ,$Bytes }
    $offset = 0
    if ($Bytes.Length -ge 3 -and $Bytes[0] -eq 0xEF -and
        $Bytes[1] -eq 0xBB -and $Bytes[2] -eq 0xBF) {
        $offset = 3
    }
    $text = [Text.Encoding]::UTF8.GetString($Bytes, $offset, $Bytes.Length - $offset)
    $text = $text.Replace("`r`n", "`n").Replace("`r", "`n")
    return ,([Text.Encoding]::UTF8.GetBytes($text))
}

function Get-Sha256Hex {
    param([byte[]]$Bytes)
    $sha = [Security.Cryptography.SHA256]::Create()
    try {
        $hash = $sha.ComputeHash($Bytes)
        return (($hash | ForEach-Object { $_.ToString("x2") }) -join "")
    } finally {
        $sha.Dispose()
    }
}

function Get-FileFingerprint {
    param([string]$Path, [string]$RelativePath)
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) { return $null }
    $raw = [IO.File]::ReadAllBytes($Path)
    $bytes = Get-NormalizedBytes -Bytes $raw -RelativePath $RelativePath
    return [pscustomobject]@{
        sha256 = (Get-Sha256Hex $bytes)
        size   = [int64]$bytes.Length
    }
}

function Read-ManifestFile {
    param([string]$Path)
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) { return $null }
    try {
        $obj = (Get-Content -LiteralPath $Path -Raw -Encoding UTF8) | ConvertFrom-Json
    } catch {
        return $null
    }
    if (-not $obj) { return $null }
    if (-not ($obj.PSObject.Properties.Name -contains "files")) { return $null }
    $files = @{}
    foreach ($prop in $obj.files.PSObject.Properties) {
        $key = ([string]$prop.Name).Replace("\", "/")
        $value = $prop.Value
        $sha = ""
        if ($value -is [string]) {
            $sha = [string]$value
        } elseif ($value) {
            $sha = [string]$value.sha256
        }
        if ($sha) { $files[$key] = $sha.ToLowerInvariant() }
    }
    if ($files.Count -eq 0) { return $null }
    $version = ""
    if ($obj.version) { $version = [string]$obj.version }
    $repo = ""
    if ($obj.repo) { $repo = [string]$obj.repo }
    return [pscustomobject]@{
        version = $version
        repo    = $repo
        files   = $files
    }
}

function Get-LocalChanges {
    param([string]$Root, [hashtable]$Files)
    $modified = New-Object System.Collections.Generic.List[string]
    $missing = New-Object System.Collections.Generic.List[string]
    foreach ($rel in ($Files.Keys | Sort-Object)) {
        $p = $rel -replace '\\', '/'
        $full = Join-Path $Root ($p -replace '/', [IO.Path]::DirectorySeparatorChar)
        $fp = Get-FileFingerprint -Path $full -RelativePath $p
        if (-not $fp) {
            $missing.Add($p)
        } elseif ($fp.sha256 -ne $Files[$p]) {
            $modified.Add($p)
        }
    }
    return [pscustomobject]@{
        Modified = @($modified.ToArray())
        Missing  = @($missing.ToArray())
    }
}

function Save-HttpFile {
    param([string]$Url, [string]$Path)
    $parent = Split-Path -Parent $Path
    if ($parent) { New-Item -ItemType Directory -Force -Path $parent | Out-Null }
    $temp = "$Path.part"
    Remove-Item -LiteralPath $temp -Force -ErrorAction SilentlyContinue
    $curl = Get-Command curl.exe -CommandType Application -ErrorAction SilentlyContinue |
        Select-Object -First 1
    if ($curl) {
        $previous = $ErrorActionPreference
        $ErrorActionPreference = "Continue"
        try {
            & $curl.Source -L --fail --retry 3 --silent --show-error -o $temp $Url
            $code = $LASTEXITCODE
        } finally {
            $ErrorActionPreference = $previous
        }
        if ($code -ne 0) {
            Remove-Item -LiteralPath $temp -Force -ErrorAction SilentlyContinue
            throw "Download failed (curl $code): $Url"
        }
    } else {
        try {
            Invoke-WebRequest -Uri $Url -OutFile $temp -UseBasicParsing
        } catch {
            Remove-Item -LiteralPath $temp -Force -ErrorAction SilentlyContinue
            throw "Download failed: $Url ($($_.Exception.Message))"
        }
    }
    if (-not (Test-Path -LiteralPath $temp -PathType Leaf) -or (Get-Item -LiteralPath $temp).Length -eq 0) {
        Remove-Item -LiteralPath $temp -Force -ErrorAction SilentlyContinue
        throw "Download failed: $Url"
    }
    Move-Item -LiteralPath $temp -Destination $Path -Force
}

function Get-LatestReleaseInfo {
    param([string]$Repo)
    try {
        [Net.ServicePointManager]::SecurityProtocol =
            [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
    } catch { }
    $headers = @{
        "User-Agent" = "computer-use-launcher"
        "Accept"     = "application/vnd.github+json"
    }
    $release = Invoke-RestMethod -Uri "https://api.github.com/repos/$Repo/releases/latest" `
        -TimeoutSec 10 -Headers $headers
    $assets = @{}
    foreach ($asset in @($release.assets)) {
        $assets[[string]$asset.name] = [string]$asset.browser_download_url
    }
    return [pscustomobject]@{
        version = (([string]$release.tag_name).Trim() -replace '^[vV]', '')
        assets  = $assets
    }
}

function Expand-ReleaseZip {
    param(
        [string]$Zip,
        [string]$Staging,
        [string]$ExpectedVersion
    )
    if (Test-Path -LiteralPath $Staging) {
        Remove-Item -LiteralPath $Staging -Recurse -Force
    }
    New-Item -ItemType Directory -Force -Path $Staging | Out-Null
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    [IO.Compression.ZipFile]::ExtractToDirectory(
        (Resolve-Path -LiteralPath $Zip).Path,
        (Resolve-Path -LiteralPath $Staging).Path
    )
    $manifest = Read-ManifestFile (Join-Path $Staging "manifest.json")
    if (-not $manifest) { throw "The release has no readable manifest.json." }
    $version = (([string]$manifest.version).Trim() -replace '^[vV]', '')
    if ($ExpectedVersion -and ($version -ne $ExpectedVersion)) {
        throw "The release manifest says v$version, not v$ExpectedVersion."
    }
    foreach ($key in $manifest.files.Keys) {
        $staged = Join-Path $Staging ($key -replace '/', [IO.Path]::DirectorySeparatorChar)
        $fp = Get-FileFingerprint -Path $staged -RelativePath $key
        if (-not $fp -or $fp.sha256 -ne $manifest.files[$key]) {
            throw "The release file $key does not match its manifest."
        }
    }
    return $manifest
}

$baseline = Read-ManifestFile $script:BaselinePath
if (-not $baseline) { $baseline = Read-ManifestFile $script:ManifestPath }
if (-not $baseline) {
    Write-Warn "No manifest or local baseline found; cannot detect local modifications."
    exit 2
}

$changes = Get-LocalChanges -Root $script:Root -Files $baseline.files
$modifiedCount = @($changes.Modified).Count
$missingCount = @($changes.Missing).Count
if ($modifiedCount -eq 0 -and $missingCount -eq 0) {
    Write-Step "No local source modifications detected; nothing to recover."
    exit 2
}

Write-Warn "Local source modifications detected ($modifiedCount modified, $missingCount missing)."
if ($Reason) { Write-Step "Startup error: $Reason" }

$repo = $script:DefaultRepo
if ($baseline.repo) { $repo = $baseline.repo }
$staging = Join-Path $script:UpdateDir "recovery-staging"
$zipPath = Join-Path $script:UpdateDir "recovery.zip"
$sumsPath = Join-Path $script:UpdateDir "SHA256SUMS.recovery"
$exitCode = 1

try {
    New-Item -ItemType Directory -Force -Path $script:UpdateDir | Out-Null
    $stagedManifest = $null
    $manifestJson = ""
    $releaseVersion = ""
    $sourceLabel = ""

    try {
        $release = Get-LatestReleaseInfo -Repo $repo
        $zipName = "computer-use-$($release.version).zip"
        if (-not $release.assets.ContainsKey($zipName)) {
            throw "Latest release has no $zipName asset."
        }
        Write-Step "Downloading $zipName from GitHub..."
        Save-HttpFile -Url $release.assets[$zipName] -Path $zipPath
        if ($release.assets.ContainsKey("SHA256SUMS")) {
            Save-HttpFile -Url $release.assets["SHA256SUMS"] -Path $sumsPath
            $line = Get-Content -LiteralPath $sumsPath -ErrorAction SilentlyContinue |
                Where-Object { $_ -match [regex]::Escape($zipName) } |
                Select-Object -First 1
            if ($line) {
                $expected = (($line.Trim() -split '\s+')[0]).ToLowerInvariant()
                $actual = (Get-FileHash -LiteralPath $zipPath -Algorithm SHA256).Hash.ToLowerInvariant()
                if ($actual -ne $expected) {
                    throw "Release v$($release.version) checksum mismatch."
                }
                Write-Step "Checksum ok."
            }
        }
        $stagedManifest = Expand-ReleaseZip -Zip $zipPath -Staging $staging -ExpectedVersion $release.version
        $manifestJson = Get-Content -LiteralPath (Join-Path $staging "manifest.json") -Raw -Encoding UTF8
        $releaseVersion = $release.version
        $sourceLabel = "GitHub release"
    } catch {
        Write-Warn "Latest GitHub release unavailable: $($_.Exception.Message)"
        $cached = Join-Path $script:UpdateDir "last.zip"
        if (-not (Test-Path -LiteralPath $cached -PathType Leaf)) {
            throw "No cached release zip (.runtime\update\last.zip) is available either."
        }
        Write-Step "Using the cached last release zip..."
        $stagedManifest = Expand-ReleaseZip -Zip $cached -Staging $staging -ExpectedVersion ""
        $manifestJson = Get-Content -LiteralPath (Join-Path $staging "manifest.json") -Raw -Encoding UTF8
        $releaseVersion = (([string]$stagedManifest.version).Trim() -replace '^[vV]', '')
        $sourceLabel = "cached last release"
    }

    # Back up the user's edited files before changing the tracked tree.
    $backupPath = ""
    if ($modifiedCount -gt 0) {
        $stamp = [DateTime]::UtcNow.ToString("yyyyMMdd-HHmmss")
        $backupPath = Join-Path $script:BackupBase $stamp
        $suffix = 1
        while (Test-Path -LiteralPath $backupPath) {
            $backupPath = Join-Path $script:BackupBase ("$stamp-" + $suffix)
            $suffix++
        }
        New-Item -ItemType Directory -Force -Path $backupPath | Out-Null
        foreach ($rel in @($changes.Modified)) {
            $p = ([string]$rel) -replace '\\', '/'
            $src = Join-Path $script:Root ($p -replace '/', [IO.Path]::DirectorySeparatorChar)
            $dst = Join-Path $backupPath ($p -replace '/', [IO.Path]::DirectorySeparatorChar)
            $parent = Split-Path -Parent $dst
            if ($parent) { New-Item -ItemType Directory -Force -Path $parent | Out-Null }
            Copy-Item -LiteralPath $src -Destination $dst -Force
        }
        Write-Ok "Saved $modifiedCount modified file(s) to $backupPath"
    }

    # Restore the exact tracked tree of the verified release.
    $restored = 0
    $removed = 0
    foreach ($key in ($stagedManifest.files.Keys | Sort-Object)) {
        $p = $key -replace '\\', '/'
        $src = Join-Path $staging ($p -replace '/', [IO.Path]::DirectorySeparatorChar)
        $dst = Join-Path $script:Root ($p -replace '/', [IO.Path]::DirectorySeparatorChar)
        $local = Get-FileFingerprint -Path $dst -RelativePath $p
        if ($local -and $local.sha256 -eq $stagedManifest.files[$p]) { continue }
        $parent = Split-Path -Parent $dst
        if ($parent) { New-Item -ItemType Directory -Force -Path $parent | Out-Null }
        Copy-Item -LiteralPath $src -Destination $dst -Force
        $restored++
    }
    foreach ($rel in ($baseline.files.Keys | Sort-Object)) {
        $p = $rel -replace '\\', '/'
        if ($stagedManifest.files.ContainsKey($p)) { continue }
        $dst = Join-Path $script:Root ($p -replace '/', [IO.Path]::DirectorySeparatorChar)
        if (Test-Path -LiteralPath $dst -PathType Leaf) {
            Remove-Item -LiteralPath $dst -Force -ErrorAction Stop
            $removed++
        }
    }

    # Keep future launches tracking the restored working release.
    [IO.File]::WriteAllText(
        $script:ManifestPath, $manifestJson,
        (New-Object Text.UTF8Encoding($false))
    )
    [IO.File]::WriteAllText(
        $script:BaselinePath, $manifestJson,
        (New-Object Text.UTF8Encoding($false))
    )
    $recoveredAt = [DateTime]::UtcNow.ToString("yyyy-MM-ddTHH:mm:ssZ")
    $state = [ordered]@{
        version        = $releaseVersion
        installedAt    = $recoveredAt
        source         = "recovery"
        recoveredAt    = $recoveredAt
        recoveryBackup = $backupPath
        restored       = $restored
        removed        = $removed
    }
    [IO.File]::WriteAllText(
        $script:StatePath,
        (($state | ConvertTo-Json -Depth 4) + "`n"),
        (New-Object Text.UTF8Encoding($false))
    )

    Write-Ok "Restored $sourceLabel v$releaseVersion ($restored file(s) restored, $removed removed)."
    if ($backupPath) {
        Write-Step "Your modified files were saved to $backupPath (plain backup, not a separate version)."
    }
    $exitCode = 0
} catch {
    Write-Warn "Recovery failed: $($_.Exception.Message)"
    $exitCode = 1
} finally {
    Remove-Item -LiteralPath $zipPath, $sumsPath -Force -ErrorAction SilentlyContinue
    if ($staging -and (Test-Path -LiteralPath $staging)) {
        Remove-Item -LiteralPath $staging -Recurse -Force -ErrorAction SilentlyContinue
    }
}

exit $exitCode
