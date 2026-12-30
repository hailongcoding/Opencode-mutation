# Regression test for the launcher's auto-update logic.
# Creates a throwaway bare origin + clone, extracts Update-LauncherRepo and
# Update-ReleaseFolder from Start-ComputerUse.ps1, and proves:
#   * a clean checkout strictly behind origin is fast-forwarded
#   * .runtime user data survives the update
#   * the update opens the log pane and streams the git fetch/pull output
#   * an up-to-date checkout reports "current"
#   * a dirty checkout is never overwritten
#   * a diverged checkout (local commits) is never merged or reset
#   * a ZIP-style folder without .git is skipped by the git path
#   * -NoUpdate skips the check and reports "skipped"
#   * the release updater adopts the shipped manifest on first run
#   * a folder with no manifest and no baseline skips cleanly
#   * a release replaces untouched files, keeps edits, writes .new conflicts,
#     adds new files, restores deleted ones and backs up user collisions
#   * text hashes ignore CRLF/BOM changes; binary hashes use raw bytes
#   * local change detection warns on edited/deleted tracked files
#   * recovery restores the latest release (or cached last.zip) and backs up edits
#   * standalone recovery script parses and skips a clean tree
#   * the release zip is flat, self-excluding and checksummed
#   * the startup countdown accepts any key and skips redirected input
#   * the agent guide chooses the best route, explores, and covers COM trade-offs
$ErrorActionPreference = "Stop"
. (Join-Path $PSScriptRoot "update_lib.ps1")

$launcher = Join-Path $PSScriptRoot "Start-ComputerUse.ps1"
$tokens = $null
$parseErrors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile(
    $launcher, [ref]$tokens, [ref]$parseErrors
)
if ($parseErrors.Count -gt 0) {
    throw "Cannot parse $launcher : $($parseErrors[0].Message)"
}
$functionAst = $ast.Find({
    param($node)
    $node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and
        $node.Name -eq "Update-LauncherRepo"
}, $true)
if (-not $functionAst) {
    throw "Update-LauncherRepo not found in $launcher"
}
Invoke-Expression $functionAst.Extent.Text
$versionAst = $ast.Find({
    param($node)
    $node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and
        $node.Name -eq "Get-LauncherVersion"
}, $true)
if (-not $versionAst) {
    throw "Get-LauncherVersion not found in $launcher"
}
Invoke-Expression $versionAst.Extent.Text
$warningAst = $ast.Find({
    param($node)
    $node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and
        $node.Name -eq "Show-ComputerUseWarning"
}, $true)
if (-not $warningAst) {
    throw "Show-ComputerUseWarning not found in $launcher"
}
$definedFunctions = @($ast.FindAll({
    param($node)
    $node -is [System.Management.Automation.Language.FunctionDefinitionAst]
}, $true))
foreach ($helperName in @(
    "Get-LauncherLocalChanges",
    "Show-LocalModificationWarning",
    "Invoke-LocalModificationRecovery",
    "Test-LauncherStartupSources",
    "Get-OpenCodeVersion",
    "Get-OpenCodeCacheInfo",
    "Install-OpenCode",
    "Resolve-OpenCode",
    "Normalize-OpenCodeVersion",
    "Read-OpenCodePreference",
    "Save-OpenCodePreference",
    "New-OpenCodePreference",
    "Find-OpenCodePathInfo",
    "Read-OpenCodeAnswer",
    "Test-OpenCodeInteractive",
    "Select-FirstOpenCode",
    "Select-OpenCodeRecommendationUpdate",
    "Resolve-OpenCodeForLaunch",
    "Write-OpenCodeStatus",
    "Find-BundleCabinet",
    "Expand-CabinetFile",
    "Test-MicrosoftSignedFile",
    "Expand-VcRedistBundle",
    "Get-LocalVcRuntimeTargets",
    "Install-LocalVcRuntime",
    "Test-RuntimeDllError",
    "Format-RuntimeErrorLines"
)) {
    $helperAst = $definedFunctions |
        Where-Object { $_.Name -eq $helperName } |
        Select-Object -First 1
    if (-not $helperAst) {
        throw "$helperName not found in $launcher"
    }
    Invoke-Expression $helperAst.Extent.Text
}

function Write-Step { param([string]$Message) Write-Host "  $Message" }
function Write-Warn { param([string]$Message) Write-Host "  ! $Message" }
function Write-Ok { param([string]$Message) Write-Host "  [ok] $Message" }

function Invoke-Git {
    param([string]$Repo, [string[]]$GitArgs)
    $previous = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        $output = & git -C $Repo @GitArgs 2>&1
        $code = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $previous
    }
    if ($code -ne 0) {
        throw "git $($GitArgs -join ' ') failed in ${Repo}: $output"
    }
    return $output
}

function Commit-And-Push {
    param([string]$Repo, [string]$Message)
    Invoke-Git $Repo @("add", "-A") | Out-Null
    Invoke-Git $Repo @("commit", "-m", $Message) | Out-Null
    Invoke-Git $Repo @("push", "origin", "main") | Out-Null
}

function Write-TextFile {
    param([string]$Path, [string]$Text)
    $parent = Split-Path -Parent $Path
    if ($parent -and -not (Test-Path -LiteralPath $parent)) {
        New-Item -ItemType Directory -Force -Path $parent | Out-Null
    }
    [IO.File]::WriteAllText(
        $Path, $Text, (New-Object Text.UTF8Encoding($false))
    )
}

if (-not (Get-Command git -CommandType Application -ErrorAction SilentlyContinue)) {
    Write-Host "SKIP: git is not installed."
    exit 0
}

$base = Join-Path $env:TEMP ("opencode-update-test-" + [guid]::NewGuid().ToString("N").Substring(0, 8))
$origin = Join-Path $base "origin.git"
$seed = Join-Path $base "seed"
$work = Join-Path $base "work"
$failures = 0
function Check {
    param([string]$Name, [bool]$Ok, [string]$Detail = "")
    $suffix = if ($Detail) { " - $Detail" } else { "" }
    if ($Ok) {
        Write-Host "  [ok] $Name$suffix"
    } else {
        Write-Host "  [!!] $Name$suffix"
        $script:failures++
    }
}

