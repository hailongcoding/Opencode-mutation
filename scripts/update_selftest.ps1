# Regression test for the launcher's auto-update logic.
# Creates a throwaway bare origin + clone, extracts Update-LauncherRepo from
# Start-ComputerUse.ps1, and proves:
#   * a clean checkout strictly behind origin is fast-forwarded
#   * .runtime user data survives the update
#   * the update opens the log pane and streams the git fetch/pull output
#   * an up-to-date checkout reports "current"
#   * a dirty checkout is never overwritten
#   * a diverged checkout (local commits) is never merged or reset
#   * a ZIP-style folder without .git is skipped and left alone
#   * -NoUpdate skips the check and reports "skipped"
#   * the startup countdown accepts any key and skips redirected input
#   * the agent guide chooses the best route, explores, and covers COM trade-offs
$ErrorActionPreference = "Stop"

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
$warningAst = $ast.Find({
    param($node)
    $node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and
        $node.Name -eq "Show-ComputerUseWarning"
}, $true)
if (-not $warningAst) {
    throw "Show-ComputerUseWarning not found in $launcher"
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
