#Requires -Version 5.1
<#
.SYNOPSIS
    Start OpenCode with a computer-use (screen/mouse/keyboard) ability attached
    to this one session only.

.DESCRIPTION
    Self-contained launcher. No Node, npm, or system Python is required:

      1. Prefers OpenCode from vendor\, then your saved OpenCode choice
         (selected on first run, or changed with -OpenCodeVersion), then
         downloads the recommended pinned binary once, and finally falls back
         to PATH if downloading is unavailable. The choice and its history are
         kept in .runtime\tools\opencode-choice.json; when the launcher later
         recommends a different version, you are asked once whether to switch.
      2. Finds uv the same way, then uses it to build .runtime\venv and install
         the native MCP dependencies. If a fresh Windows install lacks the
         Microsoft VC++ runtime DLLs (MFC/CRT) that pywin32 needs, the launcher
         extracts them from Microsoft's official vc_redist.x64.exe into
         .runtime\tools\vcredist\x64 and copies them next to the private
         Python. Nothing is installed system-wide and no admin rights are used.
      3. Starts the local computer-use MCP server as a child of OpenCode and
         injects it through OPENCODE_CONFIG_CONTENT for this process only. It
         also injects scripts\computer-use.instructions.md, so the model picks
         the best route: native tools for visible GUI work, direct file, data,
         and code tools when those are clearly better.

    OpenCode is the only model in the loop: the tool surface is deterministic
    native automation (UI Automation, screen, mouse, keyboard), with no second
    GUI agent and no extra API keys.

    Nothing is written to your global OpenCode config, PATH, or any machine-wide
    location. When OpenCode exits, the ability is gone.

    On launch, a git checkout is checked against origin/main and fast-forwarded
    only when it is clean and strictly behind. When an update is available, the
    git fetch/pull output is streamed in a bordered console pane; on success the
    launcher reports that the update is complete, clears the pane and continues.
    .runtime, vendor files and user data are preserved; local commits and
    uncommitted edits are never overwritten.

    A folder without .git (for example a ZIP or release download) updates from
    the latest GitHub release instead. It compares the shipped manifest.json
    fingerprints with the files on disk: untouched files are replaced, locally
    edited files are kept, and the upstream copy of a conflicting file is
    written next to it with a .new suffix. .runtime, vendor and files you add
    are never touched. Use -NoUpdate to skip the check.

    Local source modifications are reported with a warning at every launch.
    The launcher checks the tracked PowerShell scripts and runs an MCP server
    self-check before opening a session. If startup fails while local edits
    are present, the latest working GitHub release is restored and the edited
    files are copied to .runtime\backup\local-modifications\<timestamp>\ as
    plain backup files (not a separate version).

    -ReadOnly (or --read-only) keeps the inspection tools but blocks every input,
    window and launch action inside the MCP server. Ctrl+Alt+F12 pauses
    automation at any time and releases held input. Every tool call is audited in
    .runtime\logs\actions.log with typed text redacted.

    Immediately before OpenCode starts, the launcher prints a short warning
    banner and counts down for four seconds; any key starts OpenCode immediately.
    Redirected or non-interactive input skips the countdown so scripted launches
    never block.

.PARAMETER Reinstall
    Delete and rebuild .runtime\venv from scratch.

.PARAMETER SelfTest
    Check the runtime and the MCP tools without launching OpenCode.

.PARAMETER PrepareVendor
    Copy the portable OpenCode and uv binaries into vendor\. This makes the
    toolchain portable (no npm/Node), but the first run still needs network for
    the private Python and Python packages unless a working .runtime is included.

.PARAMETER OpenCodeVersion
    Install and remember a specific OpenCode version (for example 2.5.1 or
    v2.6.2), without waiting for the first-run chooser. Also accepted as
    --opencode-version <version> or -OpenCodeVersion=<version> in the passthrough
    arguments. The tested versions are listed by -Status; other versions are
    allowed but reported as untested.

.PARAMETER ReadOnly
    Start with inspection tools only (explore, snapshot, tree, screenshots, reads,
    waits). Every mouse, keyboard, window and launch action is blocked by the MCP
    server.

.PARAMETER NoUpdate
    Skip the startup check for newer commits or releases on GitHub. Auto-update
    only fast-forwards a clean checkout; local commits or uncommitted files are
    left alone. A folder without git updates from the latest release and keeps
    locally edited files.

.PARAMETER Status
    Print the installed version, which tracked files differ from the shipped
    manifest, and whether a newer release exists, then exit without launching
    OpenCode.

.PARAMETER PrintConfig
    Print the session-only OpenCode configuration as JSON and exit without
    launching OpenCode. The session token is redacted. Useful for checking that
    the MCP server and the computer-use agent guide are injected.

.EXAMPLE
    .\Computer-Use.cmd
.EXAMPLE
    .\Computer-Use.cmd -Directory C:\Users\Admin\projects\demo
.EXAMPLE
    .\Computer-Use.cmd --prompt "Open notepad and type hello"
.EXAMPLE
    .\Computer-Use.cmd -SelfTest
.EXAMPLE
    .\Computer-Use.cmd -ReadOnly
.EXAMPLE
    .\Computer-Use.cmd -OpenCodeVersion 2.3.2
.EXAMPLE
    .\Computer-Use.cmd pair
.EXAMPLE
    .\Computer-Use.cmd pair --remote
.EXAMPLE
    .\Computer-Use.cmd pair --remote --read-only

.NOTES
    OpenCode opens in the folder you launched from by default. -Directory <path>
    overrides it. -Directory is parsed with the passthrough arguments so that
    `pair` and other subcommands keep working.
#>
[CmdletBinding()]
param(
    [switch]$Reinstall,
    [switch]$SelfTest,
    [switch]$PrepareVendor,
    [switch]$ReadOnly,
    [switch]$NoUpdate,
    [switch]$PrintConfig,
    [switch]$Status,
    # Everything else (including `pair` and `-Directory <path>`) is parsed here.
    # Keeping a typed positional -Directory parameter would swallow `pair`.
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$OpenCodeArgs
)

$ErrorActionPreference = "Stop"

# Last-resort recovery for a terminating startup error that survives the normal
# preflight. Recover-Launcher.ps1 is self-contained so it can still repair a
# broken update_lib.ps1 or launcher script. Exit code 90 tells Computer-Use.cmd
# to start the launcher once more with the repaired files.
trap {
    $trapMessage = [string]$_.Exception.Message
    Write-Host ""
    Write-Host ("[computer-use] Startup error: {0}" -f $trapMessage) -ForegroundColor Red
    $recoverScript = Join-Path $PSScriptRoot "Recover-Launcher.ps1"
    if (Test-Path -LiteralPath $recoverScript -PathType Leaf) {
        $previousPreference = $ErrorActionPreference
        $ErrorActionPreference = "Continue"
        $recoverCode = 1
        try {
            & powershell -NoProfile -ExecutionPolicy Bypass -File $recoverScript -Reason $trapMessage
            $recoverCode = $LASTEXITCODE
        } catch {
            $recoverCode = 1
        } finally {
            $ErrorActionPreference = $previousPreference
        }
        if ($recoverCode -eq 0) {
            Write-Host "  [ok] Restored the latest working release; retrying the launcher." -ForegroundColor Green
            exit 90
        }
    }
    exit 1
}

# Where the user actually invoked the launcher. All launcher internals resolve
# against $script:Root, but OpenCode's project folder should default to this.
$startDirectory = (Get-Location).Path

# --read-only is a launcher flag, not an OpenCode flag. -Directory is parsed
# manually because PowerShell would otherwise bind the `pair` subcommand to it.
$readOnlyMode = $ReadOnly.IsPresent
if ($env:COMPUTER_USE_READ_ONLY -match '^(1|true|yes|on)$') { $readOnlyMode = $true }
$noUpdateMode = $NoUpdate.IsPresent
$directoryArgument = $null
$directoryError = ""
$requestedOpenCodeVersion = $null
$openCodeVersionError = ""
$filteredArgs = @()
$rawArgs = @($OpenCodeArgs)
for ($index = 0; $index -lt $rawArgs.Count; $index++) {
    $argument = [string]$rawArgs[$index]
    if ($argument -ieq "--read-only") {
        $readOnlyMode = $true
    } elseif ($argument -ieq "--no-update") {
        $noUpdateMode = $true
    } elseif ($argument -ieq "--status") {
        $Status = $true
    } elseif ($argument -ieq "-OpenCodeVersion" -or $argument -ieq "--opencode-version") {
        if ($index + 1 -ge $rawArgs.Count) {
            $openCodeVersionError = "-OpenCodeVersion requires a version."
            break
        }
        $requestedOpenCodeVersion = [string]$rawArgs[$index + 1]
        $index++
    } elseif ($argument -match '^-{1,2}(?:opencode-version|opencodeversion)=(.+)$') {
        $requestedOpenCodeVersion = $matches[1]
    } elseif ($argument -ieq "-Directory" -or $argument -ieq "--directory") {
        if ($index + 1 -ge $rawArgs.Count) {
            $directoryError = "-Directory requires a folder path."
            break
        }
        $directoryArgument = [string]$rawArgs[$index + 1]
        $index++
    } elseif ($argument -match '^-{1,2}directory=(.+)$') {
        $directoryArgument = $matches[1]
    } else {
        $filteredArgs += $argument
    }
}
$OpenCodeArgs = $filteredArgs
$Directory = $directoryArgument

$script:Root = Split-Path -Parent $PSScriptRoot
$script:Runtime = Join-Path $script:Root ".runtime"
$script:Tools = Join-Path $script:Runtime "tools"
$script:Venv = Join-Path $script:Runtime "venv"
$script:VenvPy = Join-Path $script:Venv "Scripts\python.exe"
$script:ServerScript = Join-Path $PSScriptRoot "computer_use_mcp.py"
$script:InstructionsPath = Join-Path $PSScriptRoot "computer-use.instructions.md"
$script:LogDir = Join-Path $script:Runtime "logs"
$script:ManifestPath = Join-Path $script:Root "manifest.json"
$script:UpdateDir = Join-Path $script:Runtime "update"
$script:BaselinePath = Join-Path $script:UpdateDir "installed.json"
$script:StatePath = Join-Path $script:UpdateDir "state.json"
$script:BackupRoot = Join-Path $script:Runtime "backup"
$script:RepoSlug = "hailongcoding/Opencode-mutation"
# Pinned toolchain. There is intentionally no update command; change these only
# when you are prepared to re-test the whole stack.
$script:OpenCodeVersion = "2.5.1"
$script:OpenCodeRecommendedNote = "tested with Computer Use and shows free-tier limit reset times"
# Curated versions tested with this launcher. Keep in sync with
# OPENCODE_KNOWN_GOOD in launcher_linux.py. Entering another version is still
# allowed, but it is marked as untested.
$script:OpenCodeKnownGood = @(
    [pscustomobject]@{ Version = "2.5.1"; Note = "recommended; tested with 46 MCP tools; shows free-tier reset times" }
    [pscustomobject]@{ Version = "2.3.2"; Note = "previous tested pin; 46 MCP tools" }
)
$script:UvVersion = "0.11.28"
$script:LastExitCode = 0
$script:OpenCode = $null
$script:Uv = $null
$script:Py = $null

function Write-Step {
    param([string]$Message)
    Write-Host ("  {0}" -f $Message) -ForegroundColor DarkGray
}

function Write-Ok {
    param([string]$Message)
    Write-Host ("  [ok] {0}" -f $Message) -ForegroundColor Green
}

function Write-Warn {
    param([string]$Message)
    Write-Host ("  [!!] {0}" -f $Message) -ForegroundColor Yellow
}

function Fail {
    param([string]$Message)
    Write-Host ("`n[computer-use] {0}" -f $Message) -ForegroundColor Red
    exit 1
}

$script:UpdateLib = Join-Path $PSScriptRoot "update_lib.ps1"
if (-not (Test-Path -LiteralPath $script:UpdateLib)) {
    Fail "Missing $script:UpdateLib. Keep the scripts folder next to Computer-Use.cmd."
}
. $script:UpdateLib

# Installed launcher version. A release/ZIP folder trusts its baseline (or the
# shipped manifest) because VERSION can be edited locally; a git checkout uses
# VERSION, which is the file the repository actually carries.
function Get-LauncherVersion {
    $version = ""
    $isGit = Test-Path -LiteralPath (Join-Path $script:Root ".git")
    $manifests = @($script:BaselinePath, $script:ManifestPath)
    if (-not $isGit) {
        foreach ($path in $manifests) {
            if ($path -and (Test-Path -LiteralPath $path -PathType Leaf)) {
                $manifest = Read-UpdateManifest $path
                if ($manifest -and $manifest.version) {
                    $version = $manifest.version
                    break
                }
            }
        }
    }
    if (-not $version) {
        $versionFile = Join-Path $script:Root "VERSION"
        if (Test-Path -LiteralPath $versionFile -PathType Leaf) {
            try { $version = (Get-Content -LiteralPath $versionFile -Raw).Trim() } catch { }
        }
    }
    if (-not $version) {
        foreach ($path in $manifests) {
            if ($path -and (Test-Path -LiteralPath $path -PathType Leaf)) {
                $manifest = Read-UpdateManifest $path
                if ($manifest -and $manifest.version) {
                    $version = $manifest.version
                    break
                }
            }
        }
    }
    return (Format-UpdateVersion $version)
}

function Get-LauncherChannel {
    if (Test-Path -LiteralPath (Join-Path $script:Root ".git")) {
        return "git checkout"
    }
    return "release"
}

function Show-LauncherHeader {
    Write-Host ""
    Write-Host "  OpenCode + computer use (this session only)" -ForegroundColor Cyan
    Write-Host "  ------------------------------------------" -ForegroundColor DarkCyan
    $version = Get-LauncherVersion
    $channel = Get-LauncherChannel
    if ($version) {
        Write-Host ("  Launcher: v{0} ({1})" -f $version, $channel) -ForegroundColor DarkCyan
    } else {
        Write-Host ("  Launcher: version unknown ({0})" -f $channel) -ForegroundColor DarkCyan
    }
}

# Last thing shown before OpenCode takes over the console. The countdown gives
# the human a few seconds to read what is about to be attached; any key starts
# immediately. Redirected or non-interactive input never blocks a scripted launch.
function Show-ComputerUseWarning {
    param([int]$Seconds = 4)

    $rule = "  " + ("-" * 68)
    Write-Host ""
    Write-Host $rule -ForegroundColor DarkYellow
    if ($readOnlyMode) {
        Write-Host "   COMPUTER USE ATTACHED - READ-ONLY" -ForegroundColor Yellow
        Write-Host "   This session can inspect your screen, but it cannot click," -ForegroundColor Yellow
        Write-Host "   type, press keys, move/close windows, or launch programs." -ForegroundColor Yellow
    } else {
        Write-Host "   COMPUTER USE ATTACHED - FULL DESKTOP CONTROL" -ForegroundColor Red
        Write-Host "   This session can see your screen, move the mouse, type, press" -ForegroundColor Red
        Write-Host "   keys, and open, move or close windows and programs." -ForegroundColor Red
    }
    Write-Host $rule -ForegroundColor DarkYellow
    Write-Step "Project folder: $runDirectory"
    Write-Step "Pause automation: Ctrl+Alt+F12    Audit log: .runtime\logs\actions.log"
    Write-Step "Close OpenCode (or press Ctrl+C) to detach. Nothing stays enabled."
    Write-Host ""

    if ([Console]::IsInputRedirected -or -not [Environment]::UserInteractive) {
        Write-Step "Non-interactive launch: skipping the warning countdown."
        Write-Host "  Starting OpenCode now." -ForegroundColor Cyan
        return
    }

    $remaining = [Math]::Max(1, $Seconds)
    while ($remaining -gt 0) {
        Write-Host ("`r  Starting OpenCode in {0}... (press any key to start now)" -f $remaining) -NoNewline -ForegroundColor Cyan
        $tick = [DateTime]::UtcNow.AddSeconds(1)
        while ([DateTime]::UtcNow -lt $tick) {
            if ([Console]::KeyAvailable) {
                $null = [Console]::ReadKey($true)
                Write-Host ("`r" + (" " * 72) + "`r") -NoNewline
                Write-Host "  Key pressed - starting OpenCode now." -ForegroundColor Cyan
                return
            }
            Start-Sleep -Milliseconds 100
        }
        $remaining--
    }
    Write-Host ("`r" + (" " * 72) + "`r") -NoNewline
    Write-Host "  Starting OpenCode now." -ForegroundColor Cyan
}