try {
    New-Item -ItemType Directory -Path $base | Out-Null

    # Version display: a checkout with VERSION reports it, and manifests are only
    # consulted when VERSION is absent.
    $versionDir = Join-Path $base "version-test"
    New-Item -ItemType Directory -Path $versionDir | Out-Null
    Write-TextFile (Join-Path $versionDir "VERSION") "2.3.4`n"
    $savedRoot = $script:Root
    $savedBaseline = $script:BaselinePath
    $savedManifest = $script:ManifestPath
    $script:Root = $versionDir
    $script:BaselinePath = $null
    $script:ManifestPath = $null
    $reportedVersion = Get-LauncherVersion
    Check "launcher version reads VERSION" ($reportedVersion -eq "2.3.4") $reportedVersion
    $script:Root = $savedRoot
    $script:BaselinePath = $savedBaseline
    $script:ManifestPath = $savedManifest

    Invoke-Git $base @("init", "--bare", "--initial-branch=main", $origin) | Out-Null
    Invoke-Git $base @("clone", $origin, $seed) | Out-Null
    Invoke-Git $seed @("config", "user.email", "selftest@example.invalid") | Out-Null
    Invoke-Git $seed @("config", "user.name", "Update Selftest") | Out-Null

    Set-Content -Path (Join-Path $seed "tracked.txt") -Value "v1" -Encoding ascii
    Set-Content -Path (Join-Path $seed ".gitignore") -Value ".runtime/" -Encoding ascii
    Commit-And-Push $seed "v1"

    Invoke-Git $base @("clone", $origin, $work) | Out-Null
    Invoke-Git $work @("config", "user.email", "selftest@example.invalid") | Out-Null
    Invoke-Git $work @("config", "user.name", "Update Selftest") | Out-Null
    New-Item -ItemType Directory -Path (Join-Path $work ".runtime") -Force | Out-Null
    Set-Content -Path (Join-Path $work ".runtime\userdata.txt") -Value "keep me" -Encoding ascii

    Set-Content -Path (Join-Path $seed "tracked.txt") -Value "v2" -Encoding ascii
    Commit-And-Push $seed "v2"

    $script:Root = $work
    $noUpdateMode = $false
    $script:panelOpened = $false
    $script:updateLines = New-Object System.Collections.Generic.List[string]
    $updateResult = Update-LauncherRepo -PassThru `
        -OnUpdateStart { $script:panelOpened = $true } `
        -OnLine { param([string]$Line) $script:updateLines.Add($Line) }

    $workHead = (Invoke-Git $work @("rev-parse", "HEAD")).Trim()
    $seedHead = (Invoke-Git $seed @("rev-parse", "HEAD")).Trim()
    Check "clean checkout fast-forwarded" ($workHead -eq $seedHead) $workHead.Substring(0, 8)
    Check "tracked file updated" (
        (Get-Content (Join-Path $work "tracked.txt") -Raw).Trim() -eq "v2"
    )
    Check "runtime user data preserved" (
        (Get-Content (Join-Path $work ".runtime\userdata.txt") -Raw).Trim() -eq "keep me"
    )
    Check "update result reported" (
        $updateResult -and $updateResult.Status -eq "updated"
    ) $(if ($updateResult) { $updateResult.Status } else { "no result" })
    Check "update reports new commit" (
        $updateResult -and $seedHead.StartsWith($updateResult.After)
    ) $(if ($updateResult) { $updateResult.After } else { "no result" })
    Check "update opens log pane" $script:panelOpened
    $logText = $script:updateLines -join "`n"
    Check "update streams git log" (
        $script:updateLines.Count -gt 0 -and $logText -match "git pull"
    ) "$($script:updateLines.Count) line(s)"

    $currentResult = Update-LauncherRepo -PassThru
    Check "up-to-date result" (
        $currentResult -and $currentResult.Status -eq "current"
    ) $(if ($currentResult) { $currentResult.Status } else { "no result" })

    Set-Content -Path (Join-Path $work "tracked.txt") -Value "local edit" -Encoding ascii
    Set-Content -Path (Join-Path $seed "tracked.txt") -Value "v3" -Encoding ascii
    Commit-And-Push $seed "v3"
    $dirtyHead = (Invoke-Git $work @("rev-parse", "HEAD")).Trim()
    Update-LauncherRepo
    $afterDirtyHead = (Invoke-Git $work @("rev-parse", "HEAD")).Trim()
    Check "dirty checkout not moved" ($dirtyHead -eq $afterDirtyHead)
    Check "dirty file preserved" (
        (Get-Content (Join-Path $work "tracked.txt") -Raw).Trim() -eq "local edit"
    )

    Invoke-Git $work @("checkout", "--", "tracked.txt") | Out-Null
    Set-Content -Path (Join-Path $seed "tracked.txt") -Value "v4" -Encoding ascii
    Commit-And-Push $seed "v4"
    $beforeSkip = (Invoke-Git $work @("rev-parse", "HEAD")).Trim()
    $noUpdateMode = $true
    $skipResult = Update-LauncherRepo -PassThru
    $afterSkip = (Invoke-Git $work @("rev-parse", "HEAD")).Trim()
    Check "-NoUpdate leaves HEAD alone" ($beforeSkip -eq $afterSkip)
    Check "-NoUpdate reports skipped" (
        $skipResult -and $skipResult.Status -eq "skipped"
    ) $(if ($skipResult) { $skipResult.Status } else { "no result" })

    # A clean checkout with local commits is diverged, not behind. The launcher
    # must not merge or reset it even when origin moved on.
    $noUpdateMode = $false
    Set-Content -Path (Join-Path $work "local-only.txt") -Value "local work" -Encoding ascii
    Invoke-Git $work @("add", "local-only.txt") | Out-Null
    Invoke-Git $work @("commit", "-m", "local work") | Out-Null
    Set-Content -Path (Join-Path $seed "tracked.txt") -Value "v5" -Encoding ascii
    Commit-And-Push $seed "v5"
    $divergedHead = (Invoke-Git $work @("rev-parse", "HEAD")).Trim()
    Update-LauncherRepo
    $afterDivergedHead = (Invoke-Git $work @("rev-parse", "HEAD")).Trim()
    Check "diverged checkout not moved" ($divergedHead -eq $afterDivergedHead)
    Check "diverged local file preserved" (
        (Test-Path (Join-Path $work "local-only.txt")) -and
        ((Get-Content (Join-Path $work "local-only.txt") -Raw).Trim() -eq "local work")
    )

    # A ZIP download has no .git. It must run as-is, not try to update.
    $zipDir = Join-Path $base "zip-download"
    New-Item -ItemType Directory -Path $zipDir -Force | Out-Null
    $zipFile = Join-Path $zipDir "downloaded.txt"
    Set-Content -Path $zipFile -Value "download" -Encoding ascii
    $script:Root = $zipDir
    $zipResult = Update-LauncherRepo -PassThru
    Check "non-git folder reports skipped" (
        $zipResult -and $zipResult.Status -eq "skipped" -and
        $zipResult.Message -match "not a git checkout"
    ) $(if ($zipResult) { $zipResult.Message } else { "no result" })
    Check "non-git folder left untouched" (
        (Get-Content $zipFile -Raw).Trim() -eq "download"
    )

    # ---- manifest / release updater ------------------------------------------------
    $releaseRoot = Join-Path $base "release-root"
    $newRoot = Join-Path $base "release-new"
    $backupRoot = Join-Path $base "release-backup"
    New-Item -ItemType Directory -Path $releaseRoot, $newRoot -Force | Out-Null

    Write-TextFile (Join-Path $releaseRoot "README.md") "# v1`n"
    Write-TextFile (Join-Path $releaseRoot "VERSION") "1.0.0`n"
    Write-TextFile (Join-Path $releaseRoot "scripts\keep.ps1") "Write-Host 'v1'`n"
    Write-TextFile (Join-Path $releaseRoot "scripts\solo.ps1") "Write-Host 'solo'`n"
    Write-TextFile (Join-Path $releaseRoot "scripts\gone.ps1") "Write-Host 'gone'`n"
    Write-TextFile (Join-Path $releaseRoot "scripts\remove.ps1") "Write-Host 'remove'`n"
    Write-TextFile (Join-Path $releaseRoot "scripts\crlf.ps1") "Write-Host 'crlf'`n"
    Write-TextFile (Join-Path $releaseRoot "scripts\restore.ps1") "Write-Host 'restore v1'`n"

    $v1Paths = @(
        "README.md", "VERSION", "scripts/keep.ps1", "scripts/solo.ps1",
        "scripts/gone.ps1", "scripts/remove.ps1", "scripts/crlf.ps1",
        "scripts/restore.ps1"
    )
    $v1 = New-UpdateManifest -Root $releaseRoot -Version "1.0.0" -Repo "test/repo" -Paths $v1Paths
    $v1Path = Join-Path $releaseRoot "manifest.json"
    $v1 | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath $v1Path -Encoding UTF8
    $v1Read = Read-UpdateManifest $v1Path
    Check "manifest reads back" (
        $v1Read -and $v1Read.version -eq "1.0.0" -and $v1Read.files.Count -eq 8
    ) $(if ($v1Read) { "$($v1Read.files.Count) files" } else { "unreadable" })
    Check "manifest excludes itself" (-not $v1Read.files.ContainsKey("manifest.json"))
    Check "manifest includes VERSION" ($v1Read.files.ContainsKey("VERSION"))
    Check "manifest excludes runtime" (-not (Test-UpdateTrackedPath ".runtime/secret.txt"))

    # Local changes: one edit, one same-content edit, one CRLF-only change,
    # one user-added file, two deletions.
    Write-TextFile (Join-Path $releaseRoot "README.md") "# v1 local edit`n"
    Write-TextFile (Join-Path $releaseRoot "scripts\solo.ps1") "Write-Host 'local solo'`n"
    Write-TextFile (Join-Path $releaseRoot "scripts\crlf.ps1") "Write-Host 'crlf'`r`n"
    Write-TextFile (Join-Path $releaseRoot "notes.txt") "my notes`n"
    Remove-Item (Join-Path $releaseRoot "scripts\gone.ps1") -Force
    Remove-Item (Join-Path $releaseRoot "scripts\restore.ps1") -Force

    Write-TextFile (Join-Path $newRoot "README.md") "# v2`n"
    Write-TextFile (Join-Path $newRoot "VERSION") "1.1.0`n"
    Write-TextFile (Join-Path $newRoot "notes.txt") "upstream notes`n"
    Write-TextFile (Join-Path $newRoot "scripts\keep.ps1") "Write-Host 'v2'`n"
    Write-TextFile (Join-Path $newRoot "scripts\solo.ps1") "Write-Host 'solo'`n"
    Write-TextFile (Join-Path $newRoot "scripts\new.ps1") "Write-Host 'new'`n"
    Write-TextFile (Join-Path $newRoot "scripts\crlf.ps1") "Write-Host 'crlf v2'`n"
    Write-TextFile (Join-Path $newRoot "scripts\restore.ps1") "Write-Host 'restore v2'`n"
    $v2Paths = @(
        "README.md", "VERSION", "notes.txt", "scripts/keep.ps1",
        "scripts/solo.ps1", "scripts/new.ps1", "scripts/crlf.ps1",
        "scripts/restore.ps1"
    )
    $v2 = New-UpdateManifest -Root $newRoot -Version "1.1.0" -Repo "test/repo" -Paths $v2Paths
    $v2Path = Join-Path $newRoot "manifest.json"
    $v2 | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath $v2Path -Encoding UTF8
    $v2Read = Read-UpdateManifest $v2Path

    $plan = Get-UpdatePlan -Root $releaseRoot -BaselineFiles $v1Read.files -NewFiles $v2Read.files
    $replacePaths = @($plan.Replace | ForEach-Object { $_.path })
    $keepPaths = @($plan.Keep | ForEach-Object { $_.path })
    $conflictPaths = @($plan.Conflict | ForEach-Object { $_.path })
    $addPaths = @($plan.Add | ForEach-Object { $_.path })
    $backupPaths = @($plan.Backup | ForEach-Object { $_.path })
    $deletePaths = @($plan.Delete | ForEach-Object { $_.path })
    $removedPaths = @($plan.Removed | ForEach-Object { $_.path })
    $restorePaths = @($plan.Restore | ForEach-Object { $_.path })

    Check "plan replaces untouched file" ($replacePaths -contains "scripts/keep.ps1")
    Check "plan ignores CRLF-only change" (
        $replacePaths -contains "scripts/crlf.ps1" -and
        $keepPaths -notcontains "scripts/crlf.ps1"
    )
    Check "plan keeps local edit with unchanged upstream" ($keepPaths -contains "scripts/solo.ps1")
    Check "plan reports both-sides edit" ($conflictPaths -contains "README.md")
    Check "plan adds new file" ($addPaths -contains "scripts/new.ps1")
    Check "plan backs up user file at new path" ($backupPaths -contains "notes.txt")
    Check "plan deletes untouched removed file" ($deletePaths -contains "scripts/remove.ps1")
    Check "plan notes locally deleted removed file" ($removedPaths -contains "scripts/gone.ps1")
    Check "plan restores locally deleted file" ($restorePaths -contains "scripts/restore.ps1")

    $apply = Invoke-UpdatePlan -Plan $plan -Root $releaseRoot `
        -NewRoot $newRoot -BackupRoot $backupRoot -Version "1.1.0"
    Check "apply completed without errors" ($apply.Errors.Count -eq 0) "$($apply.Errors.Count) error(s)"
    Check "apply replaced untouched file" (
        (Get-Content (Join-Path $releaseRoot "scripts\keep.ps1") -Raw).Trim() -eq "Write-Host 'v2'"
    )
    Check "apply kept local edit" (
        (Get-Content (Join-Path $releaseRoot "scripts\solo.ps1") -Raw).Trim() -eq "Write-Host 'local solo'"
    )
    Check "apply wrote .new conflict" (
        (Test-Path (Join-Path $releaseRoot "README.md.new")) -and
        ((Get-Content (Join-Path $releaseRoot "README.md.new") -Raw).Trim() -eq "# v2")
    )
    Check "apply kept local README" (
        (Get-Content (Join-Path $releaseRoot "README.md") -Raw).Trim() -eq "# v1 local edit"
    )
    Check "apply added new file" (Test-Path (Join-Path $releaseRoot "scripts\new.ps1"))
    Check "apply took upstream user-path file" (
        (Get-Content (Join-Path $releaseRoot "notes.txt") -Raw).Trim() -eq "upstream notes"
    )
    Check "apply backed up user notes" (
        (Test-Path (Join-Path $backupRoot "notes.txt")) -and
        ((Get-Content (Join-Path $backupRoot "notes.txt") -Raw).Trim() -eq "my notes")
    )
    Check "apply removed untouched file" (-not (Test-Path (Join-Path $releaseRoot "scripts\remove.ps1")))
    Check "apply left deleted removed file absent" (-not (Test-Path (Join-Path $releaseRoot "scripts\gone.ps1")))
    Check "apply restored deleted file" (
        (Get-Content (Join-Path $releaseRoot "scripts\restore.ps1") -Raw).Trim() -eq "Write-Host 'restore v2'"
    )
    Check "apply updated VERSION" (
        (Get-Content (Join-Path $releaseRoot "VERSION") -Raw).Trim() -eq "1.1.0"
    )

    $plan2 = Get-UpdatePlan -Root $releaseRoot -BaselineFiles $v1Read.files -NewFiles $v2Read.files
    Check "second pass is idempotent" (
        $plan2.Replace.Count -eq 0 -and $plan2.Add.Count -eq 0 -and
        $plan2.Delete.Count -eq 0 -and $plan2.Restore.Count -eq 0
    ) "replace=$($plan2.Replace.Count) add=$($plan2.Add.Count) delete=$($plan2.Delete.Count)"

    Check "version compare handles v prefix" (Test-UpdateNewer "v1.0.1" "1.0.0")
    Check "version compare rejects equal" (-not (Test-UpdateNewer "v1.0.0" "1.0.0"))
    Check "version compare handles minor" (Test-UpdateNewer "1.10.0" "1.9.0")

    # Release bundle: flat zip, manifest included, checksums, no self-hash.
    $bundleRoot = Join-Path $base "bundle-root"
    New-Item -ItemType Directory -Path $bundleRoot -Force | Out-Null
    Write-TextFile (Join-Path $bundleRoot "README.md") "# bundle`n"
    Write-TextFile (Join-Path $bundleRoot "VERSION") "0.1.0`n"
    Write-TextFile (Join-Path $bundleRoot "scripts\a.ps1") "Write-Host 'a'`n"
    Write-TextFile (Join-Path $bundleRoot "Computer-Use.sh") "#!/usr/bin/env bash`necho hi`n"
    Invoke-Git $bundleRoot @("init", "--initial-branch=main") | Out-Null
    Invoke-Git $bundleRoot @("config", "user.email", "selftest@example.invalid") | Out-Null
    Invoke-Git $bundleRoot @("config", "user.name", "Update Selftest") | Out-Null
    Invoke-Git $bundleRoot @("add", "-A") | Out-Null
    Invoke-Git $bundleRoot @("commit", "-m", "bundle") | Out-Null
    $bundleOut = Join-Path $base "bundle-dist"
    $bundle = New-ReleaseBundle -Root $bundleRoot -Version "0.1.0" `
        -Repo "test/repo" -OutputDir $bundleOut
    Check "release zip built" (Test-Path $bundle.Zip)
    Check "release manifest built" (Test-Path $bundle.Manifest)
    Check "release version written" (
        (Get-Content (Join-Path $bundleRoot "VERSION") -Raw).Trim() -eq "0.1.0"
    )
    Check "release manifest count" (
        (Read-UpdateManifest $bundle.Manifest).files.Count -eq 4
    )
    Check "release checksum written" (
        (Get-Content $bundle.Sums -Raw) -match [regex]::Escape($bundle.Sha256)
    )
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $zip = [IO.Compression.ZipFile]::OpenRead($bundle.Zip)
    try { $zipNames = @($zip.Entries | ForEach-Object { $_.FullName }) } finally { $zip.Dispose() }
    Check "release zip is flat" (
        $zipNames -contains "manifest.json" -and
        $zipNames -contains "scripts/a.ps1" -and
        -not ($zipNames | Where-Object { $_ -match '^bundle-root/' })
    )
    Check "release manifest excludes itself" (
        -not (Read-UpdateManifest $bundle.Manifest).files.ContainsKey("manifest.json")
    )
    # Info-ZIP unzip on Linux only applies Unix file modes when the central
    # directory says the entry came from Unix. Verify the raw central directory.
    $zipBytes = [IO.File]::ReadAllBytes($bundle.Zip)
    $cdEocd = -1
    for ($i = $zipBytes.Length - 22; $i -ge 0; $i--) {
        if ($zipBytes[$i] -eq 0x50 -and $zipBytes[$i + 1] -eq 0x4B -and
            $zipBytes[$i + 2] -eq 0x05 -and $zipBytes[$i + 3] -eq 0x06) {
            $cdEocd = $i
            break
        }
    }
    $cdCount = [int][BitConverter]::ToUInt16($zipBytes, $cdEocd + 10)
    $cdOffset = [int][BitConverter]::ToUInt32($zipBytes, $cdEocd + 16)
    $zipOrigins = @{}
    $zipModes = @{}
    for ($i = 0; $i -lt $cdCount; $i++) {
        $nameLen = [int][BitConverter]::ToUInt16($zipBytes, $cdOffset + 28)
        $extraLen = [int][BitConverter]::ToUInt16($zipBytes, $cdOffset + 30)
        $commentLen = [int][BitConverter]::ToUInt16($zipBytes, $cdOffset + 32)
        $entryName = [Text.Encoding]::UTF8.GetString($zipBytes, $cdOffset + 46, $nameLen)
        $zipOrigins[$entryName] = [int]$zipBytes[$cdOffset + 5]
        $zipModes[$entryName] = [uint16][BitConverter]::ToUInt16($zipBytes, $cdOffset + 40)
        $cdOffset += 46 + $nameLen + $extraLen + $commentLen
    }
    Check "release zip marks every entry as Unix" (
        $cdCount -eq 5 -and @($zipOrigins.Values | Where-Object { $_ -ne 3 }).Count -eq 0
    ) ("origins=" + (($zipOrigins.Values | Sort-Object -Unique) -join ","))
    Check "release zip sets executable and regular file modes" (
        $zipModes["Computer-Use.sh"] -eq [Convert]::ToInt32("100755", 8) -and
        $zipModes["README.md"] -eq [Convert]::ToInt32("100644", 8) -and
        $zipModes["scripts/a.ps1"] -eq [Convert]::ToInt32("100644", 8) -and
        $zipModes["manifest.json"] -eq [Convert]::ToInt32("100644", 8)
    ) ("Computer-Use.sh=" + $zipModes["Computer-Use.sh"] + " README.md=" + $zipModes["README.md"])

    # Binary files hash raw bytes; CRLF inside them is data, not line endings.
    $binDir = Join-Path $base "binary"
    New-Item -ItemType Directory -Path $binDir -Force | Out-Null
    $binPath = Join-Path $binDir "blob.bin"
    [IO.File]::WriteAllBytes($binPath, [byte[]](1, 2, 13, 10, 3))
    $binA = Get-UpdateFingerprint -Path $binPath -RelativePath "blob.bin"
    [IO.File]::WriteAllBytes($binPath, [byte[]](1, 2, 10, 3))
    $binB = Get-UpdateFingerprint -Path $binPath -RelativePath "blob.bin"
    Check "binary hash uses raw bytes" (-not (Test-UpdateEqual $binA $binB))
    Check "binary size is raw length" ($binA.size -eq 5)
    [IO.File]::WriteAllBytes($binPath, [byte[]](1, 2, 13, 10, 3))
    $binC = Get-UpdateFingerprint -Path $binPath -RelativePath "blob.bin"
    Check "binary hash is stable" (Test-UpdateEqual $binA $binC)

    # ---- local change detection, backup and exact release restore ----------------
    $localRoot = Join-Path $base "local-change-test"
    New-Item -ItemType Directory -Path $localRoot -Force | Out-Null
    Write-TextFile (Join-Path $localRoot "README.md") "readme v1`n"
    Write-TextFile (Join-Path $localRoot "scripts\a.ps1") "Write-Host 'a v1'`n"
    Write-TextFile (Join-Path $localRoot "scripts\deleted.ps1") "Write-Host 'deleted'`n"
    Write-TextFile (Join-Path $localRoot "scripts\removed.ps1") "Write-Host 'removed'`n"
    $localManifest = New-UpdateManifest -Root $localRoot -Version "1.0.0" `
        -Repo "test/repo" -Paths @(
            "README.md", "scripts/a.ps1", "scripts/deleted.ps1", "scripts/removed.ps1"
        )
    # README changes only line endings (not a modification); a.ps1 and
    # removed.ps1 are edited; deleted.ps1 is removed; notes.txt is user-added.
    Write-TextFile (Join-Path $localRoot "README.md") "readme v1`r`n"
    Write-TextFile (Join-Path $localRoot "scripts\a.ps1") "Write-Host 'a local'`n"
    Write-TextFile (Join-Path $localRoot "scripts\removed.ps1") "Write-Host 'removed local'`n"
    Remove-Item (Join-Path $localRoot "scripts\deleted.ps1") -Force
    Write-TextFile (Join-Path $localRoot "notes.txt") "user notes`n"

    $localChanges = Get-UpdateLocalChanges -Root $localRoot -BaselineFiles $localManifest.files
    $localModified = @($localChanges.Modified)
    $localMissing = @($localChanges.Missing)
    Check "local change detection ignores CRLF-only edits" (
        $localModified -notcontains "README.md"
    )
    Check "local change detection finds edited files" (
        $localModified -contains "scripts/a.ps1" -and
        $localModified -contains "scripts/removed.ps1" -and
        $localModified.Count -eq 2
    ) (($localModified -join ","))
    Check "local change detection finds deleted tracked files" (
        $localMissing.Count -eq 1 -and $localMissing[0] -eq "scripts/deleted.ps1"
    ) (($localMissing -join ","))
    Check "local change detection ignores user-added files" (
        $localModified -notcontains "notes.txt" -and
        $localMissing -notcontains "notes.txt" -and
        $localChanges.Total -eq 3
    ) "total=$($localChanges.Total)"

    $localBackupRoot = Join-Path $base "local-backup"
    $localBackup = Backup-UpdateLocalChanges -Root $localRoot `
        -BackupRoot $localBackupRoot -Changes $localChanges
    $backupLeaf = Split-Path -Leaf $localBackup.Path
    Check "local backup uses a timestamped plain folder" (
        (Test-Path -LiteralPath $localBackup.Path -PathType Container) -and
        $backupLeaf -match '^\d{8}-\d{6}(-\d+)?$' -and
        $localBackup.Path -like (Join-Path $localBackupRoot "local-modifications\*") -and
        $localBackup.Path -notmatch '\\1\.0\.0\\'
    ) $localBackup.Path
    Check "local backup saves edited files with paths" (
        @($localBackup.Files).Count -eq 2 -and
        (Test-Path -LiteralPath (Join-Path $localBackup.Path "scripts\a.ps1")) -and
        ((Get-Content (Join-Path $localBackup.Path "scripts\a.ps1") -Raw).Trim() -eq "Write-Host 'a local'") -and
        ((Get-Content (Join-Path $localBackup.Path "scripts\removed.ps1") -Raw).Trim() -eq "Write-Host 'removed local'")
    )
    Check "local backup leaves originals in place" (
        (Test-Path -LiteralPath (Join-Path $localRoot "scripts\a.ps1"))
    )

    $replacementRoot = Join-Path $base "local-replacement"
    New-Item -ItemType Directory -Path $replacementRoot -Force | Out-Null
    Write-TextFile (Join-Path $replacementRoot "README.md") "readme v2`n"
    Write-TextFile (Join-Path $replacementRoot "scripts\a.ps1") "Write-Host 'a v2'`n"
    Write-TextFile (Join-Path $replacementRoot "scripts\deleted.ps1") "Write-Host 'deleted v2'`n"
    $replacementManifest = New-UpdateManifest -Root $replacementRoot -Version "2.0.0" `
        -Repo "test/repo" -Paths @("README.md", "scripts/a.ps1", "scripts/deleted.ps1")
    $restored = Restore-UpdateReleaseFiles -Root $localRoot -ReleaseRoot $replacementRoot `
        -NewFiles $replacementManifest.files -PreviousFiles $localManifest.files
    Check "release restore completes without errors" ($restored.Errors.Count -eq 0) "$($restored.Errors.Count) error(s)"
    Check "release restore replaces edited files" (
        ((Get-Content (Join-Path $localRoot "scripts\a.ps1") -Raw).Trim() -eq "Write-Host 'a v2'") -and
        ((Get-Content (Join-Path $localRoot "README.md") -Raw).Trim() -eq "readme v2")
    )
    Check "release restore brings back deleted tracked files" (
        (Test-Path -LiteralPath (Join-Path $localRoot "scripts\deleted.ps1")) -and
        ((Get-Content (Join-Path $localRoot "scripts\deleted.ps1") -Raw).Trim() -eq "Write-Host 'deleted v2'")
    )
    Check "release restore removes tracked files dropped upstream" (
        -not (Test-Path -LiteralPath (Join-Path $localRoot "scripts\removed.ps1"))
    )
    Check "release restore keeps user-added files" (
        (Test-Path -LiteralPath (Join-Path $localRoot "notes.txt")) -and
        ((Get-Content (Join-Path $localRoot "notes.txt") -Raw).Trim() -eq "user notes")
    )

    # ---- startup source validation ------------------------------------------------
    $sourceRoot = Join-Path $base "source-check"
    New-Item -ItemType Directory -Path (Join-Path $sourceRoot "scripts") -Force | Out-Null
    Write-TextFile (Join-Path $sourceRoot "scripts\Start-ComputerUse.ps1") "function Broken {`n"
    Write-TextFile (Join-Path $sourceRoot "scripts\update_lib.ps1") "Write-Host 'ok'`n"
    $savedRoot = $script:Root
    $savedBaseline = $script:BaselinePath
    $savedManifest = $script:ManifestPath
    $savedServer = $script:ServerScript
    $savedVenvPy = $script:VenvPy
    $script:Root = $sourceRoot
    $script:BaselinePath = Join-Path $sourceRoot "missing-installed.json"
    $script:ManifestPath = Join-Path $sourceRoot "missing-manifest.json"
    $script:ServerScript = Join-Path $sourceRoot "scripts\missing_server.py"
    $script:VenvPy = Join-Path $sourceRoot "missing-python.exe"
    $sourceCheck = Test-LauncherStartupSources
    $sourceIssueText = @($sourceCheck.Issues) -join "`n"
    Check "startup check rejects a parse-broken launcher script" (
        -not $sourceCheck.Ok -and $sourceIssueText -match 'PowerShell parse error.*Start-ComputerUse\.ps1'
    ) $sourceIssueText
    Check "startup check rejects a missing MCP server" (
        $sourceIssueText -match 'Missing MCP server script'
    )
    $script:Root = $savedRoot
    $script:BaselinePath = $savedBaseline
    $script:ManifestPath = $savedManifest
    $script:ServerScript = $savedServer
    $script:VenvPy = $savedVenvPy

    Check "warning helper returns false when clean" (-not (Show-LocalModificationWarning ([pscustomobject]@{
        Modified = @(); Missing = @(); Total = 0
    })))

    # ---- launcher release path (Update-ReleaseFolder) -------------------------------
    $releaseAst = $ast.Find({
        param($node)
        $node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and
            $node.Name -eq "Update-ReleaseFolder"
    }, $true)
    Check "launcher has Update-ReleaseFolder" ($null -ne $releaseAst)
    if ($releaseAst) {
        Invoke-Expression $releaseAst.Extent.Text

        $script:MockRelease = $null
        $script:AssetMap = @{}
        function Get-UpdateLatestRelease {
            param([string]$Repo, [int]$TimeoutSec = 6)
            return $script:MockRelease
        }
        function Save-Download {
            param([string]$Url, [string]$Path)
            Copy-Item -LiteralPath $script:AssetMap[$Url] -Destination $Path -Force
        }
        function Assert-Sha256 {
            param([string]$Path, [string]$Expected, [string]$Label)
            $actual = (Get-FileHash -LiteralPath $Path -Algorithm SHA256).Hash
            if ($actual -ne $Expected.ToUpperInvariant()) {
                throw "$Label checksum mismatch"
            }
        }
        function Expand-Zip {
            param([string]$Zip, [string]$Destination)
            if (Test-Path -LiteralPath $Destination) {
                Remove-Item -LiteralPath $Destination -Recurse -Force
            }
            [IO.Compression.ZipFile]::ExtractToDirectory($Zip, $Destination)
        }
        function New-UpdateLayout {
            param([string]$Root)
            $script:Root = $Root
            $script:Runtime = Join-Path $Root ".runtime"
            $script:UpdateDir = Join-Path $script:Runtime "update"
            $script:BaselinePath = Join-Path $script:UpdateDir "installed.json"
            $script:StatePath = Join-Path $script:UpdateDir "state.json"
            $script:BackupRoot = Join-Path $script:Runtime "backup"
            $script:ManifestPath = Join-Path $Root "manifest.json"
            $script:RepoSlug = "test/repo"
            $script:noUpdateMode = $false
            New-Item -ItemType Directory -Path $Root -Force | Out-Null
        }

        # No shipped manifest and no baseline: skip cleanly, touch nothing.
        $emptyRoot = Join-Path $base "release-empty"
        New-UpdateLayout $emptyRoot
        $empty = Update-ReleaseFolder -PassThru
        Check "no manifest reports skipped" ($empty.Status -eq "skipped") $empty.Message
        Check "no manifest writes no baseline" (-not (Test-Path -LiteralPath $script:BaselinePath))

        # Shipped manifest, no local baseline: adopt it, then compare.
        $firstRoot = Join-Path $base "release-first"
        New-UpdateLayout $firstRoot
        Write-TextFile (Join-Path $firstRoot "README.md") "# first`n"
        $firstManifest = New-UpdateManifest -Root $firstRoot -Version "1.0.0" `
            -Repo "test/repo" -Paths @("README.md")
        Write-TextFile (Join-Path $firstRoot "manifest.json") (
            ($firstManifest | ConvertTo-Json -Depth 8) + "`n"
        )
        $script:MockRelease = [pscustomobject]@{
            status = "ok"; version = "1.0.0"; tag = "v1.0.0"; assets = @{}; message = ""
        }
        $first = Update-ReleaseFolder -PassThru
        Check "first run adopts shipped manifest" (
            (Test-Path -LiteralPath $script:BaselinePath) -and
            (Read-UpdateManifest $script:BaselinePath).version -eq "1.0.0"
        )
        Check "first run reports current" ($first.Status -eq "current") $first.Status

        # No published release: skip without error.
        $script:MockRelease = [pscustomobject]@{
            status = "none"; version = ""; tag = ""; assets = @{}; message = "no releases yet"
        }
        $none = Update-ReleaseFolder -PassThru
        Check "missing release reports skipped" ($none.Status -eq "skipped") $none.Message

        # Full release: verify checksum, apply, keep edits, write .new, advance baseline.
        $relRoot = Join-Path $base "release-src"
        $installRoot = Join-Path $base "release-install"
        New-Item -ItemType Directory -Path $relRoot, $installRoot -Force | Out-Null
        Write-TextFile (Join-Path $relRoot "README.md") "# v2`n"
        Write-TextFile (Join-Path $relRoot "VERSION") "1.1.0`n"
        Write-TextFile (Join-Path $relRoot "scripts\keep.ps1") "Write-Host 'v2'`n"
        Write-TextFile (Join-Path $relRoot "scripts\local.ps1") "Write-Host 'same'`n"
        Write-TextFile (Join-Path $relRoot "scripts\conflict.ps1") "Write-Host 'upstream v2'`n"
        Write-TextFile (Join-Path $relRoot "scripts\new.ps1") "Write-Host 'new'`n"
        Write-TextFile (Join-Path $relRoot "scripts\collide.ps1") "Write-Host 'upstream collide'`n"

        Write-TextFile (Join-Path $installRoot "README.md") "# v1`n"
        Write-TextFile (Join-Path $installRoot "VERSION") "1.0.0`n"
        Write-TextFile (Join-Path $installRoot "scripts\keep.ps1") "Write-Host 'v1'`n"
        Write-TextFile (Join-Path $installRoot "scripts\local.ps1") "Write-Host 'same'`n"
        Write-TextFile (Join-Path $installRoot "scripts\conflict.ps1") "Write-Host 'v1'`n"
        Write-TextFile (Join-Path $installRoot "scripts\collide.ps1") "Write-Host 'my collide'`n"
        Write-TextFile (Join-Path $installRoot "notes.txt") "my notes`n"
        Write-TextFile (Join-Path $installRoot ".runtime\user.txt") "keep`n"
        $installManifest = New-UpdateManifest -Root $installRoot -Version "1.0.0" `
            -Repo "test/repo" -Paths @(
                "README.md", "VERSION", "scripts/keep.ps1", "scripts/local.ps1",
                "scripts/conflict.ps1"
            )
        Write-TextFile (Join-Path $installRoot "manifest.json") (
            ($installManifest | ConvertTo-Json -Depth 8) + "`n"
        )
        # Local edits after the baseline was shipped.
        Write-TextFile (Join-Path $installRoot "scripts\local.ps1") "Write-Host 'local edit'`n"
        Write-TextFile (Join-Path $installRoot "scripts\conflict.ps1") "Write-Host 'local edit'`n"

        $releaseOut = Join-Path $base "release-assets"
        $relBundle = New-ReleaseBundle -Root $relRoot -Version "1.1.0" `
            -Repo "test/repo" -OutputDir $releaseOut
        $script:AssetMap = @{
            "https://example.invalid/computer-use-1.1.0.zip" = $relBundle.Zip
            "https://example.invalid/SHA256SUMS"            = $relBundle.Sums
        }
        $script:MockRelease = [pscustomobject]@{
            status  = "ok"
            version = "1.1.0"
            tag     = "v1.1.0"
            assets  = @{
                "computer-use-1.1.0.zip" = "https://example.invalid/computer-use-1.1.0.zip"
                "SHA256SUMS"             = "https://example.invalid/SHA256SUMS"
            }
            message = ""
        }
        New-UpdateLayout $installRoot
        $up = Update-ReleaseFolder -PassThru
        Check "release update reports updated" ($up.Status -eq "updated") $up.Message
        Check "release replaced untouched file" (
            (Get-Content (Join-Path $installRoot "README.md") -Raw).Trim() -eq "# v2"
        )
        Check "release kept local edit" (
            (Get-Content (Join-Path $installRoot "scripts\local.ps1") -Raw).Trim() -eq "Write-Host 'local edit'"
        )
        Check "release kept conflicting local file" (
            (Get-Content (Join-Path $installRoot "scripts\conflict.ps1") -Raw).Trim() -eq "Write-Host 'local edit'"
        )
        Check "release wrote .new conflict" (
            (Test-Path (Join-Path $installRoot "scripts\conflict.ps1.new")) -and
            ((Get-Content (Join-Path $installRoot "scripts\conflict.ps1.new") -Raw).Trim() -eq "Write-Host 'upstream v2'")
        )
        Check "release added new file" (Test-Path (Join-Path $installRoot "scripts\new.ps1"))
        Check "release left user file alone" (
            (Get-Content (Join-Path $installRoot "notes.txt") -Raw).Trim() -eq "my notes"
        )
        Check "release left runtime alone" (
            (Get-Content (Join-Path $installRoot ".runtime\user.txt") -Raw).Trim() -eq "keep"
        )
        $backupFile = Join-Path $script:BackupRoot "1.1.0\scripts\collide.ps1"
        Check "release backed up user collision" (
            (Test-Path -LiteralPath $backupFile) -and
            ((Get-Content -LiteralPath $backupFile -Raw).Trim() -eq "Write-Host 'my collide'")
        )
        Check "release advanced baseline" (
            (Read-UpdateManifest $script:BaselinePath).version -eq "1.1.0"
        )
        Check "release advanced shipped manifest" (
            (Read-UpdateManifest $script:ManifestPath).version -eq "1.1.0"
        )
        Check "release wrote state file" (Test-Path -LiteralPath $script:StatePath)
        $again = Update-ReleaseFolder -PassThru
        Check "release retry is current" ($again.Status -eq "current") $again.Status

        # ---- local modification recovery (latest GitHub release) -------------------
        $recReleaseSrc = Join-Path $base "recover-release-src"
        New-Item -ItemType Directory -Path $recReleaseSrc -Force | Out-Null
        Write-TextFile (Join-Path $recReleaseSrc "README.md") "# recovered readme`n"
        Write-TextFile (Join-Path $recReleaseSrc "VERSION") "1.2.0`n"
        Write-TextFile (Join-Path $recReleaseSrc "scripts\computer_use_mcp.py") "print('fixed server')`n"
        Write-TextFile (Join-Path $recReleaseSrc "scripts\Start-ComputerUse.ps1") "Write-Host 'fixed launcher'`n"
        Write-TextFile (Join-Path $recReleaseSrc "scripts\kept.ps1") "Write-Host 'new tracked'`n"
        $recBundle = New-ReleaseBundle -Root $recReleaseSrc -Version "1.2.0" `
            -Repo "test/repo" -OutputDir (Join-Path $base "recover-assets")
        $recAssetZip = "https://example.invalid/computer-use-1.2.0.zip"
        $recAssetSums = "https://example.invalid/SHA256SUMS.recover"

        $recRoot = Join-Path $base "recover-install"
        New-UpdateLayout $recRoot
        Write-TextFile (Join-Path $recRoot "README.md") "# old readme`n"
        Write-TextFile (Join-Path $recRoot "VERSION") "1.0.0`n"
        Write-TextFile (Join-Path $recRoot "scripts\computer_use_mcp.py") "print('old server')`n"
        Write-TextFile (Join-Path $recRoot "scripts\Start-ComputerUse.ps1") "Write-Host 'old launcher'`n"
        Write-TextFile (Join-Path $recRoot "scripts\obsolete.ps1") "Write-Host 'old obsolete'`n"
        $recBaseline = New-UpdateManifest -Root $recRoot -Version "1.0.0" `
            -Repo "test/repo" -Paths @(
                "README.md", "VERSION", "scripts/computer_use_mcp.py",
                "scripts/Start-ComputerUse.ps1", "scripts/obsolete.ps1"
            )
        $recBaselineJson = ($recBaseline | ConvertTo-Json -Depth 8) + "`n"
        New-Item -ItemType Directory -Force -Path $script:UpdateDir | Out-Null
        Write-TextFile (Join-Path $recRoot "manifest.json") $recBaselineJson
        Write-TextFile $script:BaselinePath $recBaselineJson
        # Local modifications: break server and launcher, edit README/obsolete,
        # delete VERSION, keep a user-added file.
        Write-TextFile (Join-Path $recRoot "README.md") "# local readme`n"
        Write-TextFile (Join-Path $recRoot "scripts\computer_use_mcp.py") "def broken(:`n"
        Write-TextFile (Join-Path $recRoot "scripts\Start-ComputerUse.ps1") "Write-Host 'broken local'`n"
        Write-TextFile (Join-Path $recRoot "scripts\obsolete.ps1") "Write-Host 'local obsolete'`n"
        Remove-Item (Join-Path $recRoot "VERSION") -Force
        Write-TextFile (Join-Path $recRoot "notes.txt") "my notes`n"

        $script:AssetMap = @{ $recAssetZip = $recBundle.Zip; $recAssetSums = $recBundle.Sums }
        $script:MockRelease = [pscustomobject]@{
            status  = "ok"
            version = "1.2.0"
            tag     = "v1.2.0"
            assets  = @{
                "computer-use-1.2.0.zip" = $recAssetZip
                "SHA256SUMS"             = $recAssetSums
            }
            message = ""
        }
        $recLines = New-Object System.Collections.Generic.List[string]
        $recovery = Invoke-LocalModificationRecovery -Reason "server self-check failed" `
            -OnLine { param([string]$Line) $recLines.Add($Line) }
        Check "recovery restores latest release" (
            $recovery.Status -eq "recovered" -and
            $recovery.Version -eq "1.2.0" -and
            $recovery.Source -eq "GitHub release"
        ) "$($recovery.Status): $($recovery.Message)"
        Check "recovery restores broken server and launcher" (
            ((Get-Content (Join-Path $recRoot "scripts\computer_use_mcp.py") -Raw).Trim() -eq "print('fixed server')") -and
            ((Get-Content (Join-Path $recRoot "scripts\Start-ComputerUse.ps1") -Raw).Trim() -eq "Write-Host 'fixed launcher'") -and
            ((Get-Content (Join-Path $recRoot "README.md") -Raw).Trim() -eq "# recovered readme")
        )
        Check "recovery restores deleted tracked file and adds new upstream file" (
            ((Get-Content (Join-Path $recRoot "VERSION") -Raw).Trim() -eq "1.2.0") -and
            (Test-Path -LiteralPath (Join-Path $recRoot "scripts\kept.ps1"))
        )
        Check "recovery removes obsolete tracked file after backing it up" (
            -not (Test-Path -LiteralPath (Join-Path $recRoot "scripts\obsolete.ps1"))
        )
        Check "recovery keeps untracked user files" (
            ((Get-Content (Join-Path $recRoot "notes.txt") -Raw).Trim() -eq "my notes")
        )
        $recBackup = [string]$recovery.BackupPath
        Check "recovery saved edited files in plain backup folder" (
            $recBackup -and
            (Test-Path -LiteralPath (Join-Path $recBackup "scripts\computer_use_mcp.py")) -and
            ((Get-Content (Join-Path $recBackup "scripts\computer_use_mcp.py") -Raw).Trim() -eq "def broken(:") -and
            ((Get-Content (Join-Path $recBackup "scripts\Start-ComputerUse.ps1") -Raw).Trim() -eq "Write-Host 'broken local'") -and
            ((Get-Content (Join-Path $recBackup "README.md") -Raw).Trim() -eq "# local readme") -and
            ((Get-Content (Join-Path $recBackup "scripts\obsolete.ps1") -Raw).Trim() -eq "Write-Host 'local obsolete'") -and
            $recBackup -like (Join-Path $script:BackupRoot "local-modifications\*") -and
            $recBackup -notmatch '1\.2\.0'
        ) $recBackup
        Check "recovery advanced baseline, manifest and state" (
            (Read-UpdateManifest $script:BaselinePath).version -eq "1.2.0" -and
            (Read-UpdateManifest $script:ManifestPath).version -eq "1.2.0" -and
            ((Get-Content -LiteralPath $script:StatePath -Raw | ConvertFrom-Json).source -eq "recovery")
        )
        Check "recovery logged its source" (
            (($recLines -join "`n") -match 'recovery download computer-use-1\.2\.0\.zip')
        )
        $recAgain = Invoke-LocalModificationRecovery
        Check "recovery is skipped when tree is clean" (
            $recAgain.Status -eq "skipped" -and $recAgain.BackedUp -eq 0
        ) $recAgain.Message

        # Offline fallback: GitHub fails, cached last.zip still restores cleanly.
        $cacheRoot = Join-Path $base "recover-cache"
        New-UpdateLayout $cacheRoot
        Write-TextFile (Join-Path $cacheRoot "README.md") "# local cache edit`n"
        Write-TextFile (Join-Path $cacheRoot "VERSION") "1.0.0`n"
        Write-TextFile (Join-Path $cacheRoot "scripts\computer_use_mcp.py") "print('local cache server')`n"
        Write-TextFile (Join-Path $cacheRoot "scripts\Start-ComputerUse.ps1") "Write-Host 'v1'`n"
        $cacheManifest = New-UpdateManifest -Root $cacheRoot -Version "1.0.0" `
            -Repo "test/repo" -Paths @(
                "README.md", "VERSION", "scripts/computer_use_mcp.py",
                "scripts/Start-ComputerUse.ps1"
            )
        New-Item -ItemType Directory -Force -Path $script:UpdateDir | Out-Null
        Write-TextFile (Join-Path $cacheRoot "manifest.json") (($cacheManifest | ConvertTo-Json -Depth 8) + "`n")
        Write-TextFile $script:BaselinePath (($cacheManifest | ConvertTo-Json -Depth 8) + "`n")
        Write-TextFile (Join-Path $cacheRoot "README.md") "# modified cache readme`n"
        Copy-Item -LiteralPath $recBundle.Zip -Destination (Join-Path $script:UpdateDir "last.zip") -Force
        $script:MockRelease = [pscustomobject]@{
            status = "error"; version = ""; tag = ""; assets = @{}; message = "offline"
        }
        $cacheRecovery = Invoke-LocalModificationRecovery -Reason "offline test"
        Check "recovery falls back to cached last.zip offline" (
            $cacheRecovery.Status -eq "recovered" -and
            $cacheRecovery.Source -eq "cached last release" -and
            $cacheRecovery.Version -eq "1.2.0" -and
            (Test-Path -LiteralPath (Join-Path $cacheRoot "scripts\kept.ps1")) -and
            ((Get-Content (Join-Path $cacheRoot "scripts\computer_use_mcp.py") -Raw).Trim() -eq "print('fixed server')")
        ) "$($cacheRecovery.Status): $($cacheRecovery.Message)"
        Check "offline recovery backed up local edit" (
            $cacheRecovery.BackupPath -and
            ((Get-Content (Join-Path $cacheRecovery.BackupPath "README.md") -Raw).Trim() -eq "# modified cache readme")
        )

        # No release and no cache: fail without touching local files.
        $noRelRoot = Join-Path $base "recover-none"
        New-UpdateLayout $noRelRoot
        Write-TextFile (Join-Path $noRelRoot "README.md") "# local`n"
        Write-TextFile (Join-Path $noRelRoot "VERSION") "1.0.0`n"
        $noRelManifest = New-UpdateManifest -Root $noRelRoot -Version "1.0.0" `
            -Repo "test/repo" -Paths @("README.md", "VERSION")
        New-Item -ItemType Directory -Force -Path $script:UpdateDir | Out-Null
        Write-TextFile (Join-Path $noRelRoot "manifest.json") (($noRelManifest | ConvertTo-Json -Depth 8) + "`n")
        Write-TextFile $script:BaselinePath (($noRelManifest | ConvertTo-Json -Depth 8) + "`n")
        Write-TextFile (Join-Path $noRelRoot "README.md") "# local edit`n"
        $script:MockRelease = [pscustomobject]@{
            status = "error"; version = ""; tag = ""; assets = @{}; message = "offline"
        }
        $noRelRecovery = Invoke-LocalModificationRecovery -Reason "no release test"
        Check "failed recovery leaves local files untouched" (
            $noRelRecovery.Status -eq "failed" -and $noRelRecovery.Warning -eq $true -and
            ((Get-Content (Join-Path $noRelRoot "README.md") -Raw).Trim() -eq "# local edit") -and
            -not (Test-Path -LiteralPath (Join-Path $noRelRoot "scripts"))
        ) "$($noRelRecovery.Status): $($noRelRecovery.Message)"

        # -NoUpdate must not touch the network or the folder.
        $script:noUpdateMode = $true
        $script:MockRelease = [pscustomobject]@{
            status = "ok"; version = "9.9.9"; tag = "v9.9.9"; assets = @{}; message = ""
        }
        $skipped = Update-ReleaseFolder -PassThru
        Check "-NoUpdate release skipped" ($skipped.Status -eq "skipped")
        $script:noUpdateMode = $false
    }

    $guide = Join-Path $PSScriptRoot "computer-use.instructions.md"
    $guideText = if (Test-Path $guide) { Get-Content $guide -Raw } else { "" }
    Check "agent guide exists" (Test-Path $guide)
    Check "agent guide chooses the best route" (
        $guideText -match 'Choose the route' -and
        $guideText -match 'Do not force either route' -and
        $guideText -match 'most effective, efficient, appropriate, and safe' -and
        $guideText -match 'file/data/code'
    )
    Check "agent guide explores and finishes" (
        $guideText -match 'Explore, hypothesize, and finish' -and
        $guideText -match '`explore`' -and
        $guideText -match 'off-screen / below fold' -and
        $guideText -match 'hypothesis' -and
        $guideText -match 'scroll_into_view' -and
        $guideText -match 'quizzes'
    )
    Check "agent guide treats explore as observation" (
        $guideText -match 'does not scroll' -and
        $guideText -match 'observation, not a recommendation' -and
        $guideText -match 'no\s+"suggested next action"' -and
        $guideText -notmatch 'end back to the start'
    )
    Check "agent guide covers probe, receipts and canvas limits" (
        $guideText -match 'probe\(x, y\)' -and
        $guideText -match 'Receipts: did the action actually happen' -and
        $guideText -match 'no visible change' -and
        $guideText -match 'canvas-style surface' -and
        $guideText -match 'knowledge\(action="append"' -and
        $guideText -match 'ask whether to'
    )
    Check "agent guide covers native tools and COM trade-offs" (
        $guideText -match '`computer` tools' -and
        $guideText -match 'win32com' -and
        $guideText -match 'Presentations'
    )

    $launcherText = Get-Content $launcher -Raw
    Check "launcher injects agent guide" (
        $launcherText -match '\$script:InstructionsPath' -and
        $launcherText -match 'NotePropertyName instructions'
    )
    Check "launcher exposes -PrintConfig" ($launcherText -match '\[switch\]\$PrintConfig')
    Check "launcher has update log pane" (
        $launcherText -match 'function Show-UpdatePanel' -and
        $launcherText -match 'function Write-UpdateLog' -and
        $launcherText -match 'function Close-UpdatePanel' -and
        $launcherText -match 'function Clear-LauncherScreen'
    )
    Check "launcher warns about local modifications" (
        $launcherText -match 'Show-LocalModificationWarning' -and
        $launcherText -match 'Local source modifications detected' -and
        $launcherText -match 'local-modifications' -and
        $launcherText -match 'not a separate version'
    )
    Check "launcher self-checks startup sources and recovers" (
        $launcherText -match 'Resolve-LauncherStartupSources' -and
        $launcherText -match '--self-check' -and
        $launcherText -match 'Invoke-LocalModificationRecovery' -and
        $launcherText -match 'exit 90'
    )

    # ---- OpenCode resolution -------------------------------------------------
    $openCodePinMatch = [regex]::Match(
        $launcherText, '\$script:OpenCodeVersion\s*=\s*"([^"]+)"'
    )
    $openCodePin = if ($openCodePinMatch.Success) {
        $openCodePinMatch.Groups[1].Value
    } else {
        ""
    }
    Check "launcher pins OpenCode v2.5.1" ($openCodePin -eq "2.5.1") $openCodePin

    $fakeExe = Join-Path $base "fake-opencode.exe"
    $fakeSource = Join-Path $base "fake-opencode.cs"
    Write-TextFile $fakeSource @'
