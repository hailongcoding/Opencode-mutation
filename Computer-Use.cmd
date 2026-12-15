@echo off
rem ---------------------------------------------------------------------------
rem  Launch OpenCode with the computer-use ability for THIS session only.
rem  Nothing is installed or enabled globally; everything lives in .runtime\.
rem
rem  Do not cd to this file's folder: the launcher uses the caller's current
rem  directory as the default project folder. Internal paths are absolute.
rem ---------------------------------------------------------------------------
setlocal

set "CU_LAUNCHER=%~dp0scripts\Start-ComputerUse.ps1"
set "CU_LIB=%~dp0scripts\update_lib.ps1"
set "CU_RECOVER=%~dp0scripts\Recover-Launcher.ps1"

rem Local edits to the launcher or update library can break PowerShell parsing
rem before the launcher can warn or repair anything. Check syntax first; if it
rem fails, restore the latest working release and keep the edited files in
rem .runtime\backup\local-modifications\.
powershell -NoProfile -ExecutionPolicy Bypass -Command "$files = @($env:CU_LAUNCHER, $env:CU_LIB); foreach ($f in $files) { $tokens = $null; $errors = $null; if (-not (Test-Path -LiteralPath $f -PathType Leaf)) { Write-Host ('[computer-use] Missing launcher script: ' + $f) -ForegroundColor Yellow; exit 89 }; [void][System.Management.Automation.Language.Parser]::ParseFile($f, [ref]$tokens, [ref]$errors); if ($errors -and $errors.Count -gt 0) { Write-Host ('[computer-use] Local modification broke ' + (Split-Path -Leaf $f) + ': ' + $errors[0].Message) -ForegroundColor Yellow; exit 89 } }"
if errorlevel 89 goto recover_launcher
goto launch_launcher

:recover_launcher
echo   Attempting to restore the latest working release...
powershell -NoProfile -ExecutionPolicy Bypass -File "%CU_RECOVER%"
if errorlevel 2 goto recover_skipped
if errorlevel 1 goto recover_failed
goto launch_launcher

:recover_skipped
echo   No local modifications were found; launching to show the local error.
goto launch_launcher

:recover_failed
echo   Recovery failed; launching to show the local error.
goto launch_launcher

:launch_launcher
set "CU_RETRIED="
:run_launcher
powershell -NoProfile -ExecutionPolicy Bypass -File "%CU_LAUNCHER%" %*
set "RC=%ERRORLEVEL%"

rem Exit code 90 means the launcher hit a terminating startup error, recovered
rem the latest working release, and asks to be started once more.
if not "%RC%"=="90" goto launch_done
if defined CU_RETRIED goto launch_done
set "CU_RETRIED=1"
echo.
echo   Retrying the launcher with the restored files...
goto run_launcher

:launch_done
if not "%RC%"=="0" (
    echo.
    echo Launcher exited with code %RC%.
    rem Pause only in an interactive console; scripted runs must not hang.
    powershell -NoProfile -Command "if (-not [Console]::IsInputRedirected -and [Environment]::UserInteractive) { Write-Host 'Press Enter to close...'; [void][Console]::ReadLine() }"
)
exit /b %RC%