# The auto-update runs in a bordered log pane so the user can watch the git
# fetch/pull instead of guessing what the launcher is doing. The pane is only
# opened when a fast-forward is actually about to happen; the caller closes it
# and clears the screen afterwards.
function Write-PanelLine {
    param([string]$Text, [ConsoleColor]$Color = [ConsoleColor]::Gray)
    $width = 66
    if ($null -eq $Text) { $Text = "" }
    $Text = $Text -replace "`t", "    "
    while ($Text.Length -gt $width) {
        Write-Host ("  | {0,-66} |" -f $Text.Substring(0, $width)) -ForegroundColor $Color
        $Text = $Text.Substring($width)
    }
    Write-Host ("  | {0,-66} |" -f $Text) -ForegroundColor $Color
}

function Show-UpdatePanel {
    param([string]$Title = "LAUNCHER UPDATE LOG")
    Write-Host ""
    Write-Host ("  +" + ("-" * 68) + "+") -ForegroundColor DarkCyan
    Write-PanelLine $Title Cyan
    Write-Host ("  +" + ("-" * 68) + "+") -ForegroundColor DarkCyan
}

function Write-UpdateLog {
    param([string]$Line)
    $color = if ($Line.StartsWith(">")) { [ConsoleColor]::DarkYellow } else { [ConsoleColor]::Gray }
    Write-PanelLine $Line $color
}

function Close-UpdatePanel {
    param([string]$Message, [ConsoleColor]$Color = [ConsoleColor]::Green)
    Write-Host ("  +" + ("-" * 68) + "+") -ForegroundColor DarkCyan
    Write-PanelLine $Message $Color
    Write-Host ("  +" + ("-" * 68) + "+") -ForegroundColor DarkCyan
    Write-Host ""
}

function Clear-LauncherScreen {
    if ([Console]::IsOutputRedirected) { return }
    try { Clear-Host } catch { }
}

# Keep this checkout current without ever overwriting local work: only a clean
# checkout that is strictly behind origin/main is fast-forwarded. The running
# PowerShell process keeps its parsed copy, so launcher changes apply next run;
# the MCP server (started later) uses the updated files immediately.
#
# This function deliberately has no UI calls. It returns a result object with
# -PassThru and sends git output to the optional OnLine callback, which lets the
# launcher draw the log pane while the update regression test calls it headless.
function Update-LauncherRepo {
    param(
        [scriptblock]$OnUpdateStart,
        [scriptblock]$OnLine,
        [switch]$PassThru
    )

    $result = [pscustomobject]@{
        Status  = "skipped"
        Message = ""
        Warning = $false
        Before  = ""
        After   = ""
        Lines   = @()
    }

    if ($noUpdateMode) {
        if ($PassThru) { return $result }
        return
    }
    if (-not (Test-Path (Join-Path $script:Root ".git"))) {
        $result.Message = "Update check skipped: this folder is not a git checkout (ZIP download?)."
        if ($PassThru) { return $result }
        return
    }
    $git = Get-Command git -CommandType Application -ErrorAction SilentlyContinue |
        Select-Object -First 1
    if (-not $git) {
        $result.Message = "Update check skipped: git is not installed."
        if ($PassThru) { return $result }
        return
    }
    $env:GIT_TERMINAL_PROMPT = "0"

    # Do not pipe git through Select-Object -First 1: stopping the pipeline
    # early sets $LASTEXITCODE to -1 even when git succeeded.
    $before = @(& $git.Source -C $script:Root rev-parse HEAD 2>$null)[0]
    if ($LASTEXITCODE -ne 0 -or -not $before) {
        $result.Message = "Update check skipped: this folder is not a git checkout."
        if ($PassThru) { return $result }
        return
    }
    $result.Before = $before

    # Capture the fetch output first. If there is nothing to update, it is
    # discarded; if there is, it is replayed into the log pane before the pull.
    $fetchLines = New-Object System.Collections.Generic.List[string]
    $fetchCode = 1
    $previous = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        & $git.Source -C $script:Root fetch --progress origin main 2>&1 | ForEach-Object {
            foreach ($part in (([string]$_) -split "`r")) {
                $trimmed = $part.TrimEnd()
                if ($trimmed) { $fetchLines.Add($trimmed) }
            }
        }
        $fetchCode = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $previous
    }
    if ($fetchCode -ne 0) {
        $result.Message = "Update check skipped: git fetch failed (offline or no access)."
        $result.Warning = $true
        if ($PassThru) { return $result }
        return
    }

    $remote = @(& $git.Source -C $script:Root rev-parse origin/main 2>$null)[0]
    if (-not $remote) {
        $result.Message = "Update check skipped: origin/main was not found."
        $result.Warning = $true
        if ($PassThru) { return $result }
        return
    }
    if ($remote -eq $before) {
        $result.Status = "current"
        $currentVersion = Get-LauncherVersion
        if ($currentVersion) {
            $result.Message = "Launcher is up to date (v$currentVersion)."
        } else {
            $result.Message = "Launcher is up to date."
        }
        if ($PassThru) { return $result }
        return
    }
    & $git.Source -C $script:Root merge-base --is-ancestor $before $remote 2>$null
    if ($LASTEXITCODE -ne 0) {
        $result.Message = "Local commits differ from GitHub; auto-update skipped."
        $result.Warning = $true
        if ($PassThru) { return $result }
        return
    }
    $dirty = (& $git.Source -C $script:Root status --porcelain 2>$null)
    if ($dirty) {
        $result.Message = "Uncommitted local changes present; auto-update skipped."
        $result.Warning = $true
        if ($PassThru) { return $result }
        return
    }

    if ($OnUpdateStart) { $null = & $OnUpdateStart }
    $allLines = New-Object System.Collections.Generic.List[string]
    $allLines.Add("> git fetch --progress origin main")
    foreach ($line in $fetchLines) { $allLines.Add($line) }
    if ($OnLine) {
        $null = & $OnLine "> git fetch --progress origin main"
        foreach ($line in $fetchLines) { $null = & $OnLine $line }
        $null = & $OnLine "> git pull --ff-only --progress origin main"
    }
    $allLines.Add("> git pull --ff-only --progress origin main")

    $pullCode = 1
    $previous = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        & $git.Source -C $script:Root pull --ff-only --progress origin main 2>&1 | ForEach-Object {
            foreach ($part in (([string]$_) -split "`r")) {
                $trimmed = $part.TrimEnd()
                if ($trimmed) {
                    $allLines.Add($trimmed)
                    if ($OnLine) { $null = & $OnLine $trimmed }
                }
            }
        }
        $pullCode = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $previous
    }

    $after = @(& $git.Source -C $script:Root rev-parse --short HEAD 2>$null)[0]
    $result.After = $after
    $result.Lines = $allLines.ToArray()
    if ($pullCode -eq 0) {
        $result.Status = "updated"
        $currentVersion = Get-LauncherVersion
        $versionNote = if ($currentVersion) { " (v$currentVersion)" } else { "" }
        $result.Message = "Updated launcher to $after$versionNote (server changes apply now; launcher changes next run)."
    } else {
        $result.Status = "failed"
        $result.Message = "Auto-update failed; continuing with the local version."
        $result.Warning = $true
    }
    if ($PassThru) { return $result }
    return
}

function Get-UpdateLatestRelease {
    param([string]$Repo, [int]$TimeoutSec = 6)
    try {
        [Net.ServicePointManager]::SecurityProtocol =
            [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
    } catch { }
    $url = "https://api.github.com/repos/$Repo/releases/latest"
    try {
        $release = Invoke-RestMethod -Uri $url -TimeoutSec $TimeoutSec -Headers @{
            "User-Agent" = "computer-use-launcher"
            "Accept"     = "application/vnd.github+json"
        }
    } catch {
        $status = 0
        try { $status = [int]$_.Exception.Response.StatusCode } catch { }
        if ($status -eq 404) {
            return [pscustomobject]@{ status = "none"; message = "no releases yet" }
        }
        return [pscustomobject]@{ status = "error"; message = $_.Exception.Message }
    }
    $assets = @{}
    foreach ($asset in @($release.assets)) {
        $assets[[string]$asset.name] = [string]$asset.browser_download_url
    }
    return [pscustomobject]@{
        status  = "ok"
        version = (Format-UpdateVersion ([string]$release.tag_name))
        tag     = [string]$release.tag_name
        assets  = $assets
        message = ""
    }
}

function Show-LauncherStatus {
    Write-Host ""
    Write-Host "  Launcher status" -ForegroundColor Cyan
    Write-Host "  ---------------" -ForegroundColor DarkCyan
    Write-OpenCodeStatus

    $baseline = Read-UpdateManifest $script:BaselinePath
    $source = "local baseline"
    if (-not $baseline) {
        $baseline = Read-UpdateManifest $script:ManifestPath
        $source = "shipped manifest"
    }
    if (-not $baseline) {
        if (Test-Path -LiteralPath (Join-Path $script:Root ".git")) {
            Write-Step "Git checkout: use 'git status' for local changes; updates come from origin/main."
        } else {
            Write-Warn "No manifest found. Download a release once to enable update tracking."
        }
        return
    }

    Write-Step "Version:  v$($baseline.version) ($source)"
    if ($baseline.repo) { Write-Step "Repo:     $($baseline.repo)" }
    Write-Step "Baseline: $script:BaselinePath"
    if (-not (Test-Path -LiteralPath $script:BaselinePath)) {
        Write-Step "No local baseline yet; the shipped manifest is adopted on the next launch."
    }
    if (Test-Path -LiteralPath (Join-Path $script:Root ".git")) {
        Write-Step "Note: this is a git checkout; the shipped manifest can lag behind main."
    }

    $changes = Get-UpdateLocalChanges -Root $script:Root -BaselineFiles $baseline.files
    $modified = @($changes.Modified)
    $missing = @($changes.Missing)

    Write-Step "Tracked files: $($baseline.files.Count)"
    if ($modified.Count -eq 0) {
        Write-Step "Locally modified: none"
    } else {
        Write-Step "Locally modified ($($modified.Count)):"
        foreach ($p in $modified) { Write-Host "    M $p" -ForegroundColor Yellow }
    }
    if ($missing.Count -gt 0) {
        Write-Step "Missing ($($missing.Count)):"
        foreach ($p in $missing) { Write-Host "    ! $p" -ForegroundColor Yellow }
    }
    if ($changes.Total -gt 0 -and -not $noUpdateMode) {
        Write-Step "Startup recovery: if local edits break startup, the latest release is restored"
        Write-Step "and your copies are saved under .runtime\backup\local-modifications\."
    }

    if ($noUpdateMode) {
        Write-Step "Latest release: skipped (-NoUpdate)"
        return
    }
    $repo = $script:RepoSlug
    if ($baseline.repo) { $repo = $baseline.repo }
    $release = Get-UpdateLatestRelease -Repo $repo
    if ($release.status -eq "ok") {
        if (Test-UpdateNewer $release.version $baseline.version) {
            Write-Step "Latest release: v$($release.version) (update available)"
        } else {
            Write-Step "Latest release: v$($release.version) (up to date)"
        }
    } elseif ($release.status -eq "none") {
        Write-Step "Latest release: none published yet"
    } else {
        Write-Warn "Latest release: unavailable ($($release.message))"
    }
}

function Update-ReleaseFolder {
    param(
        [scriptblock]$OnUpdateStart,
        [scriptblock]$OnLine,
        [switch]$PassThru
    )

    $result = [pscustomobject]@{
        Status  = "skipped"
        Message = ""
        Warning = $false
        Before  = ""
        After   = ""
        Lines   = @()
    }
    if ($noUpdateMode) {
        if ($PassThru) { return $result }
        return
    }

    $baseline = Read-UpdateManifest $script:BaselinePath
    if (-not $baseline) {
        $baseline = Read-UpdateManifest $script:ManifestPath
        if ($baseline) {
            try {
                New-Item -ItemType Directory -Force -Path $script:UpdateDir | Out-Null
                Copy-Item -LiteralPath $script:ManifestPath -Destination $script:BaselinePath -Force
            } catch {
                $result.Message = "Update check skipped: could not create the local baseline."
                $result.Warning = $true
                if ($PassThru) { return $result }
                return
            }
        }
    }
    if (-not $baseline) {
        $result.Message = "Update check skipped: no manifest baseline (download a release once)."
        if ($PassThru) { return $result }
        return
    }
    $result.Before = $baseline.version

    $repo = $script:RepoSlug
    if ($baseline.repo) { $repo = $baseline.repo }
    $release = Get-UpdateLatestRelease -Repo $repo
    if ($release.status -eq "none") {
        $result.Message = "No published release found; run scripts\New-Release.ps1 to publish one."
        if ($PassThru) { return $result }
        return
    }
    if ($release.status -ne "ok") {
        $result.Message = "Update check skipped: GitHub releases are unreachable."
        $result.Warning = $true
        if ($PassThru) { return $result }
        return
    }
    if (-not (Test-UpdateNewer $release.version $baseline.version)) {
        $result.Status = "current"
        $result.Message = "Launcher is up to date (v$($baseline.version))."
        if ($PassThru) { return $result }
        return
    }

    $zipName = "computer-use-$($release.version).zip"
    if (-not $release.assets.ContainsKey($zipName)) {
        $result.Message = "Update check skipped: release v$($release.version) has no $zipName asset."
        $result.Warning = $true
        if ($PassThru) { return $result }
        return
    }

    $lines = New-Object System.Collections.Generic.List[string]
    $addLine = {
        param([string]$Line)
        $lines.Add($Line)
        if ($OnLine) { $null = & $OnLine $Line }
    }

    try {
        New-Item -ItemType Directory -Force -Path $script:UpdateDir | Out-Null
        $zipPath = Join-Path $script:UpdateDir $zipName
        & $addLine "> update v$($baseline.version) -> v$($release.version)"
        & $addLine "> download $zipName"
        Save-Download $release.assets[$zipName] $zipPath

        $sumsUrl = ""
        if ($release.assets.ContainsKey("SHA256SUMS")) {
            $sumsUrl = $release.assets["SHA256SUMS"]
        }
        if ($sumsUrl) {
            $sumsPath = Join-Path $script:UpdateDir "SHA256SUMS"
            Save-Download $sumsUrl $sumsPath
            $line = Get-Content -LiteralPath $sumsPath -ErrorAction SilentlyContinue |
                Where-Object { $_ -match [regex]::Escape($zipName) } |
                Select-Object -First 1
            if ($line) {
                $expected = ($line.Trim() -split '\s+')[0]
                Assert-Sha256 $zipPath $expected "Release v$($release.version)"
                & $addLine "  checksum ok"
            } else {
                & $addLine "  no checksum entry; verifying the manifest instead"
            }
        } else {
            & $addLine "  no SHA256SUMS asset; verifying the manifest instead"
        }

        $staging = Join-Path $script:UpdateDir "staging"
        Expand-Zip $zipPath $staging
        $newManifest = Read-UpdateManifest (Join-Path $staging "manifest.json")
        if (-not $newManifest) {
            throw "The release has no readable manifest.json."
        }
        if ((Format-UpdateVersion $newManifest.version) -ne $release.version) {
            throw "The release manifest says v$($newManifest.version), not v$($release.version)."
        }

        foreach ($key in $newManifest.files.Keys) {
            $staged = Join-Path $staging ($key -replace '/', [IO.Path]::DirectorySeparatorChar)
            $fp = Get-UpdateFingerprint -Path $staged -RelativePath $key
            if (-not (Test-UpdateEqual $fp $newManifest.files[$key])) {
                throw "The release file $key does not match its manifest."
            }
        }

        $plan = Get-UpdatePlan -Root $script:Root `
            -BaselineFiles $baseline.files -NewFiles $newManifest.files
        & $addLine "  replace: $($plan.Replace.Count)"
        & $addLine "  add: $($plan.Add.Count)"
        & $addLine "  keep (locally modified): $($plan.Keep.Count + $plan.Conflict.Count)"
        & $addLine "  remove: $($plan.Delete.Count)"
        foreach ($entry in @($plan.Conflict)) {
            & $addLine "  conflict: $($entry.path) (kept local; upstream copy is $($entry.path).new)"
        }

        if ($OnUpdateStart) { $null = & $OnUpdateStart }
        $backupForVersion = Join-Path $script:BackupRoot $release.version
        $apply = Invoke-UpdatePlan -Plan $plan -Root $script:Root `
            -NewRoot $staging -BackupRoot $backupForVersion -Version $release.version

        if ($apply.Errors.Count -gt 0) {
            foreach ($errorLine in $apply.Errors) {
                & $addLine "  error: $errorLine"
            }
            $result.Status = "failed"
            $result.Warning = $true
            $result.Message = "Update incomplete: $($apply.Errors.Count) file(s) could not be applied. The next launch will retry."
            $result.Lines = $lines.ToArray()
            if ($PassThru) { return $result }
            return
        }

        $newManifestJson = Get-Content -LiteralPath (Join-Path $staging "manifest.json") -Raw -Encoding UTF8
        $tmp = $script:BaselinePath + ".tmp"
        [IO.File]::WriteAllText($tmp, $newManifestJson, (New-Object Text.UTF8Encoding($false)))
        Move-Item -LiteralPath $tmp -Destination $script:BaselinePath -Force

        $manifestTmp = $script:ManifestPath + ".tmp"
        [IO.File]::WriteAllText($manifestTmp, $newManifestJson, (New-Object Text.UTF8Encoding($false)))
        Move-Item -LiteralPath $manifestTmp -Destination $script:ManifestPath -Force

        $state = [ordered]@{
            version     = $release.version
            installedAt = [DateTime]::UtcNow.ToString("yyyy-MM-ddTHH:mm:ssZ")
            source      = "release"
            replaced    = $apply.Replaced
            added       = $apply.Added
            kept        = $apply.Kept
            conflicts   = $apply.Conflicts
            removed     = $apply.Deleted
        }
        [IO.File]::WriteAllText(
            $script:StatePath,
            (($state | ConvertTo-Json -Depth 4) + "`n"),
            (New-Object Text.UTF8Encoding($false))
        )

        $zipKeep = Join-Path $script:UpdateDir "last.zip"
        Move-Item -LiteralPath $zipPath -Destination $zipKeep -Force
        Remove-Item -LiteralPath $staging -Recurse -Force -ErrorAction SilentlyContinue

        $parts = @()
        if ($apply.Replaced -gt 0) { $parts += "$($apply.Replaced) replaced" }
        if ($apply.Added -gt 0) { $parts += "$($apply.Added) added" }
        if ($apply.Restored -gt 0) { $parts += "$($apply.Restored) restored" }
        if ($apply.Kept -gt 0) { $parts += "$($apply.Kept) kept" }
        if ($apply.Conflicts -gt 0) { $parts += "$($apply.Conflicts) conflict" }
        if ($apply.Deleted -gt 0) { $parts += "$($apply.Deleted) removed" }
        if ($parts.Count -eq 0) { $parts += "no file changes" }

        $result.Status = "updated"
        $result.After = $release.version
        $result.Message = "Updated to v$($release.version) ($($parts -join ', ')). Server changes apply now; launcher changes next run."
        $result.Lines = $lines.ToArray()
        if ($PassThru) { return $result }
        return
    } catch {
        $result.Status = "failed"
        $result.Warning = $true
        $result.Message = "Update failed: $($_.Exception.Message). Continuing with the local version."
        $result.Lines = $lines.ToArray()
        if ($PassThru) { return $result }
        return
    }
}

if ($directoryError) { Fail $directoryError }
if ($openCodeVersionError) { Fail $openCodeVersionError }

# PowerShell 5.1 turns native stderr into a terminating error when
# ErrorActionPreference is Stop (uv, pip, curl and opencode all write there).
# Runs a native command with a tolerant error action and records its code,
# without piping stdout (the OpenCode TUI needs the real console).
function Invoke-External {
    param([scriptblock]$Body)
    $previous = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        & $Body
    } finally {
        $ErrorActionPreference = $previous
    }
    $script:LastExitCode = $LASTEXITCODE
    if ($null -eq $script:LastExitCode) { $script:LastExitCode = 0 }
}