using System;
class OpenCodeFake {
    static int Main(string[] args) {
        try {
            string ver = Environment.GetEnvironmentVariable("FAKE_OPENCODE_VERSION");
            if (string.IsNullOrEmpty(ver)) {
                string side = System.Reflection.Assembly.GetExecutingAssembly().Location + ".ver";
                if (System.IO.File.Exists(side)) {
                    ver = System.IO.File.ReadAllText(side).Trim();
                }
            }
            if (!string.IsNullOrEmpty(ver)) {
                Console.WriteLine("opencode v" + ver);
                return 0;
            }
        } catch {}
        return 1;
    }
}
'@
    $fakeBuilt = $false
    try {
        Add-Type -TypeDefinition (Get-Content -Raw -LiteralPath $fakeSource) `
            -OutputType ConsoleApplication -OutputAssembly $fakeExe -ErrorAction Stop
        $fakeBuilt = Test-Path -LiteralPath $fakeExe -PathType Leaf
    } catch {
        $fakeBuilt = $false
    }
    Check "OpenCode test stub compiles" $fakeBuilt

    if ($fakeBuilt) {
        $savedRoot = $script:Root
        $savedTools = $script:Tools
        $savedOpenCodeVersion = $script:OpenCodeVersion
        $savedPath = $env:PATH
        $savedFakeEnv = $env:FAKE_OPENCODE_VERSION
        $savedWarnFunction = (Get-Item Function:\Write-Warn).ScriptBlock
        $savedStepFunction = (Get-Item Function:\Write-Step).ScriptBlock
        try {
            Remove-Item Env:\FAKE_OPENCODE_VERSION -ErrorAction SilentlyContinue
            $script:OpenCodeVersion = $openCodePin
            $script:Root = $base
            $script:Tools = Join-Path $base "opencode-tools"
            $script:OpenCodeWarnings = New-Object System.Collections.ArrayList
            function Write-Warn { param([string]$Message) [void]$script:OpenCodeWarnings.Add([string]$Message) }
            function Write-Step { param([string]$Message) }
            function Fail { param([string]$Message) throw ("LAUNCHER_FAIL: " + $Message) }
            function Write-FakeOpenCode {
                param([string]$Path, [string]$Version)
                $parent = Split-Path -Parent $Path
                if ($parent) { New-Item -ItemType Directory -Force -Path $parent | Out-Null }
                Copy-Item -LiteralPath $fakeExe -Destination $Path -Force
                if ($Version) {
                    Write-TextFile ($Path + ".ver") $Version
                } else {
                    Remove-Item -LiteralPath ($Path + ".ver") -Force -ErrorAction SilentlyContinue
                }
            }

            $versionProbe = Join-Path $base "opencode-version-probe.exe"
            Write-FakeOpenCode $versionProbe "9.9.9"
            $probedVersion = Get-OpenCodeVersion $versionProbe
            Check "OpenCode version probing reads --version" (
                $probedVersion -eq "9.9.9" -and
                $null -eq (Get-OpenCodeVersion (Join-Path $base "missing-opencode.exe"))
            ) ([string]$probedVersion)

            # Install-OpenCode itself: staging, version check, versioned target.
            $script:FakeDownloadCalls = 0
            $script:FakeExpandCalls = 0
            $script:FakeExpandVersion = $openCodePin
            function Save-Download {
                param([string]$Url, [string]$Destination)
                $script:FakeDownloadCalls++
                $parent = Split-Path -Parent $Destination
                if ($parent) { New-Item -ItemType Directory -Force -Path $parent | Out-Null }
                [IO.File]::WriteAllBytes($Destination, [byte[]](1, 2, 3))
            }
            function Get-SumForAsset {
                param([string]$Url, [string]$Asset)
                return ("0" * 64)
            }
            function Assert-Sha256 {
                param([string]$Path, [string]$Expected, [string]$Label)
                if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) {
                    throw "missing download $Path"
                }
            }
            function Expand-Zip {
                param([string]$Zip, [string]$Destination)
                $script:FakeExpandCalls++
                if (Test-Path -LiteralPath $Destination) {
                    Remove-Item -LiteralPath $Destination -Recurse -Force
                }
                New-Item -ItemType Directory -Force -Path $Destination | Out-Null
                $stagedExe = Join-Path $Destination "opencode.exe"
                Copy-Item -LiteralPath $fakeExe -Destination $stagedExe -Force
                Write-TextFile ($stagedExe + ".ver") $script:FakeExpandVersion
            }

            $installRoot = Join-Path $base "opencode-install"
            $script:Tools = $installRoot
            $env:FAKE_OPENCODE_VERSION = $openCodePin
            $installResult = ""
            $installError = ""
            try {
                $installResult = Install-OpenCode
            } catch {
                $installError = $_.Exception.Message
            }
            $expectedInstall = Join-Path $installRoot (
                "opencode\opencode-" + $openCodePin + ".exe"
            )
            Check "OpenCode download installs a version-named pinned binary" (
                $installResult -eq $expectedInstall -and
                (Test-Path -LiteralPath $expectedInstall -PathType Leaf) -and
                (Get-OpenCodeVersion $expectedInstall) -eq $openCodePin -and
                $script:FakeDownloadCalls -eq 1 -and $script:FakeExpandCalls -eq 1 -and
                -not (Test-Path -LiteralPath (Join-Path $installRoot "downloads\opencode-windows-x64.zip"))
            ) ("result=$installResult error=$installError")

            $badInstallRoot = Join-Path $base "opencode-install-bad"
            $script:Tools = $badInstallRoot
            $script:FakeExpandVersion = "2.3.2"
            $env:FAKE_OPENCODE_VERSION = "2.3.2"
            $wrongRejected = $false
            $wrongMessage = ""
            try {
                $null = Install-OpenCode
            } catch {
                $wrongRejected = $true
                $wrongMessage = $_.Exception.Message
            }
            $badTarget = Join-Path $badInstallRoot (
                "opencode\opencode-" + $openCodePin + ".exe"
            )
            Check "OpenCode installer rejects a mismatched downloaded version" (
                $wrongRejected -and
                $wrongMessage -match 'reported version 2\.3\.2, expected 2\.5\.1' -and
                -not (Test-Path -LiteralPath $badTarget)
            ) $wrongMessage

            Remove-Item Env:\FAKE_OPENCODE_VERSION -ErrorAction SilentlyContinue

            # Resolution order: vendor -> pinned cache/download -> stale cache -> PATH.
            $script:InstallCalls = 0
            $script:InstallMode = "success"
            function Install-OpenCode {
                param([string]$Version = $script:OpenCodeVersion)
                $script:InstallCalls++
                if ($script:InstallMode -eq "fail") { throw "simulated offline" }
                $dir = Join-Path $script:Tools "opencode"
                New-Item -ItemType Directory -Force -Path $dir | Out-Null
                $target = Join-Path $dir ("opencode-" + $Version + ".exe")
                Write-FakeOpenCode $target $Version
                return $target
            }

            $resRoot = Join-Path $base "opencode-resolve"
            $resTools = Join-Path $resRoot "runtime-tools"
            $resPath = Join-Path $resRoot "path-bin"
            $vendorFile = Join-Path $resRoot "vendor\opencode\opencode.exe"
            $legacyCache = Join-Path $resTools "opencode\opencode.exe"
            $versionedCache = Join-Path $resTools ("opencode\opencode-" + $openCodePin + ".exe")
            $pathFile = Join-Path $resPath "opencode.exe"
            Write-FakeOpenCode $pathFile "2.6.7"
            $script:Root = $resRoot
            $script:Tools = $resTools
            $env:PATH = $resPath + ";" + $savedPath

            Write-FakeOpenCode $vendorFile "9.9.9"
            Write-FakeOpenCode $versionedCache $openCodePin
            $script:InstallCalls = 0
            $script:InstallMode = "fail"
            $script:OpenCodeWarnings.Clear()
            $vendorResolved = Resolve-OpenCode
            Check "OpenCode resolution prefers vendor over pinned cache" (
                $vendorResolved -eq $vendorFile -and $script:InstallCalls -eq 0 -and
                (($script:OpenCodeWarnings -join "`n") -match 'vendor\\opencode.*reports v9\.9\.9.*expected pinned v2\.5\.1')
            ) $vendorResolved

            Remove-Item -LiteralPath $vendorFile -Force
            $script:InstallCalls = 0
            $script:OpenCodeWarnings.Clear()
            $pinnedResolved = Resolve-OpenCode
            Check "OpenCode pinned cache wins over PATH without downloading" (
                $pinnedResolved -eq $versionedCache -and $script:InstallCalls -eq 0 -and
                $script:OpenCodeWarnings.Count -eq 0
            ) $pinnedResolved

            Remove-Item -LiteralPath $versionedCache -Force
            Remove-Item -LiteralPath ($versionedCache + ".ver") -Force -ErrorAction SilentlyContinue
            Write-FakeOpenCode $legacyCache $openCodePin
            $script:InstallCalls = 0
            $legacyPinnedResolved = Resolve-OpenCode
            Check "OpenCode accepts a legacy cached binary at the pinned version" (
                $legacyPinnedResolved -eq $legacyCache -and $script:InstallCalls -eq 0
            ) $legacyPinnedResolved

            Write-FakeOpenCode $legacyCache "2.3.2"
            $script:InstallCalls = 0
            $script:InstallMode = "success"
            $script:OpenCodeWarnings.Clear()
            $upgraded = Resolve-OpenCode
            Check "Stale OpenCode cache downloads the pinned build ahead of PATH" (
                $upgraded -eq $versionedCache -and $script:InstallCalls -eq 1 -and
                (Test-Path -LiteralPath $versionedCache -PathType Leaf) -and
                (Get-OpenCodeVersion $upgraded) -eq $openCodePin -and
                $upgraded -ne $pathFile
            ) $upgraded

            Remove-Item -LiteralPath $versionedCache -Force
            Remove-Item -LiteralPath ($versionedCache + ".ver") -Force -ErrorAction SilentlyContinue
            $script:InstallCalls = 0
            $script:InstallMode = "fail"
            $script:OpenCodeWarnings.Clear()
            $staleFallback = Resolve-OpenCode
            $staleWarnings = $script:OpenCodeWarnings -join "`n"
            Check "Failed pinned download falls back to cached OpenCode before PATH" (
                $staleFallback -eq $legacyCache -and $script:InstallCalls -eq 1 -and
                $staleWarnings -match 'Could not download pinned OpenCode v2\.5\.1: simulated offline' -and
                $staleWarnings -match 'Using cached OpenCode v2\.3\.2'
            ) $staleFallback

            Remove-Item -LiteralPath $legacyCache -Force
            Remove-Item -LiteralPath ($legacyCache + ".ver") -Force -ErrorAction SilentlyContinue
            $script:InstallCalls = 0
            $script:OpenCodeWarnings.Clear()
            $pathResolved = Resolve-OpenCode
            $pathWarnings = $script:OpenCodeWarnings -join "`n"
            Check "Failed pinned download without cache falls back to PATH" (
                $pathResolved -eq $pathFile -and $script:InstallCalls -eq 1 -and
                $pathWarnings -match 'Falling back to PATH opencode \(2\.6\.7\)'
            ) $pathResolved

            $emptyPath = Join-Path $resRoot "empty-path"
            New-Item -ItemType Directory -Force -Path $emptyPath | Out-Null
            $env:PATH = $emptyPath
            $script:InstallCalls = 0
            $missingFailed = $false
            $missingMessage = ""
            try {
                $null = Resolve-OpenCode
            } catch {
                $missingFailed = $true
                $missingMessage = [string]$_.Exception.Message
            }
            Check "Missing OpenCode and failed download report an error" (
                $missingFailed -and
                $missingMessage -match 'LAUNCHER_FAIL: OpenCode is not available: simulated offline'
            ) $missingMessage

            # ---- First-run choice, persistence, recommendation prompts -------
            $script:OpenCodeRecommendedNote = "tested with Computer Use and shows free-tier limit reset times"
            $script:OpenCodeKnownGood = @(
                [pscustomobject]@{ Version = "2.5.1"; Note = "recommended; tested with 46 MCP tools; shows free-tier reset times" }
                [pscustomobject]@{ Version = "2.3.2"; Note = "previous tested pin; 46 MCP tools" }
            )
            $script:AvailableOpenCodeVersions = @("2.5.1", "2.3.2", "2.5.2", "2.6.2")
            $script:VersionInstallCalls = New-Object System.Collections.ArrayList

            Check "Windows OpenCode version normalization accepts v-prefixed semver and rejects junk" (
                (Normalize-OpenCodeVersion "v2.5.1") -eq "2.5.1" -and
                (Normalize-OpenCodeVersion " 2.6.2-rc.1+build ") -eq "2.6.2-rc.1+build" -and
                $null -eq (Normalize-OpenCodeVersion "2.5") -and
                $null -eq (Normalize-OpenCodeVersion "latest")
            )

            function Install-OpenCode {
                param([string]$Version = $script:OpenCodeVersion)
                [void]$script:VersionInstallCalls.Add([pscustomobject]@{
                    Tools = [string]$script:Tools
                    Version = [string]$Version
                })
                if ($script:AvailableOpenCodeVersions -notcontains $Version) {
                    throw "simulated unavailable release v$Version"
                }
                $dir = Join-Path $script:Tools "opencode"
                New-Item -ItemType Directory -Force -Path $dir | Out-Null
                $target = Join-Path $dir ("opencode-" + $Version + ".exe")
                Write-FakeOpenCode $target $Version
                return $target
            }

            $script:AskQueue = New-Object System.Collections.Queue
            $script:AskPrompts = New-Object System.Collections.ArrayList
            $script:AskUnexpected = $false
            $AskFn = {
                param([string]$PromptText)
                [void]$script:AskPrompts.Add([string]$PromptText)
                if ($script:AskQueue.Count -eq 0) {
                    $script:AskUnexpected = $true
                    throw "unexpected prompt: $PromptText"
                }
                return [string]$script:AskQueue.Dequeue()
            }
            $RejectAsk = {
                param([string]$PromptText)
                $script:AskUnexpected = $true
                throw "unexpected prompt: $PromptText"
            }
            function Set-AskAnswers {
                param([string[]]$Answers)
                $script:AskQueue.Clear()
                $script:AskPrompts.Clear()
                $script:AskUnexpected = $false
                foreach ($answer in @($Answers)) {
                    $script:AskQueue.Enqueue([string]$answer)
                }
            }
            function Read-ChoiceState {
                param([string]$ToolsDir)
                return (Get-Content -LiteralPath (Join-Path $ToolsDir "opencode-choice.json") -Raw -Encoding UTF8 | ConvertFrom-Json)
            }
            function Get-ChoiceHistory {
                param($State)
                return ,@($State.history)
            }
            function New-SeededChoice {
                param(
                    [string]$ToolsDir,
                    [string]$Version = "2.3.2",
                    [string]$Seen = "2.4.0"
                )
                $script:Tools = $ToolsDir
                $state = New-OpenCodePreference -Version $Version -Source "version" -Action "select"
                $history = @($state.history)
                $history[$history.Count - 1].recommended = $Seen
                $state.seenRecommended = $Seen
                $state.history = @($history)
                $null = Save-OpenCodePreference $state
                Write-FakeOpenCode (Join-Path $ToolsDir ("opencode\opencode-" + $Version + ".exe")) $Version
            }

            # Default Enter selects the recommended version.
            $toolsRecommended = Join-Path $base "choice-recommended"
            $script:Root = $resRoot
            $script:Tools = $toolsRecommended
            $env:PATH = $emptyPath
            $script:OpenCodeWarnings.Clear()
            Set-AskAnswers @(" ")
            $binaryRecommended = Resolve-OpenCodeForLaunch -Interactive -Ask $AskFn
            $stateRecommended = Read-ChoiceState $toolsRecommended
            $histRecommended = Get-ChoiceHistory $stateRecommended
            $expectedRecommended = Join-Path $toolsRecommended "opencode\opencode-2.5.1.exe"
            Check "Windows first-run default selects and remembers the recommended version" (
                $binaryRecommended -eq $expectedRecommended -and
                (Get-OpenCodeVersion $binaryRecommended) -eq "2.5.1" -and
                $stateRecommended.version -eq "2.5.1" -and
                $stateRecommended.source -eq "version" -and
                $stateRecommended.seenRecommended -eq "2.5.1" -and
                $histRecommended.Count -eq 1 -and
                $histRecommended[0].action -eq "select" -and
                $histRecommended[0].to -eq "2.5.1" -and
                $script:AskPrompts.Count -gt 0 -and
                $script:AskPrompts[0] -match 'Select \[1\]' -and
                -not $script:AskUnexpected
            ) ("state=" + ($stateRecommended | ConvertTo-Json -Compress -Depth 5))

            # Tested older version option.
            $toolsOlder = Join-Path $base "choice-older"
            $script:Tools = $toolsOlder
            Set-AskAnswers @("2")
            $binaryOlder = Resolve-OpenCodeForLaunch -Interactive -Ask $AskFn
            $stateOlder = Read-ChoiceState $toolsOlder
            Check "Windows first-run menu can pick a tested older version" (
                (Get-OpenCodeVersion $binaryOlder) -eq "2.3.2" -and
                $stateOlder.version -eq "2.3.2" -and
                $stateOlder.source -eq "version" -and
                -not $script:AskUnexpected
            ) ([string]$binaryOlder)

            # PATH option appears when opencode is on PATH and is remembered.
            $toolsPath = Join-Path $base "choice-path"
            $script:Tools = $toolsPath
            $env:PATH = $resPath + ";" + $savedPath
            $script:OpenCodeWarnings.Clear()
            $installsBeforePath = $script:VersionInstallCalls.Count
            Set-AskAnswers @("3")
            $binaryPathChoice = Resolve-OpenCodeForLaunch -Interactive -Ask $AskFn
            $statePath = Read-ChoiceState $toolsPath
            Check "Windows first-run menu detects PATH opencode and remembers it" (
                $binaryPathChoice -eq $pathFile -and
                $script:VersionInstallCalls.Count -eq $installsBeforePath -and
                $statePath.source -eq "path" -and
                $statePath.path -eq $pathFile -and
                $statePath.version -eq "2.6.7" -and
                -not $script:AskUnexpected
            ) ("state=" + ($statePath | ConvertTo-Json -Compress -Depth 5))
            $pathHistoryCount = (Get-ChoiceHistory $statePath).Count
            Set-AskAnswers @()
            $binaryPathAgain = Resolve-OpenCodeForLaunch -Interactive -Ask $RejectAsk
            $statePathAgain = Read-ChoiceState $toolsPath
            Check "Windows saved PATH choice is reused without prompting or reinstalling" (
                $binaryPathAgain -eq $pathFile -and
                $script:VersionInstallCalls.Count -eq $installsBeforePath -and
                (Get-ChoiceHistory $statePathAgain).Count -eq $pathHistoryCount -and
                -not $script:AskUnexpected
            ) ([string]$binaryPathAgain)

            # Invalid menu choice warns and re-asks.
            $env:PATH = $emptyPath
            $toolsRetry = Join-Path $base "choice-retry"
            $script:Tools = $toolsRetry
            $script:OpenCodeWarnings.Clear()
            Set-AskAnswers @("99", "0", "1")
            $binaryRetry = Resolve-OpenCodeForLaunch -Interactive -Ask $AskFn
            $retryWarnings = $script:OpenCodeWarnings -join "`n"
            Check "Windows invalid first-run menu choice warns and re-asks" (
                (Get-OpenCodeVersion $binaryRetry) -eq "2.5.1" -and
                $script:AskPrompts.Count -eq 3 -and
                $retryWarnings -match "Invalid choice '99'" -and
                $retryWarnings -match "Invalid choice '0'" -and
                -not $script:AskUnexpected
            ) $retryWarnings

            # Custom version: invalid format, unavailable release, then success.
            $toolsCustom = Join-Path $base "choice-custom"
            $script:Tools = $toolsCustom
            $script:OpenCodeWarnings.Clear()
            Set-AskAnswers @("3", "banana", "2.5", "9.9.8", "v2.6.2")
            $binaryCustom = Resolve-OpenCodeForLaunch -Interactive -Ask $AskFn
            $stateCustom = Read-ChoiceState $toolsCustom
            $customWarnings = $script:OpenCodeWarnings -join "`n"
            Check "Windows custom version rejects bad format and unavailable releases, then retries" (
                (Get-OpenCodeVersion $binaryCustom) -eq "2.6.2" -and
                $stateCustom.version -eq "2.6.2" -and
                $stateCustom.source -eq "version" -and
                (Get-ChoiceHistory $stateCustom).Count -eq 1 -and
                $customWarnings -match "'banana' is not a valid version" -and
                $customWarnings -match "'2.5' is not a valid version" -and
                $customWarnings -match 'Could not install OpenCode v9\.9\.8' -and
                $customWarnings -match 'simulated unavailable release v9\.9\.8' -and
                -not $script:AskUnexpected
            ) $customWarnings
            $customHistoryCount = (Get-ChoiceHistory $stateCustom).Count
            $installsBeforeReuse = $script:VersionInstallCalls.Count
            Set-AskAnswers @()
            $binaryCustomAgain = Resolve-OpenCodeForLaunch -Interactive -Ask $RejectAsk
            $binaryCustomSilent = Resolve-OpenCodeForLaunch -Ask $RejectAsk
            $stateCustomAgain = Read-ChoiceState $toolsCustom
            Check "Windows saved custom version is reused without prompting or reinstalling" (
                $binaryCustomAgain -eq $binaryCustom -and
                $binaryCustomSilent -eq $binaryCustom -and
                (Get-OpenCodeVersion $binaryCustomAgain) -eq "2.6.2" -and
                $script:VersionInstallCalls.Count -eq $installsBeforeReuse -and
                (Get-ChoiceHistory $stateCustomAgain).Count -eq $customHistoryCount -and
                -not $script:AskUnexpected
            ) ([string]$binaryCustomAgain)

            # Blank custom input returns to the menu.
            $toolsBlank = Join-Path $base "choice-blank"
            $script:Tools = $toolsBlank
            Set-AskAnswers @("3", " ", "1")
            $binaryBlank = Resolve-OpenCodeForLaunch -Interactive -Ask $AskFn
            $stateBlank = Read-ChoiceState $toolsBlank
            Check "Windows blank custom version returns to the first-run menu" (
                (Get-OpenCodeVersion $binaryBlank) -eq "2.5.1" -and
                $stateBlank.version -eq "2.5.1" -and
                (($script:AskPrompts -join "`n") -match 'Version \(blank to go back\)') -and
                -not $script:AskUnexpected
            ) ([string]$stateBlank.version)

            # Explicit -OpenCodeVersion switch and failure handling.
            $script:Tools = $toolsCustom
            $script:OpenCodeWarnings.Clear()
            Set-AskAnswers @()
            $binarySwitch = Resolve-OpenCodeForLaunch -Interactive -RequestedVersion "v2.3.2" -Ask $RejectAsk
            $stateSwitch = Read-ChoiceState $toolsCustom
            $switchHistory = Get-ChoiceHistory $stateSwitch
            Check "Windows explicit OpenCode version switches, saves, and appends history" (
                (Get-OpenCodeVersion $binarySwitch) -eq "2.3.2" -and
                $stateSwitch.version -eq "2.3.2" -and
                $stateSwitch.seenRecommended -eq "2.5.1" -and
                $switchHistory.Count -eq $customHistoryCount + 1 -and
                $switchHistory[$switchHistory.Count - 1].action -eq "switch" -and
                $switchHistory[$switchHistory.Count - 1].from -eq "2.6.2" -and
                $switchHistory[$switchHistory.Count - 1].to -eq "2.3.2" -and
                -not $script:AskUnexpected
            ) ([string]$stateSwitch.version)
            $invalidSwitchFailed = $false
            try {
                $null = Resolve-OpenCodeForLaunch -Interactive -RequestedVersion "latest" -Ask $RejectAsk
            } catch {
                $invalidSwitchFailed = ([string]$_.Exception.Message) -match 'LAUNCHER_FAIL: Invalid OpenCode version'
            }
            $unavailableSwitchFailed = $false
            try {
                $null = Resolve-OpenCodeForLaunch -Interactive -RequestedVersion "9.9.7" -Ask $RejectAsk
            } catch {
                $unavailableSwitchFailed = ([string]$_.Exception.Message) -match 'LAUNCHER_FAIL: Could not install OpenCode v9\.9\.7'
            }
            $stateAfterBadSwitches = Read-ChoiceState $toolsCustom
            Check "Windows invalid or unavailable explicit version fails without changing saved choice" (
                $invalidSwitchFailed -and $unavailableSwitchFailed -and
                $stateAfterBadSwitches.version -eq "2.3.2" -and
                (Get-ChoiceHistory $stateAfterBadSwitches).Count -eq $customHistoryCount + 1
            ) ("invalid=$invalidSwitchFailed unavailable=$unavailableSwitchFailed version=$($stateAfterBadSwitches.version)")

            # Non-interactive first run writes no state; env suppresses prompts.
            $toolsSilent = Join-Path $base "choice-silent"
            $script:Tools = $toolsSilent
            $binarySilent = Resolve-OpenCodeForLaunch -Ask $RejectAsk
            Check "Windows non-interactive first run skips the chooser and writes no preference" (
                (Get-OpenCodeVersion $binarySilent) -eq "2.5.1" -and
                -not (Test-Path -LiteralPath (Join-Path $toolsSilent "opencode-choice.json")) -and
                -not $script:AskUnexpected
            ) ([string]$binarySilent)
            $savedNoPromptEnv = $env:COMPUTER_USE_NO_OPENCODE_PROMPT
            $env:COMPUTER_USE_NO_OPENCODE_PROMPT = "1"
            try {
                $toolsNoPrompt = Join-Path $base "choice-no-prompt"
                $script:Tools = $toolsNoPrompt
                $binaryNoPrompt = Resolve-OpenCodeForLaunch -Interactive -Ask $RejectAsk
                Check "Windows COMPUTER_USE_NO_OPENCODE_PROMPT suppresses the chooser" (
                    (Get-OpenCodeVersion $binaryNoPrompt) -eq "2.5.1" -and
                    -not (Test-Path -LiteralPath (Join-Path $toolsNoPrompt "opencode-choice.json")) -and
                    -not $script:AskUnexpected
                ) ([string]$binaryNoPrompt)
            } finally {
                if ($null -eq $savedNoPromptEnv) {
                    Remove-Item Env:\COMPUTER_USE_NO_OPENCODE_PROMPT -ErrorAction SilentlyContinue
                } else {
                    $env:COMPUTER_USE_NO_OPENCODE_PROMPT = $savedNoPromptEnv
                }
            }

            # Recommendation change: decline is remembered for that version only.
            $toolsDecline = Join-Path $base "choice-decline"
            New-SeededChoice -ToolsDir $toolsDecline
            $script:Tools = $toolsDecline
            $script:OpenCodeWarnings.Clear()
            Set-AskAnswers @("n")
            $binaryDeclined = Resolve-OpenCodeForLaunch -Interactive -Ask $AskFn
            $stateDeclined = Read-ChoiceState $toolsDecline
            $declinedHistory = Get-ChoiceHistory $stateDeclined
            Check "Windows changed recommendation prompts once and remembers a decline" (
                (Get-OpenCodeVersion $binaryDeclined) -eq "2.3.2" -and
                (($script:AskPrompts -join "`n") -match 'Switch to v2\.5\.1\? \[y/N\]') -and
                $stateDeclined.version -eq "2.3.2" -and
                $stateDeclined.seenRecommended -eq "2.5.1" -and
                (@($stateDeclined.declinedRecommended) -contains "2.5.1") -and
                $declinedHistory[$declinedHistory.Count - 1].action -eq "decline" -and
                $declinedHistory[$declinedHistory.Count - 1].from -eq "2.3.2" -and
                $declinedHistory[$declinedHistory.Count - 1].to -eq "2.3.2" -and
                -not $script:AskUnexpected
            ) ("state=" + ($stateDeclined | ConvertTo-Json -Compress -Depth 5))
            $declinedHistoryCount = $declinedHistory.Count
            Set-AskAnswers @()
            $binaryDeclinedAgain = Resolve-OpenCodeForLaunch -Interactive -Ask $RejectAsk
            $stateDeclinedAgain = Read-ChoiceState $toolsDecline
            Check "Windows declined recommendation is not asked again on later launches" (
                (Get-OpenCodeVersion $binaryDeclinedAgain) -eq "2.3.2" -and
                (Get-ChoiceHistory $stateDeclinedAgain).Count -eq $declinedHistoryCount -and
                -not $script:AskUnexpected
            ) ([string]$binaryDeclinedAgain)

            # Accepting recommendation switches.
            $toolsAccept = Join-Path $base "choice-accept"
            New-SeededChoice -ToolsDir $toolsAccept
            $script:Tools = $toolsAccept
            $script:OpenCodeWarnings.Clear()
            Set-AskAnswers @("y")
            $binaryAccepted = Resolve-OpenCodeForLaunch -Interactive -Ask $AskFn
            $stateAccepted = Read-ChoiceState $toolsAccept
            $acceptedHistory = Get-ChoiceHistory $stateAccepted
            Check "Windows accepting a changed recommendation installs and remembers it" (
                (Get-OpenCodeVersion $binaryAccepted) -eq "2.5.1" -and
                $stateAccepted.version -eq "2.5.1" -and
                $stateAccepted.source -eq "version" -and
                $stateAccepted.seenRecommended -eq "2.5.1" -and
                $acceptedHistory[$acceptedHistory.Count - 1].action -eq "switch" -and
                $acceptedHistory[$acceptedHistory.Count - 1].from -eq "2.3.2" -and
                $acceptedHistory[$acceptedHistory.Count - 1].to -eq "2.5.1" -and
                -not $script:AskUnexpected
            ) ([string]$stateAccepted.version)

            # Failed recommendation install keeps choice and asks again later.
            $toolsRecFail = Join-Path $base "choice-rec-fail"
            New-SeededChoice -ToolsDir $toolsRecFail
            $script:Tools = $toolsRecFail
            $script:OpenCodeWarnings.Clear()
            $script:AvailableOpenCodeVersions = @($script:AvailableOpenCodeVersions | Where-Object { $_ -ne "2.5.1" })
            try {
                Set-AskAnswers @("y")
                $binaryRecFailed = Resolve-OpenCodeForLaunch -Interactive -Ask $AskFn
                $stateRecFailed = Read-ChoiceState $toolsRecFail
                $recFailWarnings = $script:OpenCodeWarnings -join "`n"
                $recFailOk = (
                    (Get-OpenCodeVersion $binaryRecFailed) -eq "2.3.2" -and
                    $stateRecFailed.version -eq "2.3.2" -and
                    $stateRecFailed.seenRecommended -eq "2.4.0" -and
                    (Get-ChoiceHistory $stateRecFailed).Count -eq 1 -and
                    $recFailWarnings -match 'Could not install recommended OpenCode v2\.5\.1'
                )
                $script:OpenCodeWarnings.Clear()
                Set-AskAnswers @("n")
                $binaryRecRetry = Resolve-OpenCodeForLaunch -Interactive -Ask $AskFn
                $stateRecRetry = Read-ChoiceState $toolsRecFail
                Check "Windows failed recommendation install keeps choice and asks again later" (
                    $recFailOk -and
                    (Get-OpenCodeVersion $binaryRecRetry) -eq "2.3.2" -and
                    (@($stateRecRetry.declinedRecommended) -contains "2.5.1") -and
                    -not $script:AskUnexpected
                ) $recFailWarnings
            } finally {
                $script:AvailableOpenCodeVersions = @("2.5.1", "2.3.2", "2.5.2", "2.6.2")
            }

            # Newer recommendation prompts again after an older decline.
            $toolsNewRec = Join-Path $base "choice-new-rec"
            New-SeededChoice -ToolsDir $toolsNewRec -Seen "2.5.1"
            $newRecState = Read-ChoiceState $toolsNewRec
            $newRecState.declinedRecommended = @("2.5.1")
            $null = Save-OpenCodePreference $newRecState
            $script:Tools = $toolsNewRec
            $savedRecommendation = $script:OpenCodeVersion
            $script:OpenCodeVersion = "2.5.2"
            try {
                $script:OpenCodeWarnings.Clear()
                Set-AskAnswers @("y")
                $binaryNewRec = Resolve-OpenCodeForLaunch -Interactive -Ask $AskFn
                $stateNewRec = Read-ChoiceState $toolsNewRec
                Check "Windows newer recommendation prompts again despite older decline" (
                    (Get-OpenCodeVersion $binaryNewRec) -eq "2.5.2" -and
                    $stateNewRec.version -eq "2.5.2" -and
                    $stateNewRec.seenRecommended -eq "2.5.2" -and
                    (@($stateNewRec.declinedRecommended) -contains "2.5.1") -and
                    (($script:AskPrompts -join "`n") -match 'Switch to v2\.5\.2\? \[y/N\]') -and
                    -not $script:AskUnexpected
                ) ([string]$stateNewRec.version)
            } finally {
                $script:OpenCodeVersion = $savedRecommendation
            }

            # vendor\ stays highest priority and is never modified.
            $toolsVendor = Join-Path $base "choice-vendor"
            New-SeededChoice -ToolsDir $toolsVendor -Version "2.6.2"
            $script:Tools = $toolsVendor
            $vendorChoiceBefore = Get-Content -LiteralPath (Join-Path $toolsVendor "opencode-choice.json") -Raw
            Write-FakeOpenCode $vendorFile "9.9.9"
            $script:OpenCodeWarnings.Clear()
            Set-AskAnswers @()
            $vendorChoice = Resolve-OpenCodeForLaunch -Interactive -RequestedVersion "2.3.2" -Ask $RejectAsk
            $vendorChoiceAfter = Get-Content -LiteralPath (Join-Path $toolsVendor "opencode-choice.json") -Raw
            Check "Windows vendor OpenCode wins over saved choice and explicit version without prompt" (
                $vendorChoice -eq $vendorFile -and
                $vendorChoiceAfter -eq $vendorChoiceBefore -and
                (($script:OpenCodeWarnings -join "`n") -match 'using the vendor copy') -and
                -not $script:AskUnexpected
            ) ([string]$vendorChoice)
            Remove-Item -LiteralPath $vendorFile -Force -ErrorAction SilentlyContinue
            Remove-Item -LiteralPath ($vendorFile + ".ver") -Force -ErrorAction SilentlyContinue

            # Corrupt preference is ignored and repaired by the chooser.
            $toolsCorrupt = Join-Path $base "choice-corrupt"
            New-Item -ItemType Directory -Force -Path $toolsCorrupt | Out-Null
            Write-TextFile (Join-Path $toolsCorrupt "opencode-choice.json") "{not json"
            $script:Tools = $toolsCorrupt
            $script:OpenCodeWarnings.Clear()
            Set-AskAnswers @("1")
            $binaryCorrupt = Resolve-OpenCodeForLaunch -Interactive -Ask $AskFn
            $stateCorrupt = Read-ChoiceState $toolsCorrupt
            Check "Windows corrupt preference warns, resets, and is repaired by the chooser" (
                (Get-OpenCodeVersion $binaryCorrupt) -eq "2.5.1" -and
                $stateCorrupt.version -eq "2.5.1" -and
                (($script:OpenCodeWarnings -join "`n") -match 'Could not read OpenCode preference') -and
                -not $script:AskUnexpected
            ) ($stateCorrupt.version)

            # Status shows recommendation, saved choice, and history.
            $savedStepBlock = (Get-Item Function:\Write-Step).ScriptBlock
            $script:StatusSteps = New-Object System.Collections.ArrayList
            function Write-Step { param([string]$Message) [void]$script:StatusSteps.Add([string]$Message) }
            try {
                $script:Tools = $toolsCustom
                $statusHistory = [string](Write-OpenCodeStatus 6>&1 | Out-String)
                $statusText = ($script:StatusSteps -join "`n") + "`n" + $statusHistory
                Check "Windows status prints OpenCode recommendation, saved choice, and history" (
                    $statusText -match 'OpenCode recommended: v2\.5\.1' -and
                    $statusText -match 'OpenCode tested: v2\.5\.1' -and
                    $statusText -match 'v2\.3\.2' -and
                    $statusText -match 'OpenCode choice: v2\.3\.2' -and
                    $statusText -match 'OpenCode history' -and
                    $statusText -match 'v2\.6\.2 -> v2\.3\.2'
                ) $statusText.Trim()
                $script:StatusSteps.Clear()
                $script:Tools = $toolsDecline
                $declinedHistoryText = [string](Write-OpenCodeStatus 6>&1 | Out-String)
                $declinedStatus = ($script:StatusSteps -join "`n") + "`n" + $declinedHistoryText
                Check "Windows status shows a declined recommendation without asking again" (
                    $declinedStatus -match 'OpenCode choice: v2\.3\.2' -and
                    $declinedStatus -notmatch 'New recommended OpenCode' -and
                    $declinedStatus -match 'decline\s+v2\.3\.2 -> v2\.3\.2'
                ) $declinedStatus.Trim()
            } finally {
                Set-Item Function:\Write-Step -Value $savedStepBlock
            }
        } finally {
            if ($null -eq $savedFakeEnv) {
                Remove-Item Env:\FAKE_OPENCODE_VERSION -ErrorAction SilentlyContinue
            } else {
                $env:FAKE_OPENCODE_VERSION = $savedFakeEnv
            }
            $env:PATH = $savedPath
            $script:Root = $savedRoot
            $script:Tools = $savedTools
            $script:OpenCodeVersion = $savedOpenCodeVersion
            Set-Item Function:\Write-Warn -Value $savedWarnFunction
            Set-Item Function:\Write-Step -Value $savedStepFunction
        }
    }

    $recoverScript = Join-Path $PSScriptRoot "Recover-Launcher.ps1"
    Check "standalone recovery script exists" (Test-Path -LiteralPath $recoverScript)
    $recoverTokens = $null
    $recoverErrors = $null
    if (Test-Path -LiteralPath $recoverScript) {
        [void][System.Management.Automation.Language.Parser]::ParseFile(
            $recoverScript, [ref]$recoverTokens, [ref]$recoverErrors
        )
    }
    Check "standalone recovery script parses" (
        ($null -ne $recoverErrors) -and ($recoverErrors.Count -eq 0)
    ) $(if ($recoverErrors -and $recoverErrors.Count -gt 0) { $recoverErrors[0].Message } else { "" })
    $recoverText = if (Test-Path -LiteralPath $recoverScript) {
        Get-Content -LiteralPath $recoverScript -Raw
    } else { "" }
    Check "standalone recovery backs up edits and restores release" (
        $recoverText -match 'local-modifications' -and
        $recoverText -match 'not a separate version' -and
        $recoverText -match 'SHA256SUMS' -and
        $recoverText -match 'last\.zip' -and
        $recoverText -notmatch '\.\s*\(Join-Path \$PSScriptRoot "update_lib\.ps1"\)'
    )
    $cmdText = Get-Content (Join-Path (Split-Path -Parent $PSScriptRoot) "Computer-Use.cmd") -Raw
    Check "cmd wrapper guards launcher syntax and retries after recovery" (
        $cmdText -match 'Parser\]::ParseFile' -and
        $cmdText -match 'Recover-Launcher\.ps1' -and
        $cmdText -match 'errorlevel 89' -and
        $cmdText -match 'goto run_launcher' -and
        $cmdText -match 'CU_RETRIED'
    )

    # Standalone recovery with no local changes must exit 2 without touching
    # the tree or needing the network.
    $noModRoot = Join-Path $base "recover-nomod"
    New-Item -ItemType Directory -Path (Join-Path $noModRoot "scripts") -Force | Out-Null
    Copy-Item -LiteralPath $recoverScript -Destination (Join-Path $noModRoot "scripts\Recover-Launcher.ps1") -Force
    Write-TextFile (Join-Path $noModRoot "VERSION") "1.0.0`n"
    $noModManifest = New-UpdateManifest -Root $noModRoot -Version "1.0.0" `
        -Repo "test/repo" -Paths @("scripts/Recover-Launcher.ps1", "VERSION")
    Write-TextFile (Join-Path $noModRoot "manifest.json") (($noModManifest | ConvertTo-Json -Depth 8) + "`n")
    $noModOut = Join-Path $base "recover-nomod.out.txt"
    $noModErr = Join-Path $base "recover-nomod.err.txt"
    $noModProcess = Start-Process powershell -ArgumentList @(
        "-NoProfile", "-ExecutionPolicy", "Bypass",
        "-File", "`"$(Join-Path $noModRoot 'scripts\Recover-Launcher.ps1')`""
    ) -RedirectStandardOutput $noModOut -RedirectStandardError $noModErr -PassThru -Wait
    $noModText = ""
    if (Test-Path -LiteralPath $noModOut) { $noModText = Get-Content -LiteralPath $noModOut -Raw }
    Check "standalone recovery skips clean tree with exit 2" (
        $noModProcess.ExitCode -eq 2 -and $noModText -match 'No local source modifications'
    ) "code $($noModProcess.ExitCode): $noModText"

    # The interactive countdown is exercised manually; this proves the
    # redirected-input branch stays fast so scripted launches never hang.
    $warningText = $warningAst.Extent.Text
    Check "countdown defaults to four seconds" ($warningText -match '\[int\]\$Seconds = 4')
    Check "countdown accepts any key" (
        $warningText -match 'KeyAvailable' -and $warningText -match 'ReadKey'
    )
    Check "countdown detects redirected input" ($warningText -match 'IsInputRedirected')

    $warningProbe = Join-Path $base "warning_probe.ps1"
    $warningOut = Join-Path $base "warning.out.txt"
    $warningErr = Join-Path $base "warning.err.txt"
    $emptyInput = Join-Path $base "empty.stdin.txt"
    Set-Content -Path $emptyInput -Value "" -Encoding ascii
    $probeLines = @(
        'function Write-Step { param([string]$Message) Write-Host "  $Message" }',
        '$readOnlyMode = $false',
        '$runDirectory = "C:\probe"',
        $warningText,
        '$start = Get-Date',
        'Show-ComputerUseWarning -Seconds 4',
        '$elapsed = ((Get-Date) - $start).TotalSeconds',
        'Write-Host ("ELAPSED={0:N2}" -f $elapsed)'
    )
    Set-Content -Path $warningProbe -Value ($probeLines -join "`n") -Encoding utf8
    $warningProcess = Start-Process powershell -ArgumentList @(
        "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", "`"$warningProbe`""
    ) -RedirectStandardInput $emptyInput -RedirectStandardOutput $warningOut `
        -RedirectStandardError $warningErr -PassThru -Wait
    $warningOutput = if (Test-Path $warningOut) {
        Get-Content $warningOut -Raw
    } else {
        ""
    }
    Check "countdown probe exits cleanly" ($warningProcess.ExitCode -eq 0) "code $($warningProcess.ExitCode)"
    Check "countdown skips redirected input" ($warningOutput -match "Non-interactive launch")
    $elapsedMatch = [regex]::Match($warningOutput, "ELAPSED=([0-9.]+)")
    $elapsedSeconds = if ($elapsedMatch.Success) {
        [double]::Parse($elapsedMatch.Groups[1].Value, [Globalization.CultureInfo]::InvariantCulture)
    } else {
        999
    }
    Check "countdown skip is immediate" ($elapsedSeconds -lt 2) ("{0:N2}s" -f $elapsedSeconds)

    # Private VC++ runtime provisioning: no system-wide install, no admin.
    Check "launcher provisions the private VC++ runtime in .runtime" (
        $launcherText -match 'function Install-LocalVcRuntime' -and
        $launcherText -match 'function Expand-VcRedistBundle' -and
        $launcherText -match 'function Repair-LocalVcRuntime' -and
        $launcherText -match 'vcredist\\x64' -and
        $launcherText -match 'no system install' -and
        $launcherText -match 'Test-MicrosoftSignedFile'
    )

    $cabBytes = New-Object byte[] 2000
    $cabSig = [byte[]](0x4D, 0x53, 0x43, 0x46)
    foreach ($spec in @(@(100, 200), @(300, 900), @(1400, 5000))) {
        $off = [int]$spec[0]
        $len = [int]$spec[1]
        [Array]::Copy($cabSig, 0, $cabBytes, $off, 4)
        [BitConverter]::GetBytes([uint32]$len).CopyTo($cabBytes, $off + 8)
        [BitConverter]::GetBytes([uint32]44).CopyTo($cabBytes, $off + 16)
        $cabBytes[$off + 24] = 3
        $cabBytes[$off + 25] = 1
    }
    $foundCab = Find-BundleCabinet -Bytes $cabBytes
    Check "bundle cabinet finder picks the largest valid cabinet" (
        $foundCab -and $foundCab.Offset -eq 300 -and $foundCab.Size -eq 900
    ) $(if ($foundCab) { "offset=$($foundCab.Offset) size=$($foundCab.Size)" } else { "none" })
    $truncatedBytes = [byte[]]$cabBytes[0..1100]
    $truncatedCab = Find-BundleCabinet -Bytes $truncatedBytes
    Check "bundle cabinet finder ignores missing or truncated cabinets" (
        ($null -eq (Find-BundleCabinet -Bytes (New-Object byte[] 400))) -and
        $truncatedCab -and $truncatedCab.Offset -eq 100 -and $truncatedCab.Size -eq 200
    ) $(if ($truncatedCab) { "offset=$($truncatedCab.Offset) size=$($truncatedCab.Size)" } else { "none" })

    $signedProbe = Join-Path $env:WINDIR "System32\expand.exe"
    $unsignedProbe = Join-Path $base "unsigned-probe.txt"
    Set-Content -Path $unsignedProbe -Value "not signed" -Encoding ascii
    Check "Microsoft signature check accepts an official binary" (Test-MicrosoftSignedFile $signedProbe)
    Check "Microsoft signature check rejects an unsigned file" (-not (Test-MicrosoftSignedFile $unsignedProbe))

    $vcRoot = Join-Path $base "vc-runtime"
    $vcTools = Join-Path $vcRoot "tools"
    $vcHome = Join-Path $vcTools "python\cpython-3.12.13-windows-x86_64-none"
    $vcVenv = Join-Path $vcRoot "venv"
    New-Item -ItemType Directory -Force -Path $vcHome, $vcVenv | Out-Null
    Write-TextFile (Join-Path $vcVenv "pyvenv.cfg") "home = $vcHome`nversion_info = 3.12`n"
    $managedTargets = @(Get-LocalVcRuntimeTargets -ToolsDir $vcTools -Venv $vcVenv)
    Check "managed Python home is the VC++ DLL target" (
        $managedTargets.Count -eq 1 -and
        $managedTargets[0] -ieq [IO.Path]::GetFullPath($vcHome)
    ) ($managedTargets -join ";")
    $sysPy = Join-Path $vcRoot "syspython"
    $sysVenv = Join-Path $vcRoot "venv-system"
    $pywin32Dlls = Join-Path $sysVenv "Lib\site-packages\pywin32_system32"
    $pythonwinDir = Join-Path $sysVenv "Lib\site-packages\pythonwin"
    New-Item -ItemType Directory -Force -Path $sysPy, $pywin32Dlls, $pythonwinDir | Out-Null
    Write-TextFile (Join-Path $sysVenv "pyvenv.cfg") "home = $sysPy`n"
    $fallbackTargets = @(Get-LocalVcRuntimeTargets -ToolsDir $vcTools -Venv $sysVenv)
    Check "system Python fallback targets venv pywin32_system32" (
        $fallbackTargets.Count -eq 1 -and
        $fallbackTargets[0] -ieq $pywin32Dlls
    ) ($fallbackTargets -join ";")
    Remove-Item -LiteralPath $pywin32Dlls -Recurse -Force
    $pythonwinTargets = @(Get-LocalVcRuntimeTargets -ToolsDir $vcTools -Venv $sysVenv)
    Check "system Python fallback targets venv pythonwin" (
        $pythonwinTargets.Count -eq 1 -and
        $pythonwinTargets[0] -ieq $pythonwinDir
    ) ($pythonwinTargets -join ";")

    $longError = (@(1..40 | ForEach-Object { "frame $_" }) +
        @("ImportError: DLL load failed while importing win32ui")) -join "`n"
    $shownError = @(Format-RuntimeErrorLines -Text $longError)
    Check "runtime error display keeps the final ImportError line" (
        $shownError.Count -le 24 -and
        ($shownError -join "`n") -match 'ImportError: DLL load failed while importing win32ui' -and
        $shownError[0] -eq 'frame 1'
    ) "lines=$($shownError.Count)"
    Check "DLL load errors are classified" (
        (Test-RuntimeDllError "ImportError: DLL load failed while importing win32ui") -and
        -not (Test-RuntimeDllError "ModuleNotFoundError: No module named 'foo'")
    )
}
catch {
    Write-Host "  [!!] unexpected: $($_.Exception.Message)"
    $failures++
}
finally {
    Remove-Item -Recurse -Force $base -ErrorAction SilentlyContinue
}

if ($failures -gt 0) {
    Write-Host "UPDATE SELFTEST: FAILED ($failures)"
    exit 1
}
Write-Host "UPDATE SELFTEST: OK"
