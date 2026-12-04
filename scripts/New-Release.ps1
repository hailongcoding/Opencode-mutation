#Requires -Version 5.1
<#
.SYNOPSIS
    Build and optionally publish a launcher release.

.DESCRIPTION
    Writes VERSION and manifest.json, builds dist\computer-use-<version>.zip
    plus SHA256SUMS, and can commit, tag and publish the release with gh.

    The release zip is flat: Computer-Use.cmd, README.md, VERSION,
    manifest.json and scripts\ live at the archive root. The launcher's
    non-git updater downloads this asset, verifies it, and applies only files
    whose local fingerprints still match the installed manifest.

.PARAMETER Version
    Version to release, for example 1.1.0. Defaults to the current VERSION file.

.PARAMETER Repo
    GitHub repository slug stored in the manifest (owner/name).

.PARAMETER Root
    Repository root. Defaults to the folder above scripts\.

.PARAMETER OutputDir
    Where the zip and SHA256SUMS are written. Defaults to <root>\dist.

.PARAMETER Notes
    Release notes passed to gh release create.

.PARAMETER Commit
    Commit VERSION + manifest.json and create the v<version> tag.

.PARAMETER Publish
    With -Commit, push main and the tag, then create the GitHub release and
    upload the zip and checksums. Requires gh and an authenticated session.

.PARAMETER Force
    Skip the clean-working-tree check. Use with care.

.EXAMPLE
    .\scripts\New-Release.ps1 -Version 1.1.0

.EXAMPLE
    .\scripts\New-Release.ps1 -Version 1.1.0 -Commit -Publish -Notes "Faster explore"
#>
[CmdletBinding()]
param(
    [string]$Version = "",
    [string]$Repo = "hailongcoding/Opencode-mutation",
    [string]$Root = "",
    [string]$OutputDir = "",
    [string]$Notes = "",
    [switch]$Commit,
    [switch]$Publish,
    [switch]$Force
)

$ErrorActionPreference = "Stop"
. (Join-Path $PSScriptRoot "update_lib.ps1")

function Write-Warn {
    param([string]$Message)
    Write-Host ("  [!!] {0}" -f $Message) -ForegroundColor Yellow
}

if (-not $Root) { $Root = Split-Path -Parent $PSScriptRoot }
$Root = (Resolve-Path -LiteralPath $Root).Path
if (-not $OutputDir) { $OutputDir = Join-Path $Root "dist" }

$versionFile = Join-Path $Root "VERSION"
if (-not $Version -and (Test-Path -LiteralPath $versionFile)) {
    $Version = (Get-Content -LiteralPath $versionFile -Raw).Trim()
}
if (-not $Version) { throw "Provide -Version or create VERSION." }
$Version = Format-UpdateVersion $Version
if (-not $Version) { throw "Invalid version." }

$isGit = Test-Path -LiteralPath (Join-Path $Root ".git")
if (($Commit -or $Publish) -and -not $isGit) {
    throw "-Commit/-Publish need a git checkout."
}
if ($Publish -and -not $Commit) {
    throw "-Publish also needs -Commit (or create the tag yourself)."
}
if ($Commit -or $Publish) {
    $git = Get-Command git -CommandType Application -ErrorAction SilentlyContinue |
        Select-Object -First 1
    if (-not $git) { throw "git is not installed." }
}
if ($isGit -and ($Commit -or $Publish) -and -not $Force) {
    $previous = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        $dirty = @(& $git.Source -C $Root status --porcelain 2>$null)
        $code = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $previous
    }
    if ($code -ne 0) { throw "git status failed in $Root." }
    if ($dirty.Count -gt 0) {
        throw "Working tree is dirty. Commit your changes first, or pass -Force."
    }
}

[IO.File]::WriteAllText(
    $versionFile,
    "$Version`n",
    (New-Object Text.UTF8Encoding($false))
)

$bundle = New-ReleaseBundle -Root $Root -Version $Version -Repo $Repo -OutputDir $OutputDir
Write-Host ("  version:  v{0}" -f $bundle.Version)
Write-Host ("  files:    {0}" -f $bundle.FileCount)
Write-Host ("  manifest: {0}" -f $bundle.Manifest)
Write-Host ("  zip:      {0}" -f $bundle.Zip)
Write-Host ("  sha256:   {0}" -f $bundle.Sha256)

if (-not $Commit) {
    Write-Host ""
    Write-Host "  Next:"
    Write-Host "    git add VERSION manifest.json"
    Write-Host ("    git commit -m `"Release v{0}`"" -f $Version)
    Write-Host ("    git tag v{0}" -f $Version)
    Write-Host "    git push origin main"
    Write-Host ("    git push origin v{0}" -f $Version)
    Write-Host ("    gh release create v{0} `"{1}`" `"{2}`" --title `"v{0}`" --notes `"...`"" -f $Version, $bundle.Zip, $bundle.Sums)
    return
}

& $git.Source -C $Root add -- VERSION manifest.json
if ($LASTEXITCODE -ne 0) { throw "git add failed." }
$staged = @(& $git.Source -C $Root diff --cached --name-only)
if ($staged.Count -gt 0) {
    & $git.Source -C $Root commit -m "Release v$Version"
    if ($LASTEXITCODE -ne 0) { throw "git commit failed." }
} else {
    Write-Host "  VERSION and manifest.json are already committed."
}
$tagName = "v$Version"
$existingTag = @(& $git.Source -C $Root tag --list $tagName)
if ($existingTag.Count -eq 0) {
    & $git.Source -C $Root tag $tagName
    if ($LASTEXITCODE -ne 0) { throw "git tag failed." }
} else {
    Write-Host ("  tag {0} already exists." -f $tagName)
}
Write-Host ("  committed and tagged v{0}" -f $Version)

if (-not $Publish) {
    Write-Host "  Next: git push origin main; git push origin v$Version; then publish the assets."
    return
}

& $git.Source -C $Root push origin main
if ($LASTEXITCODE -ne 0) { throw "git push failed." }
& $git.Source -C $Root push origin "v$Version"
if ($LASTEXITCODE -ne 0) { throw "git push tag failed." }

$gh = Get-Command gh -CommandType Application -ErrorAction SilentlyContinue |
    Select-Object -First 1
if (-not $gh) {
    Write-Warn "gh is not installed; create the GitHub release manually and attach the two files above."
    return
}
$releaseNotes = $Notes
if (-not $releaseNotes) { $releaseNotes = "Launcher v$Version" }
& $gh.Source release create "v$Version" $bundle.Zip $bundle.Sums `
    --title "v$Version" --notes $releaseNotes
if ($LASTEXITCODE -ne 0) { throw "gh release create failed." }
Write-Host ("  published v{0}" -f $Version)