# Captures stdout from an OpenCode subcommand. Never used for the TUI: pairing
# and service discovery need the text, while the TUI needs the real console.
function Invoke-OpenCodeCapture {
    param([string[]]$Arguments)
    $previous = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        $output = & $script:OpenCode @Arguments 2>$null
        $code = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $previous
    }
    if ($null -eq $code) { $code = 0 }
    $script:LastExitCode = $code
    return [pscustomobject]@{
        Output   = (($output | ForEach-Object { [string]$_ }) -join "`n").Trim()
        ExitCode = $code
    }
}

# Small wrapper so every runtime service call uses the same timeout and JSON
# handling. The background service listens on loopback and uses Basic auth.
function Invoke-ServiceHttp {
    param(
        [string]$Method,
        [string]$Uri,
        [hashtable]$Headers,
        [string]$Body
    )
    $request = @{
        Uri             = $Uri
        Method          = $Method
        Headers         = $Headers
        UseBasicParsing = $true
        TimeoutSec      = 30
    }
    if ($Body) {
        $request.ContentType = "application/json"
        $request.Body = $Body
    }
    Invoke-WebRequest @request
}

# --------------------------------------------------------------- tool helpers
function Get-TextContent {
    param([string]$Url)
    $response = Invoke-WebRequest -Uri $Url -UseBasicParsing
    if ($response.Content -is [byte[]]) {
        return [Text.Encoding]::UTF8.GetString($response.Content)
    }
    return [string]$response.Content
}

function Save-Download {
    param([string]$Url, [string]$Destination)
    New-Item -ItemType Directory -Force -Path (Split-Path -Parent $Destination) | Out-Null
    $temp = "$Destination.part"
    Remove-Item $temp -Force -ErrorAction SilentlyContinue

    $curl = Get-Command curl.exe -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($curl) {
        Invoke-External { & $curl.Source -L --fail --retry 3 --silent --show-error -o $temp $Url }
        if ($script:LastExitCode -ne 0) { throw "Download failed (curl $($script:LastExitCode)): $Url" }
    } else {
        $previous = $ProgressPreference
        $ProgressPreference = "SilentlyContinue"
        try {
            Invoke-WebRequest -Uri $Url -OutFile $temp -UseBasicParsing
        } catch {
            throw "Download failed: $Url ($($_.Exception.Message))"
        } finally {
            $ProgressPreference = $previous
        }
    }
    if (-not (Test-Path $temp) -or (Get-Item $temp).Length -eq 0) { throw "Download failed: $Url" }
    Move-Item -Force $temp $Destination
}

function Assert-Sha256 {
    param([string]$Path, [string]$Expected, [string]$Label)
    $actual = (Get-FileHash -Algorithm SHA256 -Path $Path).Hash.ToLower()
    if ($actual -ne $Expected.Trim().ToLower()) {
        Remove-Item $Path -Force -ErrorAction SilentlyContinue
        throw "$Label checksum mismatch. expected=$Expected actual=$actual"
    }
}

function Expand-Zip {
    param([string]$Zip, [string]$Destination)
    if (Test-Path $Destination) { Remove-Item $Destination -Recurse -Force }
    New-Item -ItemType Directory -Force -Path $Destination | Out-Null
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    [IO.Compression.ZipFile]::ExtractToDirectory((Resolve-Path $Zip).Path, (Resolve-Path $Destination).Path)
}

function Get-SumForAsset {
    param([string]$Url, [string]$Asset)
    try {
        $text = Get-TextContent $Url
        $line = ($text -split "`n" | Where-Object { $_ -match [regex]::Escape($Asset) } | Select-Object -First 1)
        if (-not $line) { return $null }
        return ($line.Trim() -split '\s+')[0]
    } catch {
        return $null
    }
}

function Get-LauncherLocalChanges {
    $baseline = Read-UpdateManifest $script:BaselinePath
    $source = "local baseline"
    if (-not $baseline) {
        $baseline = Read-UpdateManifest $script:ManifestPath
        $source = "shipped manifest"
    }
    if (-not $baseline) { return $null }
    $changes = Get-UpdateLocalChanges -Root $script:Root -BaselineFiles $baseline.files
    return [pscustomobject]@{
        Baseline = $baseline
        Source   = $source
        Modified = $changes.Modified
        Missing  = $changes.Missing
        Total    = $changes.Total
    }
}

function Show-LocalModificationWarning {
    param([object]$State)
    if (-not $State -or $State.Total -le 0) { return $false }

    $items = New-Object System.Collections.Generic.List[string]
    foreach ($p in @($State.Modified)) { $items.Add("M $p") }
    foreach ($p in @($State.Missing)) { $items.Add("! $p") }

    Write-Warn "Local source modifications detected ($($State.Total) tracked file(s)):"
    foreach ($item in @($items | Select-Object -First 12)) {
        Write-Host ("    " + $item) -ForegroundColor Yellow
    }
    if ($items.Count -gt 12) {
        Write-Step ("    ... and {0} more" -f ($items.Count - 12))
    }
    Write-Step "These files are kept across updates. If they stop startup, the launcher"
    Write-Step "restores the latest GitHub release and saves your copies under"
    Write-Step ".runtime\backup\local-modifications\ (plain backup files, not a version)."
    return $true
}

# Restore the tracked tree from the latest GitHub release (or the cached last
# release if GitHub is unreachable). Edited files are copied to a timestamped
# backup folder outside the release tree first.
function Invoke-LocalModificationRecovery {
    param(
        [string]$Reason = "",
        [scriptblock]$OnLine
    )
    $result = [pscustomobject]@{
        Status     = "skipped"
        Message    = ""
        Version    = ""
        BackupPath = ""
        BackedUp   = 0
        Restored   = 0
        Removed    = 0
        Source     = ""
        Warning    = $false
        Lines      = @()
    }
    $lines = New-Object System.Collections.Generic.List[string]
    $addLine = {
        param([string]$Line)
        $lines.Add($Line)
        if ($OnLine) { $null = & $OnLine $Line }
    }
    $staging = ""
    $zipPath = Join-Path $script:UpdateDir "recovery.zip"
    $sumsPath = Join-Path $script:UpdateDir "SHA256SUMS.recovery"

    try {
        $state = Get-LauncherLocalChanges
        if (-not $state) {
            $result.Message = "Recovery skipped: no manifest or baseline is available."
            return $result
        }
        if ($state.Total -le 0) {
            $result.Message = "Recovery skipped: no local source modifications detected."
            return $result
        }
        if ($Reason) { & $addLine "> startup failure: $Reason" }

        $baseline = $state.Baseline
        $repo = $script:RepoSlug
        if ($baseline.repo) { $repo = $baseline.repo }
        New-Item -ItemType Directory -Force -Path $script:UpdateDir | Out-Null

        $staging = Join-Path $script:UpdateDir "recovery-staging"
        $manifestJson = ""
        $releaseVersion = ""
        $sourceLabel = ""
        $ready = $false
        $stagedManifest = $null

        $release = Get-UpdateLatestRelease -Repo $repo
        if ($release -and $release.status -eq "ok") {
            $zipName = "computer-use-$($release.version).zip"
            if ($release.assets.ContainsKey($zipName)) {
                try {
                    & $addLine "> recovery download $zipName"
                    Save-Download $release.assets[$zipName] $zipPath
                    if ($release.assets.ContainsKey("SHA256SUMS")) {
                        Save-Download $release.assets["SHA256SUMS"] $sumsPath
                        $line = Get-Content -LiteralPath $sumsPath -ErrorAction SilentlyContinue |
                            Where-Object { $_ -match [regex]::Escape($zipName) } |
                            Select-Object -First 1
                        if ($line) {
                            $expected = ($line.Trim() -split '\s+')[0]
                            Assert-Sha256 $zipPath $expected "Release v$($release.version)"
                            & $addLine "  checksum ok"
                        }
                    }
                    Expand-Zip $zipPath $staging
                    $candidate = Read-UpdateManifest (Join-Path $staging "manifest.json")
                    if (-not $candidate) { throw "The release has no readable manifest.json." }
                    $candidateVersion = Format-UpdateVersion $candidate.version
                    if ($candidateVersion -ne (Format-UpdateVersion $release.version)) {
                        throw "The release manifest says v$($candidate.version), not v$($release.version)."
                    }
                    foreach ($key in $candidate.files.Keys) {
                        $staged = Join-Path $staging ($key -replace '/', [IO.Path]::DirectorySeparatorChar)
                        $fp = Get-UpdateFingerprint -Path $staged -RelativePath $key
                        if (-not (Test-UpdateEqual $fp $candidate.files[$key])) {
                            throw "The release file $key does not match its manifest."
                        }
                    }
                    $stagedManifest = $candidate
                    $manifestJson = Get-Content -LiteralPath (Join-Path $staging "manifest.json") -Raw -Encoding UTF8
                    $releaseVersion = $candidateVersion
                    $sourceLabel = "GitHub release"
                    $ready = $true
                } catch {
                    & $addLine "  latest release unavailable: $($_.Exception.Message)"
                }
            } else {
                & $addLine "  latest release has no $zipName asset"
            }
        } else {
            $why = ""
            if ($release) { $why = [string]$release.message }
            & $addLine "  GitHub release lookup failed: $why"
        }

        if (-not $ready) {
            $cachedZip = Join-Path $script:UpdateDir "last.zip"
            if (Test-Path -LiteralPath $cachedZip -PathType Leaf) {
                & $addLine "> recovery using cached last release"
                Expand-Zip $cachedZip $staging
                $candidate = Read-UpdateManifest (Join-Path $staging "manifest.json")
                if (-not $candidate) { throw "The cached release has no readable manifest.json." }
                foreach ($key in $candidate.files.Keys) {
                    $staged = Join-Path $staging ($key -replace '/', [IO.Path]::DirectorySeparatorChar)
                    $fp = Get-UpdateFingerprint -Path $staged -RelativePath $key
                    if (-not (Test-UpdateEqual $fp $candidate.files[$key])) {
                        throw "The cached release file $key does not match its manifest."
                    }
                }
                $stagedManifest = $candidate
                $manifestJson = Get-Content -LiteralPath (Join-Path $staging "manifest.json") -Raw -Encoding UTF8
                $releaseVersion = Format-UpdateVersion $candidate.version
                $sourceLabel = "cached last release"
                $ready = $true
            }
        }
        if (-not $ready) {
            throw "Could not obtain a verifiable working release from GitHub or .runtime\update\last.zip."
        }

        $backup = Backup-UpdateLocalChanges -Root $script:Root -BackupRoot $script:BackupRoot -Changes $state
        $result.BackupPath = $backup.Path
        $result.BackedUp = @($backup.Files).Count
        if ($backup.Path) {
            & $addLine "  saved $($result.BackedUp) modified file(s) to $($backup.Path)"
        }

        $restore = Restore-UpdateReleaseFiles -Root $script:Root -ReleaseRoot $staging `
            -NewFiles $stagedManifest.files -PreviousFiles $baseline.files
        if ($restore.Errors.Count -gt 0) {
            foreach ($errorLine in $restore.Errors) { & $addLine "  error: $errorLine" }
            $result.Status = "failed"
            $result.Warning = $true
            $result.Message = "Recovery incomplete: $($restore.Errors.Count) file(s) could not be restored."
            return $result
        }

        $tmp = $script:BaselinePath + ".tmp"
        [IO.File]::WriteAllText($tmp, $manifestJson, (New-Object Text.UTF8Encoding($false)))
        Move-Item -LiteralPath $tmp -Destination $script:BaselinePath -Force
        $manifestTmp = $script:ManifestPath + ".tmp"
        [IO.File]::WriteAllText($manifestTmp, $manifestJson, (New-Object Text.UTF8Encoding($false)))
        Move-Item -LiteralPath $manifestTmp -Destination $script:ManifestPath -Force

        $recoveredAt = [DateTime]::UtcNow.ToString("yyyy-MM-ddTHH:mm:ssZ")
        $stateRecord = [ordered]@{
            version        = $releaseVersion
            installedAt    = $recoveredAt
            source         = "recovery"
            previousSource = $state.Source
            recoveredAt    = $recoveredAt
            recoveryBackup = $backup.Path
            restored       = $restore.Restored
            removed        = $restore.Removed
        }
        [IO.File]::WriteAllText(
            $script:StatePath,
            (($stateRecord | ConvertTo-Json -Depth 4) + "`n"),
            (New-Object Text.UTF8Encoding($false))
        )

        $result.Status = "recovered"
        $result.Version = $releaseVersion
        $result.Restored = $restore.Restored
        $result.Removed = $restore.Removed
        $result.Source = $sourceLabel
        $savedNote = "No edited files needed backing up."
        if ($backup.Path) {
            $savedNote = "Your modified files were saved to $($backup.Path) (plain backup, not a separate version)."
        }
        $result.Message = "Restored $sourceLabel v$releaseVersion ($($restore.Restored) file(s) restored, $($restore.Removed) removed). $savedNote"
        & $addLine "  restored v$releaseVersion from $sourceLabel"
        return $result
    } catch {
        $result.Status = "failed"
        $result.Warning = $true
        $result.Message = "Recovery failed: $($_.Exception.Message)"
        & $addLine "  recovery failed: $($_.Exception.Message)"
        return $result
    } finally {
        if (Test-Path -LiteralPath $zipPath) { Remove-Item -LiteralPath $zipPath -Force -ErrorAction SilentlyContinue }
        if (Test-Path -LiteralPath $sumsPath) { Remove-Item -LiteralPath $sumsPath -Force -ErrorAction SilentlyContinue }
        if ($staging -and (Test-Path -LiteralPath $staging)) {
            Remove-Item -LiteralPath $staging -Recurse -Force -ErrorAction SilentlyContinue
        }
        $result.Lines = $lines.ToArray()
    }
}

function Test-ComputerUseServer {
    param(
        [string]$Python,
        [string]$Server,
        [int]$TimeoutSec = 30
    )
    $stdoutPath = [IO.Path]::GetTempFileName()
    $stderrPath = [IO.Path]::GetTempFileName()
    $stdinPath = [IO.Path]::GetTempFileName()
    $savedToken = $env:COMPUTER_USE_SESSION_TOKEN
    $savedParent = $env:COMPUTER_USE_PARENT_PID
    $savedReadOnly = $env:COMPUTER_USE_READ_ONLY
    try {
        $env:COMPUTER_USE_SESSION_TOKEN = "startup-preflight"
        $env:COMPUTER_USE_PARENT_PID = "$PID"
        Remove-Item Env:\COMPUTER_USE_READ_ONLY -ErrorAction SilentlyContinue
        $argLine = '"' + ($Server -replace '"', '\"') + '" --self-check'
        $process = Start-Process -FilePath $Python -ArgumentList $argLine `
            -NoNewWindow -PassThru -RedirectStandardInput $stdinPath `
            -RedirectStandardOutput $stdoutPath -RedirectStandardError $stderrPath
        $timedOut = $false
        if (-not $process.WaitForExit($TimeoutSec * 1000)) {
            $timedOut = $true
            try { $process.Kill() } catch { }
            $null = $process.WaitForExit(5000)
        }
        $stdout = ""
        $stderr = ""
        try { $stdout = Get-Content -LiteralPath $stdoutPath -Raw -ErrorAction SilentlyContinue } catch { }
        try { $stderr = Get-Content -LiteralPath $stderrPath -Raw -ErrorAction SilentlyContinue } catch { }
        $text = (([string]$stdout + "`n" + [string]$stderr) -replace "`r", "").Trim()
        # Old releases may ignore --self-check and start the stdio server. Seeing
        # the normal startup banner (with stdin closed) also proves startup.
        $ok = ($text -match 'self-check ok') -or ($text -match 'MCP server up')
        $detail = ""
        if (-not $ok) {
            if ($timedOut -and -not $text) {
                $detail = "server self-check timed out after $TimeoutSec s"
            } else {
                $detail = $text
                if (-not $detail) { $detail = "exit code $($process.ExitCode)" }
                $detail = ((@($detail -split "`n") | Select-Object -First 12) -join "`n").Trim()
            }
        }
        return [pscustomobject]@{ Ok = $ok; Detail = $detail }
    } catch {
        return [pscustomobject]@{ Ok = $false; Detail = $_.Exception.Message }
    } finally {
        if ($null -eq $savedToken) {
            Remove-Item Env:\COMPUTER_USE_SESSION_TOKEN -ErrorAction SilentlyContinue
        } else {
            $env:COMPUTER_USE_SESSION_TOKEN = $savedToken
        }
        if ($null -eq $savedParent) {
            Remove-Item Env:\COMPUTER_USE_PARENT_PID -ErrorAction SilentlyContinue
        } else {
            $env:COMPUTER_USE_PARENT_PID = $savedParent
        }
        if ($null -ne $savedReadOnly) { $env:COMPUTER_USE_READ_ONLY = $savedReadOnly }
        Remove-Item -LiteralPath $stdoutPath, $stderrPath, $stdinPath -Force -ErrorAction SilentlyContinue
    }
}

function Test-LauncherStartupSources {
    $issues = New-Object System.Collections.Generic.List[string]
    $state = Get-LauncherLocalChanges
    $ps1Paths = New-Object System.Collections.Generic.List[string]
    if ($state) {
        foreach ($key in ($state.Baseline.files.Keys | Sort-Object)) {
            if ($key -match '\.ps1$') { $ps1Paths.Add($key) }
        }
    }
    foreach ($critical in @("scripts/Start-ComputerUse.ps1", "scripts/update_lib.ps1")) {
        if (-not ($ps1Paths -contains $critical)) { $ps1Paths.Add($critical) }
    }
    foreach ($rel in $ps1Paths) {
        $full = Join-Path $script:Root ($rel -replace '/', [IO.Path]::DirectorySeparatorChar)
        if (-not (Test-Path -LiteralPath $full -PathType Leaf)) { continue }
        $tokens = $null
        $parseErrors = $null
        [void][System.Management.Automation.Language.Parser]::ParseFile($full, [ref]$tokens, [ref]$parseErrors)
        if ($parseErrors -and $parseErrors.Count -gt 0) {
            $issues.Add("PowerShell parse error in ${rel}: $($parseErrors[0].Message)")
        }
    }

    if (-not (Test-Path -LiteralPath $script:ServerScript -PathType Leaf)) {
        $issues.Add("Missing MCP server script: $($script:ServerScript)")
    } elseif ($script:VenvPy -and (Test-Path -LiteralPath $script:VenvPy -PathType Leaf)) {
        $serverCheck = Test-ComputerUseServer -Python $script:VenvPy -Server $script:ServerScript
        if (-not $serverCheck.Ok) {
            $issues.Add("MCP server self-check failed: $($serverCheck.Detail)")
        }
    }

    return [pscustomobject]@{
        Ok     = ($issues.Count -eq 0)
        Issues = @($issues.ToArray())
    }
}

function Resolve-LauncherStartupSources {
    $check = Test-LauncherStartupSources
    if ($check.Ok) { return }

    $issues = @($check.Issues)
    $reasonText = $issues -join "; "
    Write-Warn "Startup check failed: $reasonText"
    $state = Get-LauncherLocalChanges
    $finalIssues = $issues
    if ($state -and $state.Total -gt 0) {
        Write-Warn "Local source modifications detected ($($state.Total) file(s)); attempting recovery with the latest working release..."
        $recovery = Invoke-LocalModificationRecovery -Reason $reasonText -OnLine {
            param([string]$Line)
            Write-Step $Line
        }
        if ($recovery.Status -eq "recovered") {
            Write-Ok $recovery.Message
            $retry = Test-LauncherStartupSources
            if ($retry.Ok) { return }
            $finalIssues = @($retry.Issues)
            Write-Warn "Startup check still fails after recovery: $($finalIssues -join '; ')"
        } else {
            Write-Warn $recovery.Message
            $finalIssues = @($issues) + @($recovery.Message)
        }
    } else {
        Write-Step "No local source modifications were detected; recovery is not attempted."
    }
    Fail "Cannot start: $($finalIssues -join '; ')"
}

# --------------------------------------------------------------- opencode
function Get-OpenCodeVersion {
    param([string]$Path)
    if (-not $Path -or -not (Test-Path -LiteralPath $Path -PathType Leaf)) { return $null }
    $previous = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    $output = $null
    $code = 1
    try {
        $output = & $Path --version 2>$null
        $code = $LASTEXITCODE
    } catch {
        return $null
    } finally {
        $ErrorActionPreference = $previous
    }
    if ($null -eq $code) { $code = 0 }
    if ($code -ne 0) { return $null }
    $text = (($output | ForEach-Object { [string]$_ }) -join "`n")
    $match = [regex]::Match($text, '\d+\.\d+\.\d+')
    if ($match.Success) { return $match.Value }
    return $null
}

function Get-OpenCodeCacheInfo {
    param([string]$Version = $script:OpenCodeVersion)
    # Windows locks a running .exe, so new downloads use a version-named file
    # (opencode-<version>.exe). The legacy opencode.exe is still accepted and
    # remains the stale-cache fallback for older installs.
    $dir = Join-Path $script:Tools "opencode"
    $pinned = Join-Path $dir ("opencode-" + $Version + ".exe")
    $legacy = Join-Path $dir "opencode.exe"
    $stalePath = $null
    $staleVersion = $null
    foreach ($candidate in @($pinned, $legacy)) {
        if (-not (Test-Path -LiteralPath $candidate -PathType Leaf)) { continue }
        $foundVersion = Get-OpenCodeVersion $candidate
        if ($foundVersion -eq $Version) {
            return [pscustomobject]@{
                Pinned        = $candidate
                PinnedVersion = $foundVersion
                Stale         = $null
                StaleVersion  = $null
            }
        }
        if ($foundVersion -and (-not $staleVersion -or [version]$foundVersion -gt [version]$staleVersion)) {
            $stalePath = $candidate
            $staleVersion = $foundVersion
        }
    }
    return [pscustomobject]@{
        Pinned        = $null
        PinnedVersion = $null
        Stale         = $stalePath
        StaleVersion  = $staleVersion
    }
}

function Install-OpenCode {
    param([string]$Version = $script:OpenCodeVersion)
    $version = $Version
    $asset = "opencode-windows-x64.zip"
    $base = "https://github.com/anomalyco/opencode/releases/download/v$version"

    Write-Step "Downloading OpenCode v$version (~130 MB, one time)..."
    $zip = Join-Path $script:Tools "downloads\$asset"
    Save-Download "$base/$asset" $zip

    $expected = Get-SumForAsset "$base/SHA256SUMS" $asset
    if ($expected) {
        Assert-Sha256 $zip $expected "OpenCode v$version"
    } else {
        Write-Warn "No checksum published for OpenCode v$version; skipping verification."
    }

    $staging = Join-Path $script:Tools ("opencode-staging-" + [guid]::NewGuid().ToString("N").Substring(0, 8))
    try {
        Expand-Zip $zip $staging
        $exe = Get-ChildItem $staging -Recurse -Filter "opencode.exe" | Select-Object -First 1
        if (-not $exe) { throw "opencode.exe was not found inside the archive." }
        $stagedVersion = Get-OpenCodeVersion $exe.FullName
        if (-not $stagedVersion) { throw "The downloaded OpenCode binary does not run." }
        if ($stagedVersion -ne $version) {
            throw "Downloaded OpenCode reported version $stagedVersion, expected $version."
        }
        $dir = Join-Path $script:Tools "opencode"
        New-Item -ItemType Directory -Force -Path $dir | Out-Null
        $target = Join-Path $dir ("opencode-" + $version + ".exe")
        try {
            Move-Item -LiteralPath $exe.FullName -Destination $target -Force -ErrorAction Stop
        } catch {
            throw "Could not install $target (close running OpenCode windows and retry): $($_.Exception.Message)"
        }
        Unblock-File $target -ErrorAction SilentlyContinue
        Remove-Item $zip -Force -ErrorAction SilentlyContinue
        return $target
    } finally {
        Remove-Item $staging -Recurse -Force -ErrorAction SilentlyContinue
    }
}

function Resolve-OpenCode {
    param(
        [string]$Version = $script:OpenCodeVersion,
        [switch]$NoVendor,
        [switch]$NoFallback
    )
    $Version = Normalize-OpenCodeVersion $Version
    if (-not $Version) { throw "Invalid OpenCode version." }
    $vendor = Join-Path $script:Root "vendor\opencode\opencode.exe"
    if (-not $NoVendor -and (Test-Path -LiteralPath $vendor -PathType Leaf)) {
        $vendorVersion = Get-OpenCodeVersion $vendor
        if ($vendorVersion -and $vendorVersion -ne $script:OpenCodeVersion) {
            Write-Warn "vendor\opencode\opencode.exe reports v$vendorVersion, expected pinned v$($script:OpenCodeVersion); using the vendor copy."
        }
        return $vendor
    }

    $cache = Get-OpenCodeCacheInfo -Version $Version
    if ($cache.Pinned) { return $cache.Pinned }
    $cached = $cache.Stale
    $cachedVersion = $cache.StaleVersion

    # Prefer the pinned download over a global/PATH opencode: newer OpenCode
    # releases (v2.6.0+) hide free-tier reset times, while the pin shows them.
    $installError = $null
    try {
        return (Install-OpenCode -Version $Version)
    } catch {
        $installError = $_.Exception.Message
    }

    if ($NoFallback) { throw $installError }

    $installLabel = if ($Version -eq $script:OpenCodeVersion) {
        "pinned OpenCode v$Version"
    } else {
        "OpenCode v$Version"
    }
    if ($cachedVersion) {
        Write-Warn "Could not download ${installLabel}: $installError"
        Write-Warn "Using cached OpenCode v$cachedVersion at $cached."
        return $cached
    }

    $onPath = Get-Command opencode -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($onPath) {
        $pathVersion = Get-OpenCodeVersion $onPath.Source
        if (-not $pathVersion) { $pathVersion = "unknown version" }
        Write-Warn "Could not download ${installLabel}: $installError"
        Write-Warn "Falling back to PATH opencode ($pathVersion) at $($onPath.Source)."
        return $onPath.Source
    }

    Fail "OpenCode is not available: $installError`n  Install OpenCode, place opencode.exe in vendor\opencode\, or retry with network access."
}

function Normalize-OpenCodeVersion {
    param([string]$Value)
    $text = ([string]$Value).Trim()
    if ($text -match '^[vV](.+)$') { $text = $Matches[1] }
    if ($text -match '^\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?$') {
        return $text
    }
    return $null
}

function Read-OpenCodePreference {
    $path = Join-Path $script:Tools "opencode-choice.json"
    if (-not (Test-Path -LiteralPath $path -PathType Leaf)) { return $null }
    try {
        $data = Get-Content -LiteralPath $path -Raw -Encoding UTF8 | ConvertFrom-Json
        if ($null -eq $data -or $data -isnot [System.Management.Automation.PSCustomObject]) {
            throw "expected a JSON object"
        }
        $source = ([string]$data.source).Trim().ToLowerInvariant()
        $rawVersion = ([string]$data.version).Trim()
        $version = Normalize-OpenCodeVersion $rawVersion
        if ($source -eq "version") {
            if (-not $version) { throw "invalid version '$rawVersion'" }
        } elseif ($source -eq "path") {
            if (-not $version) {
                if ($rawVersion) { $version = $rawVersion } else { $version = "unknown" }
            }
        } else {
            throw "invalid source '$source'"
        }
        $declined = @()
        if ($data.declinedRecommended) {
            $declined = @($data.declinedRecommended | ForEach-Object { [string]$_ })
        }
        $history = @()
        if ($data.history) { $history = @($data.history) }
        $savedPath = $null
        if ($null -ne $data.path -and [string]$data.path) { $savedPath = [string]$data.path }
        $seen = $null
        if ($null -ne $data.seenRecommended) { $seen = [string]$data.seenRecommended }
        return [pscustomobject]@{
            version             = $version
            source              = $source
            path                = $savedPath
            seenRecommended     = $seen
            declinedRecommended = @($declined)
            history             = @($history)
        }
    } catch {
        Write-Warn "Could not read OpenCode preference ${path}: $($_.Exception.Message); ignoring it."
        return $null
    }
}

function Save-OpenCodePreference {
    param($Preference)
    $path = Join-Path $script:Tools "opencode-choice.json"
    $temporary = "$path.tmp-$([guid]::NewGuid().ToString('N'))"
    try {
        New-Item -ItemType Directory -Force -Path $script:Tools | Out-Null
        $json = $Preference | ConvertTo-Json -Depth 8
        [IO.File]::WriteAllText($temporary, ($json + "`n"), (New-Object Text.UTF8Encoding($false)))
        Move-Item -LiteralPath $temporary -Destination $path -Force
        return $true
    } catch {
        Write-Warn "Could not save OpenCode preference ${path}: $($_.Exception.Message)"
        Remove-Item -LiteralPath $temporary -Force -ErrorAction SilentlyContinue
        return $false
    }
}

function New-OpenCodePreference {
    param(
        [string]$Version,
        [string]$Source,
        $Previous = $null,
        [string]$SavedPath = $null,
        [string]$Action = "select"
    )
    $history = New-Object System.Collections.ArrayList
    if ($Previous -and $Previous.history) {
        foreach ($entry in @($Previous.history)) { [void]$history.Add($entry) }
    }
    $entry = [ordered]@{
        at          = [DateTime]::UtcNow.ToString("yyyy-MM-ddTHH:mm:ssZ")
        action      = $Action
        to          = $Version
        source      = $Source
        recommended = $script:OpenCodeVersion
    }
    if ($Previous -and $Previous.version) { $entry["from"] = [string]$Previous.version }
    [void]$history.Add([pscustomobject]$entry)
    while ($history.Count -gt 25) { $history.RemoveAt(0) }
    $declined = @()
    if ($Previous -and $Previous.declinedRecommended) {
        $declined = @($Previous.declinedRecommended)
    }
    return [pscustomobject]@{
        version             = $Version
        source              = $Source
        path                = $SavedPath
        seenRecommended     = $script:OpenCodeVersion
        declinedRecommended = @($declined)
        history             = @($history)
    }
}

function Find-OpenCodePathInfo {
    $onPath = Get-Command opencode -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $onPath) { return $null }
    $foundVersion = Get-OpenCodeVersion $onPath.Source
    return [pscustomobject]@{ Path = [string]$onPath.Source; Version = $foundVersion }
}

function Read-OpenCodeAnswer {
    param([string]$PromptText, [scriptblock]$Ask = $null)
    try {
        if ($Ask) { return [string](& $Ask $PromptText) }
        return [string](Read-Host $PromptText)
    } catch {
        return $null
    }
}

function Test-OpenCodeInteractive {
    if ($env:COMPUTER_USE_NO_OPENCODE_PROMPT -match '^(1|true|yes|on)$') { return $false }
    try {
        if ([Console]::IsInputRedirected -or -not [Environment]::UserInteractive) { return $false }
    } catch {
        return $false
    }
    return $true
}

function Select-FirstOpenCode {
    param(
        $PathInfo = $null,
        [scriptblock]$Ask = $null,
        $Previous = $null
    )
    if ($null -eq $PathInfo) { $PathInfo = Find-OpenCodePathInfo }
    while ($true) {
        $options = New-Object System.Collections.ArrayList
        [void]$options.Add([pscustomobject]@{
            Kind  = "recommended"
            Value = $script:OpenCodeVersion
            Label = "Recommended - v$($script:OpenCodeVersion): $($script:OpenCodeRecommendedNote)"
        })
        $seen = @($script:OpenCodeVersion)
        foreach ($known in @($script:OpenCodeKnownGood)) {
            $normalized = Normalize-OpenCodeVersion $known.Version
            if (-not $normalized -or $seen -contains $normalized) { continue }
            $seen += $normalized
            [void]$options.Add([pscustomobject]@{
                Kind  = "version"
                Value = $normalized
                Label = "Tested older - v${normalized}: $($known.Note)"
            })
        }
        if ($PathInfo -and $PathInfo.Path) {
            $pathVersion = if ($PathInfo.Version) { $PathInfo.Version } else { "unknown version" }
            [void]$options.Add([pscustomobject]@{
                Kind  = "path"
                Value = [string]$PathInfo.Path
                Label = "Use OpenCode on PATH - v${pathVersion}: $($PathInfo.Path)"
            })
        }
        [void]$options.Add([pscustomobject]@{
            Kind  = "custom"
            Value = $null
            Label = "Enter a specific version (for example 2.5.1 or v2.6.2)"
        })

        Write-Host ""
        Write-Host "  OpenCode setup (first run)" -ForegroundColor Cyan
        Write-Host "  Recommended: v$($script:OpenCodeVersion) - $($script:OpenCodeRecommendedNote)" -ForegroundColor DarkGray
        for ($i = 0; $i -lt $options.Count; $i++) {
            Write-Host ("    [{0}] {1}" -f ($i + 1), $options[$i].Label)
        }
        $answer = Read-OpenCodeAnswer "  Select [1]: " $Ask
        if ($null -eq $answer) { throw "OpenCode version selection cancelled." }
        $answer = $answer.Trim()
        if (-not $answer) { $answer = "1" }
        $choiceIndex = 0
        if (-not [int]::TryParse($answer, [ref]$choiceIndex) -or
            $choiceIndex -lt 1 -or $choiceIndex -gt $options.Count) {
            Write-Warn "Invalid choice '$answer'. Enter a number from 1 to $($options.Count)."
            continue
        }
        $choice = $options[$choiceIndex - 1]
        if ($choice.Kind -eq "path") {
            $chosenPath = [string]$choice.Value
            if (-not $chosenPath -or -not (Test-Path -LiteralPath $chosenPath -PathType Leaf)) {
                Write-Warn "PATH OpenCode is no longer available at $chosenPath."
                $PathInfo = Find-OpenCodePathInfo
                continue
            }
            $actual = Get-OpenCodeVersion $chosenPath
            if (-not $actual) { $actual = "unknown" }
            $action = if ($Previous) { "reselect" } else { "select" }
            $pref = New-OpenCodePreference -Version $actual -Source "path" -Previous $Previous -SavedPath $chosenPath -Action $action
            return [pscustomobject]@{ Preference = $pref; Binary = $chosenPath }
        }
        if ($choice.Kind -eq "custom") {
            $goBack = $false
            while (-not $goBack) {
                $raw = Read-OpenCodeAnswer "  Version (blank to go back): " $Ask
                if ($null -eq $raw) { throw "OpenCode version selection cancelled." }
                if (-not $raw.Trim()) { $goBack = $true; break }
                $version = Normalize-OpenCodeVersion $raw
                if (-not $version) {
                    Write-Warn "'$($raw.Trim())' is not a valid version; expected something like 2.5.1."
                    continue
                }
                if ($seen -notcontains $version) {
                    Write-Step "OpenCode v$version is not in this launcher's tested list; trying it anyway."
                }
                $binary = $null
                $errorText = $null
                try {
                    $binary = Resolve-OpenCode -Version $version -NoVendor -NoFallback
                } catch {
                    $errorText = $_.Exception.Message
                }
                if ($binary) {
                    $action = if ($Previous) { "update" } else { "select" }
                    $pref = New-OpenCodePreference -Version $version -Source "version" -Previous $Previous -Action $action
                    return [pscustomobject]@{ Preference = $pref; Binary = $binary }
                }
                Write-Warn "Could not install OpenCode v${version}: $errorText"
                Write-Step "Check the version number and network, or enter another version."
            }
            continue
        }
        $version = [string]$choice.Value
        $binary = $null
        $errorText = $null
        try {
            $binary = Resolve-OpenCode -Version $version -NoVendor -NoFallback
        } catch {
            $errorText = $_.Exception.Message
        }
        if ($binary) {
            $action = if ($Previous) { "update" } else { "select" }
            $pref = New-OpenCodePreference -Version $version -Source "version" -Previous $Previous -Action $action
            return [pscustomobject]@{ Preference = $pref; Binary = $binary }
        }
        Write-Warn "Could not install OpenCode v${version}: $errorText"
        Write-Step "Choose another option, retry, or press Ctrl+C to cancel."
    }
}

function Select-OpenCodeRecommendationUpdate {
    param(
        $State,
        [string]$CurrentVersion,
        [scriptblock]$Ask = $null
    )
    $recommended = $script:OpenCodeVersion
    Write-Host ""
    Write-Host "  OpenCode recommendation changed" -ForegroundColor Cyan
    Write-Host "  This launcher now recommends v${recommended}: $($script:OpenCodeRecommendedNote)" -ForegroundColor DarkGray
    Write-Host "  You are using v${CurrentVersion}."
    $answer = Read-OpenCodeAnswer "  Switch to v${recommended}? [y/N]: " $Ask
    if ($null -eq $answer) { $answer = "" }
    if ($answer.Trim().ToLowerInvariant() -in @("y", "yes")) {
        $binary = $null
        $errorText = $null
        try {
            $binary = Resolve-OpenCode -Version $recommended -NoVendor -NoFallback
        } catch {
            $errorText = $_.Exception.Message
        }
        if ($binary) {
            $pref = New-OpenCodePreference -Version $recommended -Source "version" -Previous $State -Action "switch"
            return [pscustomobject]@{ Preference = $pref; Binary = $binary; Switched = $true }
        }
        Write-Warn "Could not install recommended OpenCode v${recommended}: $errorText"
        Write-Warn "Keeping v${CurrentVersion}; switch later with -OpenCodeVersion $recommended."
        return [pscustomobject]@{ Preference = $State; Binary = $null; Switched = $false }
    }
    $declined = @()
    if ($State.declinedRecommended) { $declined = @($State.declinedRecommended) }
    if ($declined -notcontains $recommended) { $declined += $recommended }
    if ($declined.Count -gt 10) { $declined = @($declined | Select-Object -Last 10) }
    $history = @()
    if ($State.history) { $history = @($State.history) }
    $history += [pscustomobject][ordered]@{
        at          = [DateTime]::UtcNow.ToString("yyyy-MM-ddTHH:mm:ssZ")
        action      = "decline"
        from        = $CurrentVersion
        to          = $CurrentVersion
        source      = [string]$State.source
        recommended = $recommended
    }
    if ($history.Count -gt 25) { $history = @($history | Select-Object -Last 25) }
    $pref = [pscustomobject]@{
        version             = [string]$State.version
        source              = [string]$State.source
        path                = $State.path
        seenRecommended     = $recommended
        declinedRecommended = @($declined)
        history             = @($history)
    }
    return [pscustomobject]@{ Preference = $pref; Binary = $null; Switched = $false }
}

function Resolve-OpenCodeForLaunch {
    param(
        [switch]$Interactive,
        [string]$RequestedVersion = $null,
        [scriptblock]$Ask = $null
    )
    if ($env:COMPUTER_USE_NO_OPENCODE_PROMPT -match '^(1|true|yes|on)$') {
        $Interactive = $false
    }
    $vendor = Join-Path $script:Root "vendor\opencode\opencode.exe"
    if (Test-Path -LiteralPath $vendor -PathType Leaf) { return Resolve-OpenCode }

    $state = Read-OpenCodePreference
    $pathInfo = Find-OpenCodePathInfo

    if ($RequestedVersion) {
        $requested = Normalize-OpenCodeVersion $RequestedVersion
        if (-not $requested) {
            Fail "Invalid OpenCode version '$RequestedVersion'. Use a version such as 2.5.1."
        }
        $binary = $null
        try {
            $binary = Resolve-OpenCode -Version $requested -NoVendor -NoFallback
        } catch {
            Fail "Could not install OpenCode v${requested}: $($_.Exception.Message)`n  Check the version number and network, then try again."
        }
        $action = if ($state) { "switch" } else { "select" }
        $pref = New-OpenCodePreference -Version $requested -Source "version" -Previous $state -Action $action
        $null = Save-OpenCodePreference $pref
        Write-Ok "OpenCode preference saved: v$requested"
        return $binary
    }

    if ($null -eq $state) {
        if (-not $Interactive) { return Resolve-OpenCode }
        $selection = $null
        try {
            $selection = Select-FirstOpenCode -PathInfo $pathInfo -Ask $Ask
        } catch {
            Fail $_.Exception.Message
        }
        $null = Save-OpenCodePreference $selection.Preference
        Write-Ok "OpenCode preference saved: v$($selection.Preference.version) ($(Join-Path $script:Tools 'opencode-choice.json'))"
        return $selection.Binary
    }

    $source = ([string]$state.source).ToLowerInvariant()
    $binary = $null
    $currentVersion = [string]$state.version
    $selectedVersion = $null

    if ($source -eq "path") {
        $savedPath = [string]$state.path
        if ($savedPath -and (Test-Path -LiteralPath $savedPath -PathType Leaf)) {
            $binary = $savedPath
            $liveVersion = Get-OpenCodeVersion $binary
            if ($liveVersion) { $currentVersion = $liveVersion }
        } else {
            $missingPath = if ($savedPath) { $savedPath } else { "(none)" }
            Write-Warn "Saved PATH OpenCode is missing: $missingPath"
            if ($Interactive) {
                $selection = $null
                try {
                    $selection = Select-FirstOpenCode -PathInfo $pathInfo -Ask $Ask -Previous $state
                } catch {
                    Fail $_.Exception.Message
                }
                $null = Save-OpenCodePreference $selection.Preference
                return $selection.Binary
            }
            if ($pathInfo -and $pathInfo.Path) { return [string]$pathInfo.Path }
            return Resolve-OpenCode
        }
    } elseif ($source -eq "version") {
        $selectedVersion = Normalize-OpenCodeVersion $state.version
        if (-not $selectedVersion) {
            Write-Warn "OpenCode preference has an invalid version '$($state.version)'; resetting."
            if ($Interactive) {
                $selection = $null
                try {
                    $selection = Select-FirstOpenCode -PathInfo $pathInfo -Ask $Ask -Previous $state
                } catch {
                    Fail $_.Exception.Message
                }
                $null = Save-OpenCodePreference $selection.Preference
                return $selection.Binary
            }
            return Resolve-OpenCode
        }
        $currentVersion = $selectedVersion
    } else {
        Write-Warn "OpenCode preference has an invalid source '$source'; resetting."
        if ($Interactive) {
            $selection = $null
            try {
                $selection = Select-FirstOpenCode -PathInfo $pathInfo -Ask $Ask -Previous $state
            } catch {
                Fail $_.Exception.Message
            }
            $null = Save-OpenCodePreference $selection.Preference
            return $selection.Binary
        }
        return Resolve-OpenCode
    }

    $recommended = $script:OpenCodeVersion
    $declined = @()
    if ($state.declinedRecommended) { $declined = @($state.declinedRecommended) }
    if ($Interactive -and
        $currentVersion -ne $recommended -and
        $declined -notcontains $recommended -and
        [string]$state.seenRecommended -ne $recommended) {
        $update = $null
        try {
            $update = Select-OpenCodeRecommendationUpdate -State $state -CurrentVersion $currentVersion -Ask $Ask
        } catch {
            $update = [pscustomobject]@{ Preference = $state; Binary = $null; Switched = $false }
        }
        if ($update.Switched -and $update.Binary) {
            $null = Save-OpenCodePreference $update.Preference
            Write-Ok "OpenCode switched to v$($update.Preference.version)."
            return $update.Binary
        }
        $oldJson = $state | ConvertTo-Json -Depth 8 -Compress
        $newJson = $update.Preference | ConvertTo-Json -Depth 8 -Compress
        if ($oldJson -ne $newJson) {
            $null = Save-OpenCodePreference $update.Preference
        }
    }

    if ($source -eq "path" -and $binary) { return $binary }
    if ($selectedVersion) { return Resolve-OpenCode -Version $selectedVersion -NoVendor }
    return Resolve-OpenCode
}

function Write-OpenCodeStatus {
    Write-Step "OpenCode recommended: v$($script:OpenCodeVersion) - $($script:OpenCodeRecommendedNote)"
    $testedParts = @()
    foreach ($known in @($script:OpenCodeKnownGood)) {
        $testedParts += "v$($known.Version) ($($known.Note))"
    }
    Write-Step ("OpenCode tested: " + ($testedParts -join "; "))
    $vendor = Join-Path $script:Root "vendor\opencode\opencode.exe"
    if (Test-Path -LiteralPath $vendor -PathType Leaf) {
        $vendorVersion = Get-OpenCodeVersion $vendor
        if (-not $vendorVersion) { $vendorVersion = "unknown" }
        Write-Step "OpenCode source: vendor\ copy v$vendorVersion (user-managed; never updated automatically)"
        return
    }
    $preference = Read-OpenCodePreference
    if (-not $preference) {
        Write-Step "OpenCode choice: none yet (first interactive launch asks; -OpenCodeVersion X.Y.Z switches without prompting)"
        return
    }
    if ($preference.source -eq "path") {
        $savedPath = [string]$preference.path
        $liveVersion = $null
        if ($savedPath -and (Test-Path -LiteralPath $savedPath -PathType Leaf)) {
            $liveVersion = Get-OpenCodeVersion $savedPath
        }
        if (-not $liveVersion) { $liveVersion = [string]$preference.version }
        if (-not $liveVersion) { $liveVersion = "unknown" }
        Write-Step "OpenCode choice: PATH v${liveVersion} ($savedPath)"
    } else {
        Write-Step "OpenCode choice: v$($preference.version) (saved in $(Join-Path $script:Tools 'opencode-choice.json'))"
    }
    $declined = @()
    if ($preference.declinedRecommended) { $declined = @($preference.declinedRecommended) }
    if ($preference.source -eq "version" -and
        [string]$preference.version -ne $script:OpenCodeVersion -and
        $declined -notcontains $script:OpenCodeVersion) {
        Write-Step "New recommended OpenCode: v$($script:OpenCodeVersion) (asked once on the next interactive launch)"
    }
    $history = @()
    if ($preference.history) { $history = @($preference.history) }
    if ($history.Count -gt 0) {
        Write-Step "OpenCode history ($($history.Count) event(s), latest first):"
        $start = [Math]::Max(0, $history.Count - 3)
        for ($i = $history.Count - 1; $i -ge $start; $i--) {
            $entry = $history[$i]
            $from = if ($entry.from) { [string]$entry.from } else { "?" }
            Write-Host ("    {0}  {1}  v{2} -> v{3} [{4}; recommended v{5}]" -f
                $entry.at, $entry.action, $from, $entry.to, $entry.source, $entry.recommended)
        }
    }
}

# --------------------------------------------------------------- uv
function Install-Uv {
    $version = $script:UvVersion
    $asset = "uv-x86_64-pc-windows-msvc.zip"
    $base = "https://github.com/astral-sh/uv/releases/download/$version"

    Write-Step "Downloading uv v$version (~25 MB, one time)..."
    $zip = Join-Path $script:Tools "downloads\$asset"
    Save-Download "$base/$asset" $zip

    $sumText = $null
    try { $sumText = (Get-TextContent "$base/$asset.sha256").Trim() } catch { }
    if ($sumText) {
        Assert-Sha256 $zip ($sumText -split '\s+')[0] "uv v$version"
    }

    $dir = Join-Path $script:Tools "uv"
    Expand-Zip $zip $dir
    $exe = Get-ChildItem $dir -Recurse -Filter "uv.exe" | Select-Object -First 1
    if (-not $exe) { throw "uv.exe was not found inside the archive." }
    $target = Join-Path $script:Tools "uv.exe"
    Move-Item $exe.FullName $target -Force
    Remove-Item $dir -Recurse -Force -ErrorAction SilentlyContinue
    Remove-Item $zip -Force -ErrorAction SilentlyContinue
    Unblock-File $target -ErrorAction SilentlyContinue
    return $target
}

function Resolve-Uv {
    $vendor = Join-Path $script:Root "vendor\uv\uv.exe"
    if (Test-Path $vendor) { return $vendor }

    $cached = Join-Path $script:Tools "uv.exe"
    if (Test-Path $cached) { return $cached }

    $onPath = Get-Command uv -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($onPath) { return $onPath.Source }

    try {
        return (Install-Uv)
    } catch {
        Write-Warn "Could not download uv: $($_.Exception.Message)"
        return $null
    }
}

# --------------------------------------------------------------- prerequisites
if ($Status) {
    Show-LauncherStatus
    exit 0
}
Show-LauncherHeader
if (-not $noUpdateMode) { Write-Step "Checking GitHub for launcher updates..." }
$isGitCheckout = Test-Path -LiteralPath (Join-Path $script:Root ".git")
$updateResult = if ($isGitCheckout) {
    Update-LauncherRepo -PassThru `
        -OnUpdateStart { Show-UpdatePanel "LAUNCHER UPDATE LOG" } `
        -OnLine { param([string]$Line) Write-UpdateLog $Line }
} else {
    Update-ReleaseFolder -PassThru `
        -OnUpdateStart { Show-UpdatePanel "LAUNCHER UPDATE LOG" } `
        -OnLine { param([string]$Line) Write-UpdateLog $Line }
}
if ($updateResult) {
    switch ($updateResult.Status) {
        "updated" {
            Close-UpdatePanel "Update complete - ready for launch" Green
            Start-Sleep -Milliseconds 1200
            Clear-LauncherScreen
            Show-LauncherHeader
            Write-Ok $updateResult.Message
        }
        "failed" {
            # Keep the pane on screen so the failing git output can be read.
            Close-UpdatePanel "Update failed - continuing with local version" Yellow
            Write-Warn $updateResult.Message
        }
        default {
            if ($updateResult.Message) {
                if ($updateResult.Warning) { Write-Warn $updateResult.Message }
                else { Write-Step $updateResult.Message }
            }
        }
    }
}

# Local source edits are deliberately kept across updates, but they can break
# the launcher or the MCP server. Warn about them on every startup and make the
# recovery path visible before anything is launched.
$localState = Get-LauncherLocalChanges
if ($localState -and $localState.Total -gt 0) {
    $null = Show-LocalModificationWarning $localState
}

if (-not (Test-Path $script:ServerScript)) {
    Write-Warn "Missing MCP server script: $script:ServerScript"
    $repairState = Get-LauncherLocalChanges
    if ($repairState -and $repairState.Total -gt 0) {
        Write-Warn "Local source modifications detected; attempting recovery before setup..."
        $earlyRecovery = Invoke-LocalModificationRecovery -Reason "missing MCP server script"
        if ($earlyRecovery.Status -eq "recovered") {
            Write-Ok $earlyRecovery.Message
        } else {
            Write-Warn $earlyRecovery.Message
        }
    }
    if (-not (Test-Path $script:ServerScript)) {
        Fail "Missing $script:ServerScript. Keep the scripts folder next to Computer-Use.cmd."
    }
}
if (-not (Test-Path $script:LogDir)) {
    New-Item -ItemType Directory -Force -Path $script:LogDir | Out-Null
}
if (-not (Test-Path $script:Tools)) {
    New-Item -ItemType Directory -Force -Path $script:Tools | Out-Null
}

if ($PrepareVendor) {
    $script:OpenCode = Resolve-OpenCode
} else {
    $openCodeInteractive = (Test-OpenCodeInteractive) -and -not $SelfTest -and -not $PrintConfig -and -not $Status
    $script:OpenCode = Resolve-OpenCodeForLaunch -Interactive:$openCodeInteractive -RequestedVersion $requestedOpenCodeVersion
}
$script:Uv = Resolve-Uv
if (-not $script:Uv) {
    $script:Py = (Get-Command python -ErrorAction SilentlyContinue | Select-Object -First 1)
    if (-not $script:Py) {
        Fail "Need uv or python to build the isolated runtime.`n  Put uv.exe in vendor\uv\ or run once with network access."
    }
    $script:Py = $script:Py.Source
}

# Keep the portable toolchain inside this folder.
$env:UV_PYTHON_INSTALL_DIR = Join-Path $script:Tools "python"
$env:UV_CACHE_DIR = Join-Path $script:Tools "uv-cache"

$opencodeLabel = $script:OpenCode
if ($script:OpenCode -like "*\vendor\opencode\opencode.exe" -or
    $script:OpenCode -like "*\.runtime\tools\opencode\opencode*.exe") {
    $opencodeLabel = "$script:OpenCode (portable)"
}
Write-Step "OpenCode: $opencodeLabel"
if ($script:Uv) { Write-Step "uv:       $script:Uv" }

# --------------------------------------------------------- portable toolchain
if ($PrepareVendor) {
    $vendorOpenCodeFile = Join-Path $script:Root "vendor\opencode\opencode.exe"
    $vendorUvFile = Join-Path $script:Root "vendor\uv\uv.exe"
    if ((Test-Path $vendorOpenCodeFile) -and (Test-Path $vendorUvFile)) {
        Write-Host ""
        Write-Ok "vendor\ already contains the pinned portable toolchain; nothing to do."
        Write-Step "Delete vendor\opencode\opencode.exe and vendor\uv\uv.exe to rebuild it."
        exit 0
    }

    Write-Host ""
    Write-Step "Preparing the portable toolchain in vendor\ (no npm/Node needed)..."
    try {
        $cache = Get-OpenCodeCacheInfo
        if ($cache.Pinned) {
            $cachedOpenCode = $cache.Pinned
        } else {
            $cachedOpenCode = Install-OpenCode
        }
        $vendorOpenCode = Join-Path $script:Root "vendor\opencode"
        New-Item -ItemType Directory -Force -Path $vendorOpenCode | Out-Null
        Copy-Item $cachedOpenCode (Join-Path $vendorOpenCode "opencode.exe") -Force

        $cachedUv = Join-Path $script:Tools "uv.exe"
        if (-not (Test-Path $cachedUv)) { $null = Install-Uv }
        $vendorUv = Join-Path $script:Root "vendor\uv"
        New-Item -ItemType Directory -Force -Path $vendorUv | Out-Null
        Copy-Item $cachedUv (Join-Path $vendorUv "uv.exe") -Force
    } catch {
        Fail "Could not prepare the portable toolchain: $($_.Exception.Message)"
    }
    $bundleSize = [math]::Round((Get-ChildItem (Join-Path $script:Root "vendor") -Recurse -File | Measure-Object Length -Sum).Sum / 1MB, 1)
    Write-Host ""
    Write-Ok "vendor\ toolchain is ready ($bundleSize MB)."
    Write-Step "On another PC the first run still downloads Python and packages (OpenCode needs internet anyway)."
    Write-Step "If you also copy .runtime, its bundled Python/uv cache lets the venv rebuild without re-downloading."
    Write-Step "That rebuild restores the native tools."
    exit 0
}

# ----------------------------------------------------------- private VC++ runtime
# pywin32's win32ui.pyd links against mfc140u.dll (MFC) from the Microsoft
# Visual C++ 2015-2022 x64 Redistributable, and the CRT DLLs it depends on. A
# fresh Windows installation often has no VC++ redistributable at all, so
# `import pywinauto` fails with "DLL load failed while importing win32ui".
#
# Instead of installing anything system-wide (which needs admin rights and
# breaks the "everything lives in .runtime" promise), the launcher extracts the
# needed x64 runtime DLLs from Microsoft's official vc_redist.x64.exe bundle
# into .runtime\tools\vcredist\x64 and copies them next to the private Python,
# where the Windows loader picks them up for this folder's venv only.
$script:VcRedistUrl = "https://aka.ms/vs/17/release/vc_redist.x64.exe"
$script:VcRuntimeDlls = @(
    "concrt140.dll",
    "mfc140.dll", "mfc140enu.dll", "mfc140u.dll", "mfcm140.dll", "mfcm140u.dll",
    "msvcp140.dll", "msvcp140_1.dll", "msvcp140_2.dll",
    "msvcp140_atomic_wait.dll", "msvcp140_codecvt_ids.dll",
    "vcruntime140.dll", "vcruntime140_1.dll", "vcruntime140_threads.dll"
)
$script:VcRuntimeRepairAttempted = $false

function Find-BundleCabinet {
    # A WiX Burn bundle (vc_redist.x64.exe) carries its payloads in a CAB (and a
    # small UX CAB) appended to the executable. Return the largest valid "MSCF"
    # cabinet header in the bytes, or $null when there is none.
    param([byte[]]$Bytes)
    if (-not $Bytes -or $Bytes.Length -lt 36) { return $null }
    $text = [Text.Encoding]::GetEncoding(28591).GetString($Bytes)
    $bestOffset = [int64]-1
    $bestSize = [int64]0
    $index = $text.IndexOf("MSCF", [StringComparison]::Ordinal)
    while ($index -ge 0 -and $index -le $Bytes.Length - 36) {
        $reserved1 = [BitConverter]::ToUInt32($Bytes, $index + 4)
        $size = [int64][BitConverter]::ToUInt32($Bytes, $index + 8)
        $reserved2 = [BitConverter]::ToUInt32($Bytes, $index + 12)
        $coffFiles = [BitConverter]::ToUInt32($Bytes, $index + 16)
        $reserved3 = [BitConverter]::ToUInt32($Bytes, $index + 20)
        $versionMinor = $Bytes[$index + 24]
        $versionMajor = $Bytes[$index + 25]
        if ($reserved1 -eq 0 -and $reserved2 -eq 0 -and $reserved3 -eq 0 -and
            $coffFiles -ge 36 -and $coffFiles -lt $size -and
            $versionMajor -eq 1 -and $versionMinor -eq 3 -and $size -ge 36 -and
            ($index + $size) -le $Bytes.Length) {
            if ($size -gt $bestSize) {
                $bestSize = $size
                $bestOffset = [int64]$index
            }
        }
        if ($index + 1 -ge $text.Length) { break }
        $index = $text.IndexOf("MSCF", $index + 1, [StringComparison]::Ordinal)
    }
    if ($bestOffset -lt 0) { return $null }
    return [pscustomobject]@{ Offset = $bestOffset; Size = $bestSize }
}

function Expand-CabinetFile {
    # Wrap Windows' built-in expand.exe. With -List it returns the entry names
    # reported by "expand -D"; otherwise it extracts the cabinet to Destination.
    param([string]$Cabinet, [string]$Destination = "", [switch]$List)
    $expand = Join-Path $env:WINDIR "System32\expand.exe"
    if (-not (Test-Path -LiteralPath $expand -PathType Leaf)) {
        $command = Get-Command expand.exe -CommandType Application -ErrorAction SilentlyContinue |
            Select-Object -First 1
        if (-not $command) { throw "expand.exe was not found; cannot unpack the VC++ runtime bundle." }
        $expand = $command.Source
    }
    $previous = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        if ($List) {
            $output = & $expand "-D" $Cabinet 2>&1
        } else {
            if (-not (Test-Path -LiteralPath $Destination -PathType Container)) {
                New-Item -ItemType Directory -Force -Path $Destination | Out-Null
            }
            $output = & $expand "-F:*" $Cabinet $Destination 2>&1
        }
        $code = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $previous
    }
    if ($code -ne 0) { throw "expand.exe failed ($code) for $Cabinet" }
    return @($output | ForEach-Object { [string]$_ })
}

function Test-MicrosoftSignedFile {
    # True only for files with a valid Authenticode signature whose signer
    # organization is Microsoft Corporation.
    param([string]$Path)
    try {
        $signature = Get-AuthenticodeSignature -LiteralPath $Path -ErrorAction Stop
        if ($signature.Status -ne "Valid") { return $false }
        if (-not $signature.SignerCertificate) { return $false }
        return ($signature.SignerCertificate.Subject -match 'O=Microsoft Corporation')
    } catch {
        return $false
    }
}

function Expand-VcRedistBundle {
    # Extract the x64 MFC/CRT DLLs from the downloaded vc_redist.x64.exe bundle
    # into Destination. The bundle and every extracted DLL must be validly
    # signed by Microsoft. Returns the list of extracted DLL names.
    param(
        [string]$BundlePath,
        [string]$Destination,
        [string[]]$DllNames
    )
    if (-not (Test-Path -LiteralPath $BundlePath -PathType Leaf)) {
        throw "VC++ redistributable bundle not found: $BundlePath"
    }
    if (-not (Test-MicrosoftSignedFile $BundlePath)) {
        throw "The downloaded vc_redist.x64.exe is not validly signed by Microsoft."
    }
    $bytes = [IO.File]::ReadAllBytes($BundlePath)
    $cab = Find-BundleCabinet -Bytes $bytes
    if (-not $cab) { throw "Could not find the payload cabinet inside vc_redist.x64.exe." }

    $work = Join-Path ([IO.Path]::GetTempPath()) ("cu-vcredist-" + [Guid]::NewGuid().ToString("N"))
    try {
        New-Item -ItemType Directory -Force -Path $work | Out-Null
        $outer = Join-Path $work "bundle.cab"
        $stream = [IO.File]::Create($outer)
        try {
            $stream.Write($bytes, [int]$cab.Offset, [int]$cab.Size)
        } finally {
            $stream.Dispose()
        }
        $bytes = $null
        $outerDir = Join-Path $work "outer"
        [void](Expand-CabinetFile -Cabinet $outer -Destination $outerDir)

        $wanted = @{}
        foreach ($name in $DllNames) { $wanted[$name.ToLowerInvariant()] = $true }
        if (-not (Test-Path -LiteralPath $Destination -PathType Container)) {
            New-Item -ItemType Directory -Force -Path $Destination | Out-Null
        }
        $extracted = New-Object System.Collections.Generic.List[string]
        $slot = 0
        foreach ($payload in @(Get-ChildItem -LiteralPath $outerDir -File)) {
            # The outer cabinet holds nested payload cabinets; the amd64 DLLs
            # live in a couple of them, named <dll>_amd64.
            $head = New-Object byte[] 4
            $reader = [IO.File]::OpenRead($payload.FullName)
            try { [void]$reader.Read($head, 0, 4) } finally { $reader.Dispose() }
            if (-not ($head[0] -eq 0x4D -and $head[1] -eq 0x53 -and
                      $head[2] -eq 0x43 -and $head[3] -eq 0x46)) { continue }
            $listing = Expand-CabinetFile -Cabinet $payload.FullName -List
            $entries = New-Object System.Collections.Generic.List[string]
            foreach ($line in $listing) {
                if ($line -match ':\s+(\S+)\s*$') {
                    $entry = $Matches[1]
                    if ($entry -match '^(?<dll>.+\.dll)_amd64$' -and
                        $wanted.ContainsKey($Matches['dll'].ToLowerInvariant())) {
                        $entries.Add($entry)
                    }
                }
            }
            if ($entries.Count -eq 0) { continue }
            $slot++
            $sub = Join-Path $work ("payload" + $slot)
            [void](Expand-CabinetFile -Cabinet $payload.FullName -Destination $sub)
            foreach ($entry in $entries) {
                $file = Get-ChildItem -LiteralPath $sub -File |
                    Where-Object { $_.Name -ieq $entry } |
                    Select-Object -First 1
                if (-not $file) { continue }
                if (-not (Test-MicrosoftSignedFile $file.FullName)) {
                    throw "Extracted $entry is not validly signed by Microsoft."
                }
                $dll = $entry -replace '_amd64$', ''
                $dest = Join-Path $Destination $dll
                Copy-Item -LiteralPath $file.FullName -Destination $dest -Force
                Unblock-File -LiteralPath $dest -ErrorAction SilentlyContinue
                if (-not $extracted.Contains($dll)) { $extracted.Add($dll) }
            }
        }
        $missing = @($DllNames | Where-Object { -not $extracted.Contains($_) })
        if ($missing.Count -gt 0) {
            throw "vc_redist.x64.exe did not provide: $($missing -join ', ')"
        }
        return @($extracted.ToArray())
    } finally {
        Remove-Item -LiteralPath $work -Recurse -Force -ErrorAction SilentlyContinue
    }
}

function Get-LocalVcRuntimeTargets {
    # Folders inside .runtime where the private VC++ DLLs can live:
    #   * a uv-managed Python under .runtime\tools\python (next to python.exe,
    #     which is always on the Windows DLL search path), or
    #   * when the venv falls back to a system Python, pywin32's own DLL folder
    #     inside the venv (pywin32_system32, else pythonwin). A system Python
    #     installation is never modified.
    param([string]$ToolsDir, [string]$Venv)
    $targets = New-Object System.Collections.Generic.List[string]
    $toolsFull = [IO.Path]::GetFullPath($ToolsDir).TrimEnd('\') + '\'
    $homeDir = ""
    $venvConfig = Join-Path $Venv "pyvenv.cfg"
    if (Test-Path -LiteralPath $venvConfig -PathType Leaf) {
        foreach ($line in @(Get-Content -LiteralPath $venvConfig -ErrorAction SilentlyContinue)) {
            if ([string]$line -match '^\s*home\s*=\s*(.+?)\s*$') { $homeDir = $Matches[1] }
        }
    }
    if ($homeDir -and (Test-Path -LiteralPath $homeDir -PathType Container)) {
        $homeFull = [IO.Path]::GetFullPath($homeDir)
        if ($homeFull.StartsWith($toolsFull, [StringComparison]::OrdinalIgnoreCase)) {
            $targets.Add($homeFull)
        }
    }
    if ($targets.Count -eq 0) {
        $site = Join-Path $Venv "Lib\site-packages"
        $pywin32 = Join-Path $site "pywin32_system32"
        $pythonwin = Join-Path $site "pythonwin"
        if (Test-Path -LiteralPath $pywin32 -PathType Container) {
            $targets.Add($pywin32)
        } elseif (Test-Path -LiteralPath $pythonwin -PathType Container) {
            $targets.Add($pythonwin)
        }
    }
    return @($targets.ToArray())
}

function Install-LocalVcRuntime {
    # Download Microsoft's vc_redist.x64.exe once, cache the extracted x64
    # runtime DLLs in .runtime\tools\vcredist\x64, and copy them into the
    # private Python/venv folders. No system-wide install, no admin rights.
    param(
        [string]$ToolsDir,
        [string]$Venv,
        [string]$Url = $script:VcRedistUrl,
        [string[]]$DllNames = $script:VcRuntimeDlls
    )
    $cache = Join-Path $ToolsDir "vcredist\x64"
    $missing = @($DllNames | Where-Object {
        -not (Test-Path -LiteralPath (Join-Path $cache $_) -PathType Leaf)
    })
    $downloaded = $false
    if ($missing.Count -gt 0) {
        Write-Step "Downloading Microsoft's VC++ 2015-2022 x64 runtime bundle (~25 MB, one time)..."
        $bundle = Join-Path $ToolsDir "downloads\vc_redist.x64.exe"
        [void](Save-Download -Url $Url -Destination $bundle)
        $downloaded = $true
        try {
            [void](Expand-VcRedistBundle -BundlePath $bundle -Destination $cache -DllNames $DllNames)
        } finally {
            Remove-Item -LiteralPath $bundle -Force -ErrorAction SilentlyContinue
        }
    }
    foreach ($name in $DllNames) {
        $source = Join-Path $cache $name
        if (-not (Test-MicrosoftSignedFile $source)) {
            throw "Cached $name is not validly signed by Microsoft."
        }
    }
    $targets = @(Get-LocalVcRuntimeTargets -ToolsDir $ToolsDir -Venv $Venv)
    if ($targets.Count -eq 0) {
        throw "Could not locate the private Python or venv DLL folder inside .runtime."
    }
    foreach ($target in $targets) {
        foreach ($name in $DllNames) {
            Copy-Item -LiteralPath (Join-Path $cache $name) `
                -Destination (Join-Path $target $name) -Force
        }
    }
    return [pscustomobject]@{
        Status     = "provisioned"
        Downloaded = $downloaded
        Cache      = $cache
        Targets    = $targets
        DllCount   = $DllNames.Count
    }
}

function Test-RuntimeDllError {
    param([string]$Text)
    if (-not $Text) { return $false }
    return [bool]($Text -match 'DLL load failed|specified module could not be found|WinError 126')
}

function Format-RuntimeErrorLines {
    # Keep both ends of a long Python traceback so the final ImportError line
    # (the one that names the missing module or DLL) is never cut off.
    param([string]$Text, [int]$MaxLines = 24)
    $lines = @()
    if ($Text) {
        $lines = @($Text -split "\r?\n" |
            ForEach-Object { $_.TrimEnd() } |
            Where-Object { $_ -ne "" })
    }
    if ($lines.Count -le $MaxLines) { return $lines }
    $head = [int][Math]::Floor($MaxLines / 3)
    $tail = $MaxLines - $head - 1
    return @($lines[0..($head - 1)] + @("...") + $lines[($lines.Count - $tail)..($lines.Count - 1)])
}

function Repair-LocalVcRuntime {
    # Called after a failed runtime import check. When the failure is a DLL load
    # error, provision the official Microsoft VC++ x64 runtime inside .runtime
    # and retry the import check. Runs at most once per launcher start.
    if ($script:VcRuntimeRepairAttempted) { return $false }
    if (-not (Test-RuntimeDllError $script:RuntimeImportError)) { return $false }
    $script:VcRuntimeRepairAttempted = $true
    Write-Warn "Missing Microsoft VC++ runtime DLLs detected; provisioning them inside .runtime (no system install, no admin)."
    try {
        $result = Install-LocalVcRuntime -ToolsDir $script:Tools -Venv $script:Venv -Url $script:VcRedistUrl
    } catch {
        Write-Warn "Could not provision the private VC++ runtime: $($_.Exception.Message)"
        return $false
    }
    if (Test-Runtime) {
        Write-Ok ("Private VC++ runtime ready ({0} DLLs cached in .runtime\tools\vcredist\x64 and copied into the isolated runtime)." -f $result.DllCount)
        return $true
    }
    Write-Warn "The private VC++ runtime was provisioned, but the import check still failed."
    return $false
}

# ------------------------------------------------------------------ venv setup
if ($Reinstall -and (Test-Path $script:Venv)) {
    Write-Step "Removing old runtime (requested -Reinstall)..."
    Remove-Item -Recurse -Force $script:Venv
}

function New-Runtime {
    Write-Step "Creating isolated Python runtime at .runtime\venv"
    if ($script:Uv) {
        # Prefer a uv-managed Python installed under .runtime\tools\python, so
        # the runtime does not depend on a machine-wide Python installation.
        # Fall back to a system Python when managed Python is unavailable.
        Invoke-External { & $script:Uv venv --python 3.12 --relocatable --managed-python $script:Venv }
        if ($script:LastExitCode -ne 0) {
            Invoke-External { & $script:Uv venv --python 3.12 --relocatable $script:Venv }
        }
        if ($script:LastExitCode -ne 0) {
            Invoke-External { & $script:Uv venv --python 3.12 $script:Venv }
        }
        if ($script:LastExitCode -ne 0) {
            Invoke-External { & $script:Uv venv $script:Venv }
        }
    } else {
        Invoke-External { & $script:Py -m venv $script:Venv }
    }
    if (-not (Test-Path $script:VenvPy)) {
        Fail "Could not create the virtual environment. Check the network connection."
    }
}

function Install-Packages {
    param([string[]]$Packages, [string]$Label, [switch]$Reinstall)
    Write-Step $Label
    if ($script:Uv) {
        $extra = @()
        if ($Reinstall) { $extra += "--reinstall" }
        Invoke-External { & $script:Uv pip install --python $script:VenvPy @extra @Packages }
    } else {
        $extra = @()
        if ($Reinstall) { $extra += @("--upgrade", "--force-reinstall") }
        Invoke-External { & $script:VenvPy -m pip install --disable-pip-version-check @extra @Packages }
    }
    if ($script:LastExitCode -ne 0) { throw "Install failed: $($Packages -join ' ')" }
}

function Test-Runtime {
    # Capture the real import error: "checked 4 packages" can be true while a
    # relocated venv, a blocked DLL or a missing VC++ runtime still breaks
    # imports. Suppressing stderr here made that failure undiagnosable.
    $stdout = [IO.Path]::GetTempFileName()
    $stderr = [IO.Path]::GetTempFileName()
    try {
        $process = Start-Process -FilePath $script:VenvPy `
            -ArgumentList @("-c", '"import mcp.server.fastmcp, pyautogui, PIL, pywinauto"') `
            -NoNewWindow -Wait -PassThru `
            -RedirectStandardOutput $stdout -RedirectStandardError $stderr
        $text = ""
        foreach ($file in @($stdout, $stderr)) {
            try {
                $text += (Get-Content -LiteralPath $file -Raw -ErrorAction SilentlyContinue)
            } catch { }
        }
        $script:RuntimeImportError = $text.Trim()
        return ($process.ExitCode -eq 0)
    } catch {
        $script:RuntimeImportError = $_.Exception.Message
        return $false
    } finally {
        Remove-Item -LiteralPath $stdout, $stderr -Force -ErrorAction SilentlyContinue
    }
}

function Show-RuntimeError {
    if (-not $script:RuntimeImportError) { return }
    Write-Host "  The import check reported:" -ForegroundColor DarkYellow
    foreach ($line in (Format-RuntimeErrorLines -Text $script:RuntimeImportError)) {
        Write-Host ("    " + $line) -ForegroundColor DarkGray
    }
    if (Test-RuntimeDllError $script:RuntimeImportError) {
        Write-Warn "A required Microsoft VC++ runtime DLL (MFC/CRT) could not be loaded, or Windows blocked a DLL."
        Write-Step "The launcher stores the official VC++ 2015-2022 x64 runtime DLLs inside .runtime (no system install, no admin)."
        Write-Step "If this persists, unblock the folder or install the VC++ redistributable manually and run Computer-Use.cmd again."
    }
}

$runtimePackages = @("mcp>=1.10,<2", "pyautogui", "pillow", "pywinauto")
$runtimeUsable = $false
if (Test-Path $script:VenvPy) {
    Invoke-External { & $script:VenvPy -c "import sys" 2>$null }
    $runtimeUsable = ($script:LastExitCode -eq 0)
}

if (-not $runtimeUsable) {
    if (Test-Path $script:Venv) {
        Write-Warn "The existing runtime does not run here (copied from another PC?). Rebuilding it."
        Remove-Item -Recurse -Force $script:Venv
    }
    New-Runtime
    Install-Packages -Packages $runtimePackages -Label "Installing MCP server dependencies..."
    if (-not (Test-Runtime)) {
        if (-not (Repair-LocalVcRuntime)) {
            Show-RuntimeError
            Fail "The isolated runtime cannot import mcp/pyautogui/Pillow/pywinauto."
        }
    }
} elseif (-not (Test-Runtime)) {
    if (-not (Repair-LocalVcRuntime)) {
        Write-Warn "Runtime is incomplete; repairing base dependencies."
        Show-RuntimeError
        Install-Packages -Packages $runtimePackages -Label "Force-reinstalling MCP server dependencies..." -Reinstall
        if (-not (Test-Runtime)) {
            if (-not (Repair-LocalVcRuntime)) {
                Write-Warn "The repair did not fix the imports; rebuilding the isolated runtime from scratch."
                Remove-Item -Recurse -Force $script:Venv
                New-Runtime
                Install-Packages -Packages $runtimePackages -Label "Installing MCP server dependencies into the fresh runtime..." -Reinstall
                if (-not (Test-Runtime)) {
                    if (-not (Repair-LocalVcRuntime)) {
                        Show-RuntimeError
                        Fail "The isolated runtime still cannot import mcp/pyautogui/Pillow/pywinauto after a clean rebuild."
                    }
                }
            }
        }
    }
}

# --------------------------------------------------------------- self test
if ($SelfTest) {
    Write-Host ""
    Write-Step "Running self-test (no OpenCode, no global changes)..."
    $env:COMPUTER_USE_SESSION_TOKEN = "selftest"
    Remove-Item Env:\COMPUTER_USE_READ_ONLY -ErrorAction SilentlyContinue
    Invoke-External { & $script:VenvPy (Join-Path $PSScriptRoot "selftest.py") }
    $selfExit = $script:LastExitCode
    Remove-Item Env:\COMPUTER_USE_SESSION_TOKEN -ErrorAction SilentlyContinue
    Write-Host ""
    Write-Host ("  Self-test exit code {0}. Nothing was left running." -f $selfExit) -ForegroundColor Cyan
    exit $selfExit
}

# Validate launcher scripts and the MCP server before opening a session. A
# failure with local edits present restores the latest working release and
# keeps the edited files in .runtime\backup\local-modifications\.
Resolve-LauncherStartupSources

# --------------------------------------------------------------- session token
$token = [Guid]::NewGuid().ToString("N")
$serverEnvironment = [ordered]@{
    COMPUTER_USE_SESSION_TOKEN = $token
    COMPUTER_USE_PARENT_PID    = "$PID"
}
if ($readOnlyMode) { $serverEnvironment["COMPUTER_USE_READ_ONLY"] = "1" }
$serverEntry = [ordered]@{
    type        = "local"
    command     = @($script:VenvPy, $script:ServerScript)
    cwd         = $script:Root
    environment = $serverEnvironment
    timeout     = [ordered]@{ startup = 120000; catalog = 60000 }
}

$runDirectory = $startDirectory
if (-not (Test-Path -LiteralPath $runDirectory -PathType Container)) {
    $runDirectory = $script:Root
}
if ($Directory) {
    if (-not (Test-Path -LiteralPath $Directory -PathType Container)) {
        Fail "Directory not found: $Directory"
    }
    $runDirectory = (Resolve-Path -LiteralPath $Directory).Path
}

# `pair` must be the first argument. Only checking the first token keeps a
# flag value (for example `--prompt pair`) from being treated as the subcommand.
$pairMode = ($OpenCodeArgs.Count -gt 0 -and $OpenCodeArgs[0] -ieq "pair")

# ------------------------------------------------------------------ pair mode
# `opencode pair` needs the shared background service and rejects --standalone.
# Attach the MCP server to that service at runtime, only for the launch folder.
if ($pairMode) {
    $pairHelp = $false
    foreach ($argument in $OpenCodeArgs) {
        if ($argument -in @("--help", "-h", "--version", "-v")) { $pairHelp = $true }
    }

    Write-Host ""
    Write-Step "Pair mode uses OpenCode's background service (not --standalone)."
    Write-Step "Computer use will be added for this folder only: $runDirectory"
    if ($readOnlyMode) {
        Write-Warn "Read-only mode: the paired session can inspect the desktop but cannot act."
    }

    $serviceWasRunning = $false
    $before = Invoke-OpenCodeCapture @("service", "status")
    if ($before.ExitCode -eq 0 -and $before.Output -match '^https?://') {
        $serviceWasRunning = $true
    }

    $pairExit = 1
    $runtimeAttached = $false
    $startedService = $false
    $serviceUrl = $null
    $mcpUri = $null
    $headers = $null

    # `opencode pair` starts or reuses the shared background service. If this
    # launcher was itself started from another Computer-Use window, its inline
    # config and token would be inherited by that service and register a second
    # `computer` server for every project. Pair mode manages the runtime entry
    # itself, so drop those launcher-only variables first.
    Remove-Item Env:\OPENCODE_CONFIG_CONTENT -ErrorAction SilentlyContinue
    Remove-Item Env:\COMPUTER_USE_SESSION_TOKEN -ErrorAction SilentlyContinue
    Remove-Item Env:\COMPUTER_USE_PARENT_PID -ErrorAction SilentlyContinue
    Remove-Item Env:\COMPUTER_USE_READ_ONLY -ErrorAction SilentlyContinue

    Push-Location $runDirectory
    try {
        Invoke-External { & $script:OpenCode @OpenCodeArgs }
        $pairExit = $script:LastExitCode

        if ($pairExit -ne 0) {
            Write-Warn "OpenCode pairing exited with code $pairExit."
        } elseif ($pairHelp) {
            # `pair --help` never starts the service or issues a code.
        } else {
            $status = Invoke-OpenCodeCapture @("service", "status")
            if ($status.ExitCode -ne 0 -or $status.Output -notmatch '^https?://') {
                Write-Warn "Pairing finished, but the background service was not found."
                $pairExit = 1
            } else {
                $serviceUrl = $status.Output.TrimEnd('/')
                $startedService = (-not $serviceWasRunning)

                $password = (Invoke-OpenCodeCapture @("service", "get", "password")).Output
                if (-not $password) {
                    Write-Warn "Could not read the background service password."
                    $pairExit = 1
                } else {
                    $basic = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes("opencode:$password"))
                    $headers = @{ Authorization = "Basic $basic" }
                    $query = "location%5Bdirectory%5D=" + [Uri]::EscapeDataString($runDirectory)
                    $mcpUri = "$serviceUrl/api/experimental/mcp/computer?$query"

                    # Do not hijack an existing `computer` server (for example a
                    # different Computer-Use window that is still attached).
                    $existing = $null
                    try {
                        $list = Invoke-ServiceHttp -Method "Get" -Uri "$serviceUrl/api/mcp?$query" -Headers $headers
                        $parsed = $list.Content | ConvertFrom-Json
                        $existing = @($parsed.data) | Where-Object { $_.name -eq "computer" } | Select-Object -First 1
                    } catch {
                        Write-Step "Could not inspect existing MCP servers: $($_.Exception.Message)"
                    }

                    if ($existing) {
                        Write-Warn "A 'computer' MCP server is already registered for this folder (status: $($existing.status.status))."
                        Write-Step "Close the other Computer-Use window, or run 'opencode service restart' to clear a stale entry."
                        $pairExit = 1
                    } else {
                        $payload = [ordered]@{
                            config = [ordered]@{
                                type        = "local"
                                command     = @($script:VenvPy, $script:ServerScript)
                                cwd         = $script:Root
                                environment = $serverEnvironment
                                timeout     = [ordered]@{ startup = 120000; catalog = 60000 }
                            }
                        } | ConvertTo-Json -Depth 20 -Compress

                        for ($attempt = 1; $attempt -le 8; $attempt++) {
                            try {
                                $response = Invoke-ServiceHttp -Method "Put" -Uri $mcpUri -Headers $headers -Body $payload
                                if ($response.StatusCode -eq 204 -or $response.StatusCode -eq 200) {
                                    $runtimeAttached = $true
                                    break
                                }
                            } catch {
                                if ($attempt -eq 8) {
                                    Write-Warn "Could not attach computer use: $($_.Exception.Message)"
                                } else {
                                    Start-Sleep -Milliseconds 500
                                }
                            }
                        }

                        if (-not $runtimeAttached) {
                            $pairExit = 1
                        } else {
                            # Give the local MCP server time to finish starting so
                            # the first tool call from the paired app does not race it.
                            $ready = $false
                            for ($attempt = 0; $attempt -lt 40; $attempt++) {
                                try {
                                    $current = Invoke-ServiceHttp -Method "Get" -Uri "$serviceUrl/api/mcp?$query" -Headers $headers
                                    $parsed = $current.Content | ConvertFrom-Json
                                    $entry = @($parsed.data) | Where-Object { $_.name -eq "computer" } | Select-Object -First 1
                                    if ($entry -and $entry.status.status -eq "connected") {
                                        $ready = $true
                                        break
                                    }
                                    if ($entry -and $entry.status.status -eq "failed") { break }
                                } catch { }
                                Start-Sleep -Milliseconds 500
                            }

                            Write-Host ""
                            if ($ready) {
                                Write-Ok "Computer use is attached to the background service."
                            } else {
                                Write-Warn "Computer use was added but has not reported 'connected' yet."
                                Write-Step "The paired session can retry once the MCP server finishes starting."
                            }
                            if ($readOnlyMode) {
                                Write-Step "MCP server policy: read-only (inspection tools only)."
                            }
                            Write-Step "Background service: $serviceUrl"
                            Write-Step "In the paired app, open this folder as the project: $runDirectory"
                            Write-Step "The pairing links above are one-time and expire after five minutes."
                            Write-Step "Keep this window open while the paired app is in use."

                            $holdSeconds = 0
                            [void][int]::TryParse($env:COMPUTER_USE_PAIR_HOLD_SECONDS, [ref]$holdSeconds)
                            if ($holdSeconds -gt 0) {
                                Write-Step "Auto-detaching after $holdSeconds seconds (COMPUTER_USE_PAIR_HOLD_SECONDS)."
                                Start-Sleep -Seconds $holdSeconds
                            } elseif ([Console]::IsInputRedirected) {
                                Write-Step "Input is not interactive: keep this process running; press Ctrl+C to detach."
                                while ($true) { Start-Sleep -Seconds 60 }
                            } else {
                                Write-Step "Press Enter here to detach and clean up."
                                [void][Console]::ReadLine()
                            }
                        }
                    }
                }
            }
        }
    } finally {
        Pop-Location

        if ($runtimeAttached -and $mcpUri -and $headers) {
            $removed = $false
            for ($attempt = 1; $attempt -le 5; $attempt++) {
                try {
                    $null = Invoke-ServiceHttp -Method "Delete" -Uri $mcpUri -Headers $headers
                    $removed = $true
                    break
                } catch {
                    Start-Sleep -Milliseconds 400
                }
            }
            if ($removed) {
                Write-Step "Removed the runtime computer-use server from the background service."
            } else {
                Write-Warn "Could not remove the runtime computer-use server; it is inert once this window closes."
            }
        }

        if ($startedService) {
            $after = Invoke-OpenCodeCapture @("service", "status")
            if ($after.ExitCode -eq 0 -and $after.Output -match '^https?://') {
                $null = Invoke-OpenCodeCapture @("service", "stop")
                Write-Step "Stopped the background service this launcher started."
            }
        }

        Write-Host ""
        if ($pairExit -eq 0) {
            Write-Host "  Pairing detached. The computer-use tools are no longer attached." -ForegroundColor Cyan
        } else {
            Write-Host "  Pairing ended with code $pairExit. Nothing was left attached." -ForegroundColor Yellow
        }
    }

    exit $pairExit
}

# ------------------------------------------------------------ normal launch
# Merge over any inline config the user already had; nothing is written to disk.
# The instructions file is loaded into every session launched here, so the model
# knows when native GUI tools are the right route and when direct tools are better.
if (-not (Test-Path -LiteralPath $script:InstructionsPath)) {
    Write-Warn "Agent guide missing: $script:InstructionsPath"
}
$configJson = $null
if ($env:OPENCODE_CONFIG_CONTENT) {
    try {
        $base = $env:OPENCODE_CONFIG_CONTENT | ConvertFrom-Json
        if (-not $base.mcp) {
            $base | Add-Member -NotePropertyName mcp -NotePropertyValue ([pscustomobject]@{}) -Force
        }
        if (-not $base.mcp.servers) {
            $base.mcp | Add-Member -NotePropertyName servers -NotePropertyValue ([pscustomobject]@{}) -Force
        }
        $base.mcp.servers | Add-Member -NotePropertyName computer -NotePropertyValue ([pscustomobject]$serverEntry) -Force
        $instructions = @()
        if ($base.instructions) { $instructions = @($base.instructions) }
        if ($instructions -notcontains $script:InstructionsPath) {
            $instructions += $script:InstructionsPath
        }
        $base | Add-Member -NotePropertyName instructions -NotePropertyValue $instructions -Force
        $configJson = $base | ConvertTo-Json -Depth 20 -Compress
    } catch {
        Write-Warn "Could not merge OPENCODE_CONFIG_CONTENT; replacing it for this session."
    }
}
if (-not $configJson) {
    $configJson = [ordered]@{
        '$schema'     = "https://opencode.ai/config.json"
        mcp           = [ordered]@{ servers = [ordered]@{ computer = $serverEntry } }
        instructions  = @($script:InstructionsPath)
    } | ConvertTo-Json -Depth 20 -Compress
}

$env:COMPUTER_USE_SESSION_TOKEN = $token
$env:OPENCODE_CONFIG_CONTENT = $configJson

if ($PrintConfig) {
    $safeConfig = $configJson -replace [regex]::Escape($token), "<session-token>"
    Write-Output $safeConfig
    exit 0
}

# ------------------------------------------------------------------- launching
if ($readOnlyMode) {
    Write-Ok "Native computer use attached for this session in READ-ONLY mode."
    Write-Step "Inspection only: explore/snapshot/tree/screenshots/reads/waits; actions are blocked."
} else {
    Write-Ok "Native computer use attached for this session (UI Automation + screen/mouse/keyboard)."
}
Write-Step "Agent guide: choose the best route; native GUI tools for visible GUI work."
Write-Step "Session token: $($token.Substring(0, 8))... (dies with this process)"
Write-Step "Working folder: $runDirectory"
Write-Step "No global config was modified. Ctrl+C / exit OpenCode to detach."

Show-ComputerUseWarning

$arguments = @("--standalone")
if ($Directory) { $arguments += $Directory }
if ($OpenCodeArgs) { $arguments += $OpenCodeArgs }

$exitCode = 1
Push-Location $runDirectory
try {
    Invoke-External { & $script:OpenCode @arguments }
    $exitCode = $script:LastExitCode
} finally {
    Pop-Location
    Remove-Item Env:\COMPUTER_USE_SESSION_TOKEN -ErrorAction SilentlyContinue
    if ($env:OPENCODE_CONFIG_CONTENT -eq $configJson) {
        Remove-Item Env:\OPENCODE_CONFIG_CONTENT -ErrorAction SilentlyContinue
    }
    Write-Host ""
    Write-Host "  Computer use detached. OpenCode exited with code $exitCode." -ForegroundColor Cyan
}
exit $exitCode
