#!/usr/bin/env python3
"""Start OpenCode with a computer-use (screen/mouse/keyboard) ability attached
to this one session only - Linux launcher.

Self-contained Python 3.9+ (standard library only). Mirrors the Windows
Start-ComputerUse.ps1 launcher:

  1. Prefers OpenCode from vendor/, then the user's saved OpenCode choice
     (selected on first run, or updated explicitly with --opencode-version),
     then downloads the recommended pinned binary once, and finally falls
     back to PATH if downloading is unavailable. A saved choice is kept across
     launcher updates; when the launcher recommends a different version later,
     the user is asked once whether to switch.
  2. Finds uv the same way and uses it to build .runtime/venv with private
     MCP dependencies (mcp, Pillow, python-xlib, mss). Nothing is installed
     system-wide; everything lives inside this folder's .runtime directory.
  3. Starts the local computer-use MCP server as a child of OpenCode and
     injects it through OPENCODE_CONFIG_CONTENT for this process only, along
     with scripts/computer-use.instructions.md.

Auto-update: a git checkout is fast-forwarded only when clean and strictly
behind origin/main. A release folder updates from the latest GitHub release,
replacing untouched files, keeping locally edited files and writing upstream
copies with a .new suffix. .runtime, vendor and user files are never touched.

Local source modifications are reported on every launch. If startup fails
while local edits are present, the latest working release is restored and the
edited files are copied to .runtime/backup/local-modifications/<timestamp>/.

  --read-only       inspection tools only; every input/window/launch is blocked
  --no-update       skip the startup update check
  --reinstall       delete and rebuild .runtime/venv
  --selftest        check the runtime and MCP tools without launching OpenCode
  --prepare-vendor  copy OpenCode and uv into vendor/
  --print-config    print the session-only OpenCode config JSON and exit
  --status          print version, local modifications and latest release
  --opencode-version VERSION
                    install and remember a specific OpenCode version
  --directory PATH  OpenCode project folder (also --directory=PATH)

Immediately before OpenCode starts the launcher prints a warning banner and
counts down four seconds; any key starts immediately. Redirected input skips
the countdown so scripted launches never block.
"""

from __future__ import annotations

import base64
import json
import os
import platform
import re
import select
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import update_lib_linux as ul  # noqa: E402

ROOT = HERE.parent
RUNTIME = ROOT / ".runtime"
TOOLS = RUNTIME / "tools"
VENV = RUNTIME / "venv"
VENV_PY = VENV / "bin" / "python"
SERVER_SCRIPT = HERE / "computer_use_mcp_linux.py"
INSTRUCTIONS_PATH = HERE / "computer-use.instructions.md"
RECOVER_SCRIPT = HERE / "launcher_recover_linux.py"
UPDATE_LIB = HERE / "update_lib_linux.py"
LAUNCHER_SCRIPT = HERE / "launcher_linux.py"
SELFTEST_SCRIPT = HERE / "selftest_linux.py"
LOG_DIR = RUNTIME / "logs"
MANIFEST_PATH = ROOT / "manifest.json"
UPDATE_DIR = RUNTIME / "update"
BASELINE_PATH = UPDATE_DIR / "installed.json"
STATE_PATH = UPDATE_DIR / "state.json"
BACKUP_ROOT = RUNTIME / "backup"
REPO_SLUG = "hailongcoding/Opencode-mutation"

# Pinned toolchain. There is intentionally no update command; change these
# only when you are prepared to re-test the whole stack.
OPENCODE_VERSION = "2.5.1"
OPENCODE_RECOMMENDED_NOTE = (
    "tested with Computer Use and shows free-tier limit reset times"
)
# Curated versions tested with this launcher. Keep in sync with
# OpenCodeKnownGood in Start-ComputerUse.ps1. Entering another version is
# still allowed, but it is marked as untested.
OPENCODE_KNOWN_GOOD = (
    ("2.5.1", "recommended; tested with 46 MCP tools; shows free-tier reset times"),
    ("2.3.2", "previous tested pin; 46 MCP tools"),
)
OPENCODE_CHOICE_FILE = "opencode-choice.json"
UV_VERSION = "0.11.28"
RUNTIME_PACKAGES = ["mcp>=1.10,<2", "pillow", "python-xlib", "mss", "jeepney>=0.8"]
RUNTIME_IMPORT_CHECK = "import mcp.server.fastmcp, PIL, Xlib, jeepney"

# ------------------------------------------------------------------ console

_COLORS = {
    "cyan": "\033[36m",
    "darkcyan": "\033[36m",
    "darkgray": "\033[90m",
    "gray": "\033[37m",
    "green": "\033[32m",
    "yellow": "\033[33m",
    "red": "\033[31m",
}
_USE_COLOR = bool(getattr(sys.stdout, "isatty", lambda: False)()) and not os.environ.get("NO_COLOR")


def _write(text: str = "", color: str | None = None) -> None:
    if color and _USE_COLOR and color in _COLORS:
        sys.stdout.write(f"{_COLORS[color]}{text}\033[0m\n")
    else:
        sys.stdout.write(text + "\n")
    sys.stdout.flush()


def write_step(message: str) -> None:
    _write(f"  {message}", "darkgray")


def write_ok(message: str) -> None:
    _write(f"  [ok] {message}", "green")


def write_warn(message: str) -> None:
    _write(f"  [!!] {message}", "yellow")


def fail(message: str) -> None:
    _write(f"\n[computer-use] {message}", "red")
    raise SystemExit(1)


def write_panel_line(text: str | None, color: str = "gray") -> None:
    width = 66
    if text is None:
        text = ""
    text = str(text).replace("\t", "    ")
    if text == "":
        _write(f"  | {'':<{width}} |", color)
        return
    while len(text) > width:
        _write(f"  | {text[:width]:<{width}} |", color)
        text = text[width:]
    _write(f"  | {text:<{width}} |", color)


def show_update_panel(title: str = "LAUNCHER UPDATE LOG") -> None:
    _write("")
    _write("  +" + ("-" * 68) + "+", "darkcyan")
    write_panel_line(title, "cyan")
    _write("  +" + ("-" * 68) + "+", "darkcyan")


def write_update_log(line: str) -> None:
    color = "darkgray" if str(line).startswith(">") else "gray"
    write_panel_line(line, color)


def close_update_panel(message: str, color: str = "green") -> None:
    _write("  +" + ("-" * 68) + "+", "darkcyan")
    write_panel_line(message, color)
    _write("  +" + ("-" * 68) + "+", "darkcyan")
    _write("")


def clear_launcher_screen() -> None:
    if not getattr(sys.stdout, "isatty", lambda: False)():
        return
    try:
        _write("\033[2J\033[H", None)
    except Exception:
        pass


# --------------------------------------------------------- version and header


def launcher_version(root: Path = ROOT, baseline: Path = BASELINE_PATH,
                     manifest: Path = MANIFEST_PATH) -> str:
    """Installed version. A release folder trusts its baseline (or shipped
    manifest); a git checkout uses VERSION."""
    version = ""
    is_git = (root / ".git").exists()
    manifests = [baseline, manifest]
    if not is_git:
        for path in manifests:
            data = ul.read_manifest(str(path))
            if data and data.get("version"):
                version = data["version"]
                break
    if not version:
        version_file = root / "VERSION"
        if version_file.is_file():
            try:
                version = version_file.read_text(encoding="utf-8").strip()
            except OSError:
                version = ""
    if not version:
        for path in manifests:
            data = ul.read_manifest(str(path))
            if data and data.get("version"):
                version = data["version"]
                break
    return ul.format_version(version)


def launcher_channel(root: Path = ROOT) -> str:
    return "git checkout" if (root / ".git").exists() else "release"


def show_launcher_header() -> None:
    _write("")
    _write("  OpenCode + computer use (this session only)", "cyan")
    _write("  ------------------------------------------", "darkcyan")
    version = launcher_version()
    channel = launcher_channel()
    if version:
        _write(f"  Launcher: v{version} ({channel})", "darkcyan")
    else:
        _write(f"  Launcher: version unknown ({channel})", "darkcyan")


def _input_interactive() -> bool:
    try:
        return sys.stdin.isatty() and sys.stdout.isatty()
    except Exception:
        return False


def show_computer_use_warning(run_directory: str, read_only_mode: bool, seconds: int = 4) -> None:
    rule = "  " + ("-" * 68)
    _write("")
    _write(rule, "yellow")
    if read_only_mode:
        _write("   COMPUTER USE ATTACHED - READ-ONLY", "yellow")
        _write("   This session can inspect your screen, but it cannot click,", "yellow")
        _write("   type, press keys, move/close windows, or launch programs.", "yellow")
    else:
        _write("   COMPUTER USE ATTACHED - FULL DESKTOP CONTROL", "red")
        _write("   This session can see your screen, move the mouse, type, press", "red")
        _write("   keys, and open, move or close windows and programs.", "red")
    _write(rule, "yellow")
    write_step(f"Project folder: {run_directory}")
    write_step("Pause automation: Ctrl+Alt+F12    Audit log: .runtime/logs/actions.log")
    write_step("Close OpenCode (or press Ctrl+C) to detach. Nothing stays enabled.")
    _write("")

    if not _input_interactive():
        write_step("Non-interactive launch: skipping the warning countdown.")
        _write("  Starting OpenCode now.", "cyan")
        return

    remaining = max(1, int(seconds))
    try:
        import termios
        import tty

        fd = sys.stdin.fileno()
        old_attrs = termios.tcgetattr(fd)
        tty.setcbreak(fd)
    except Exception:
        write_step("Non-interactive launch: skipping the warning countdown.")
        _write("  Starting OpenCode now.", "cyan")
        return
    try:
        while remaining > 0:
            sys.stdout.write(f"\r  Starting OpenCode in {remaining}... (press any key to start now)")
            sys.stdout.flush()
            deadline = time.monotonic() + 1.0
            while time.monotonic() < deadline:
                ready, _, _ = select.select([sys.stdin], [], [], 0.1)
                if ready:
                    try:
                        sys.stdin.read(1)
                    except Exception:
                        pass
                    sys.stdout.write("\r" + (" " * 72) + "\r")
                    sys.stdout.flush()
                    _write("  Key pressed - starting OpenCode now.", "cyan")
                    return
            remaining -= 1
        sys.stdout.write("\r" + (" " * 72) + "\r")
        sys.stdout.flush()
        _write("  Starting OpenCode now.", "cyan")
    finally:
        try:
            termios.tcsetattr(fd, termios.TCSADRAIN, old_attrs)
        except Exception:
            pass

# --------------------------------------------------------------- update helpers


def _git_executable(root: Path = ROOT) -> str | None:
    found = shutil.which("git")
    if found:
        return found
    candidates = [
        root / ".runtime" / "tools" / "git" / "cmd" / "git.exe",
        root / ".runtime" / "tools" / "git" / "bin" / "git",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    return None


def _git_output(git: str, root: Path, args: list[str]) -> tuple[int, str]:
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    try:
        done = subprocess.run(
            [git, "-C", str(root), *args],
            capture_output=True, text=True, timeout=60, env=env,
        )
        text = "\n".join(
            part.rstrip()
            for line in (done.stdout or "").splitlines()
            for part in line.split("\r")
            if part.rstrip()
        )
        return done.returncode, text
    except Exception as exc:  # noqa: BLE001
        return 1, str(exc)


def _stream_command(cmd: list[str], cwd: Path | None, on_line, env: dict | None = None) -> tuple[int, list[str]]:
    lines: list[str] = []
    run_env = dict(os.environ if env is None else env)
    run_env["GIT_TERMINAL_PROMPT"] = "0"
    try:
        process = subprocess.Popen(
            cmd, cwd=str(cwd) if cwd else None, env=run_env,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, errors="replace", bufsize=1,
        )
    except OSError as exc:
        line = str(exc)
        lines.append(line)
        if on_line:
            on_line(line)
        return 1, lines
    assert process.stdout is not None
    try:
        for raw in process.stdout:
            for part in raw.split("\r"):
                trimmed = part.rstrip()
                if trimmed:
                    lines.append(trimmed)
                    if on_line:
                        on_line(trimmed)
        code = process.wait()
    except Exception:
        try:
            process.kill()
        except Exception:
            pass
        code = 1
    return code, lines


def _new_update_result() -> dict:
    return {"status": "skipped", "message": "", "warning": False,
            "before": "", "after": "", "lines": []}


def update_launcher_repo(root: Path | None = None, no_update: bool = False,
                         version_fn=launcher_version, on_start=None, on_line=None) -> dict:
    """Fast-forward a clean checkout that is strictly behind origin/main."""
    root = Path(root or ROOT)
    result = _new_update_result()
    if no_update:
        return result
    if not (root / ".git").exists():
        result["message"] = "Update check skipped: this folder is not a git checkout (ZIP download?)."
        return result
    git = _git_executable(root)
    if not git:
        result["message"] = "Update check skipped: git is not installed."
        return result

    code, before_text = _git_output(git, root, ["rev-parse", "HEAD"])
    before = before_text.splitlines()[0].strip() if before_text else ""
    if code != 0 or not before:
        result["message"] = "Update check skipped: this folder is not a git checkout."
        return result
    result["before"] = before

    fetch_code, fetch_lines = _stream_command(
        [git, "-C", str(root), "fetch", "--progress", "origin", "main"], root, None
    )
    if fetch_code != 0:
        result["message"] = "Update check skipped: git fetch failed (offline or no access)."
        result["warning"] = True
        return result
    code, remote_text = _git_output(git, root, ["rev-parse", "origin/main"])
    remote = remote_text.splitlines()[0].strip() if remote_text else ""
    if code != 0 or not remote:
        result["message"] = "Update check skipped: origin/main was not found."
        result["warning"] = True
        return result
    if remote == before:
        result["status"] = "current"
        current_version = version_fn(root) if version_fn is not launcher_version else version_fn()
        result["message"] = (
            f"Launcher is up to date (v{current_version})." if current_version
            else "Launcher is up to date."
        )
        return result
    code, _ = _git_output(git, root, ["merge-base", "--is-ancestor", before, remote])
    if code != 0:
        result["message"] = "Local commits differ from GitHub; auto-update skipped."
        result["warning"] = True
        return result
    code, dirty = _git_output(git, root, ["status", "--porcelain"])
    if code == 0 and dirty.strip():
        result["message"] = "Uncommitted local changes present; auto-update skipped."
        result["warning"] = True
        return result

    if on_start:
        on_start()
    all_lines: list[str] = []
    all_lines.append("> git fetch --progress origin main")
    for line in fetch_lines:
        all_lines.append(line)
    if on_line:
        on_line("> git fetch --progress origin main")
        for line in fetch_lines:
            on_line(line)
        on_line("> git pull --ff-only --progress origin main")
    all_lines.append("> git pull --ff-only --progress origin main")
    pull_code, pull_lines = _stream_command(
        [git, "-C", str(root), "pull", "--ff-only", "--progress", "origin", "main"],
        root, on_line,
    )
    all_lines.extend(pull_lines)
    _, after_text = _git_output(git, root, ["rev-parse", "--short", "HEAD"])
    after = after_text.splitlines()[0].strip() if after_text else ""
    result["after"] = after
    result["lines"] = all_lines
    if pull_code == 0:
        result["status"] = "updated"
        current_version = version_fn(root) if version_fn is not launcher_version else version_fn()
        version_note = f" (v{current_version})" if current_version else ""
        result["message"] = (
            f"Updated launcher to {after}{version_note} (server changes apply now; "
            "launcher changes next run)."
        )
    else:
        result["status"] = "failed"
        result["message"] = "Auto-update failed; continuing with the local version."
        result["warning"] = True
    return result


def _release_failure_message(release: dict, repo: str) -> str:
    status = (release or {}).get("status")
    if status == "none":
        return "No published release found; run scripts/New-Release.ps1 to publish one."
    if status != "ok":
        return "Update check skipped: GitHub releases are unreachable."
    return f"Update check skipped: release v{release.get('version')} has no asset."


def _sha256_of(path: str) -> str:
    digest = __import__("hashlib").sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _write_utf8(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = Path(str(path) + ".tmp")
    temporary.write_text(text, encoding="utf-8", newline="\n")
    os.replace(temporary, path)


def update_release_folder(
    root: Path | None = None,
    baseline_path: Path | None = None,
    manifest_path: Path | None = None,
    update_dir: Path | None = None,
    backup_root: Path | None = None,
    repo_slug: str = REPO_SLUG,
    no_update: bool = False,
    on_start=None,
    on_line=None,
) -> dict:
    root = Path(root or ROOT)
    baseline_path = Path(baseline_path or BASELINE_PATH)
    manifest_path = Path(manifest_path or MANIFEST_PATH)
    update_dir = Path(update_dir or UPDATE_DIR)
    backup_root = Path(backup_root or BACKUP_ROOT)
    result = _new_update_result()
    if no_update:
        return result

    baseline = ul.read_manifest(str(baseline_path))
    if not baseline:
        baseline = ul.read_manifest(str(manifest_path))
        if baseline:
            try:
                update_dir.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(manifest_path, baseline_path)
            except OSError:
                result["message"] = "Update check skipped: could not create the local baseline."
                result["warning"] = True
                return result
    if not baseline:
        result["message"] = "Update check skipped: no manifest baseline (download a release once)."
        return result
    result["before"] = baseline["version"]

    repo = baseline.get("repo") or repo_slug
    release = ul.get_latest_release(repo)
    if release.get("status") == "none":
        result["message"] = "No published release found; run scripts/New-Release.ps1 to publish one."
        return result
    if release.get("status") != "ok":
        result["message"] = "Update check skipped: GitHub releases are unreachable."
        result["warning"] = True
        return result
    if not ul.is_newer(release.get("version", ""), baseline["version"]):
        result["status"] = "current"
        result["message"] = f"Launcher is up to date (v{baseline['version']})."
        return result

    zip_name = f"computer-use-{release['version']}.zip"
    assets = release.get("assets") or {}
    if zip_name not in assets:
        result["message"] = (
            f"Update check skipped: release v{release['version']} has no {zip_name} asset."
        )
        result["warning"] = True
        return result

    lines: list[str] = []

    def add_line(line: str) -> None:
        lines.append(line)
        if on_line:
            on_line(line)

    staging = update_dir / "staging"
    zip_path = update_dir / zip_name
    try:
        update_dir.mkdir(parents=True, exist_ok=True)
        add_line(f"> update v{baseline['version']} -> v{release['version']}")
        add_line(f"> download {zip_name}")
        ul.download_file(assets[zip_name], str(zip_path))

        sums_url = assets.get("SHA256SUMS", "")
        if sums_url:
            sums_path = update_dir / "SHA256SUMS"
            ul.download_file(sums_url, str(sums_path))
            expected = ""
            for line in sums_path.read_text(encoding="utf-8", errors="replace").splitlines():
                if zip_name in line:
                    parts = line.strip().split()
                    if parts:
                        expected = parts[0].lower()
                    break
            if expected:
                actual = _sha256_of(str(zip_path))
                if actual != expected:
                    raise RuntimeError(
                        f"Release v{release['version']} checksum mismatch. "
                        f"expected={expected} actual={actual}"
                    )
                add_line("  checksum ok")
            else:
                add_line("  no checksum entry; verifying the manifest instead")
        else:
            add_line("  no SHA256SUMS asset; verifying the manifest instead")

        ul.extract_zip(str(zip_path), str(staging))
        new_manifest = ul.read_manifest(str(staging / "manifest.json"))
        if not new_manifest:
            raise RuntimeError("The release has no readable manifest.json.")
        if ul.format_version(new_manifest["version"]) != release["version"]:
            raise RuntimeError(
                f"The release manifest says v{new_manifest['version']}, "
                f"not v{release['version']}."
            )
        for key in new_manifest["files"]:
            staged = staging.joinpath(*key.split("/"))
            fp = ul.fingerprint(str(staged), key)
            if not ul.fingerprints_equal(fp, new_manifest["files"][key]):
                raise RuntimeError(f"The release file {key} does not match its manifest.")

        plan = ul.update_plan(str(root), baseline["files"], new_manifest["files"])
        add_line(f"  replace: {len(plan['replace'])}")
        add_line(f"  add: {len(plan['add'])}")
        add_line(f"  keep (locally modified): {len(plan['keep']) + len(plan['conflict'])}")
        add_line(f"  remove: {len(plan['delete'])}")
        for entry in plan["conflict"]:
            add_line(
                f"  conflict: {entry['path']} (kept local; upstream copy is {entry['path']}.new)"
            )

        if on_start:
            on_start()
        backup_for_version = str(backup_root / release["version"])
        apply = ul.apply_update_plan(plan, str(root), str(staging), backup_for_version,
                                     release["version"])
        if apply["errors"]:
            for error_line in apply["errors"]:
                add_line(f"  error: {error_line}")
            result["status"] = "failed"
            result["warning"] = True
            result["message"] = (
                f"Update incomplete: {len(apply['errors'])} file(s) could not be applied. "
                "The next launch will retry."
            )
            result["lines"] = lines
            return result

        new_manifest_json = (staging / "manifest.json").read_text(encoding="utf-8")
        _write_utf8(baseline_path, new_manifest_json)
        _write_utf8(manifest_path, new_manifest_json)
        state = {
            "version": release["version"],
            "installedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "source": "release",
            "replaced": apply["replaced"],
            "added": apply["added"],
            "kept": apply["kept"],
            "conflicts": apply["conflicts"],
            "removed": apply["deleted"],
        }
        _write_utf8(update_dir / "state.json", json.dumps(state, indent=2) + "\n")

        zip_keep = update_dir / "last.zip"
        try:
            os.replace(zip_path, zip_keep)
        except OSError:
            shutil.move(str(zip_path), str(zip_keep))
        shutil.rmtree(staging, ignore_errors=True)

        parts: list[str] = []
        if apply["replaced"]:
            parts.append(f"{apply['replaced']} replaced")
        if apply["added"]:
            parts.append(f"{apply['added']} added")
        if apply["restored"]:
            parts.append(f"{apply['restored']} restored")
        if apply["kept"]:
            parts.append(f"{apply['kept']} kept")
        if apply["conflicts"]:
            parts.append(f"{apply['conflicts']} conflict")
        if apply["deleted"]:
            parts.append(f"{apply['deleted']} removed")
        if not parts:
            parts.append("no file changes")
        result["status"] = "updated"
        result["after"] = release["version"]
        result["message"] = (
            f"Updated to v{release['version']} ({', '.join(parts)}). "
            "Server changes apply now; launcher changes next run."
        )
        result["lines"] = lines
        return result
    except Exception as exc:  # noqa: BLE001
        result["status"] = "failed"
        result["warning"] = True
        result["message"] = f"Update failed: {exc}. Continuing with the local version."
        result["lines"] = lines
        return result


def show_opencode_status() -> None:
    _write(
        f"  OpenCode recommended: v{OPENCODE_VERSION} - {OPENCODE_RECOMMENDED_NOTE}",
        "darkgray",
    )
    tested = "; ".join(f"v{version} ({note})" for version, note in OPENCODE_KNOWN_GOOD)
    write_step(f"OpenCode tested: {tested}")
    vendor = ROOT / "vendor" / "opencode" / "opencode"
    if vendor.is_file():
        vendor_version = _opencode_version(vendor) or "unknown"
        write_step(
            f"OpenCode source: vendor/ copy v{vendor_version} "
            "(user-managed; never updated automatically)"
        )
        return
    preference = load_opencode_preference(TOOLS)
    if not preference:
        write_step(
            "OpenCode choice: none yet (first interactive launch asks; "
            f"--opencode-version X.Y.Z switches without prompting)"
        )
        return
    if preference.get("source") == "path":
        saved_path = preference.get("path")
        live_version = (
            _opencode_version(saved_path)
            if saved_path and Path(saved_path).is_file()
            else None
        )
        write_step(
            f"OpenCode choice: PATH v{live_version or preference.get('version') or 'unknown'} "
            f"({saved_path})"
        )
    else:
        write_step(
            f"OpenCode choice: v{preference.get('version')} "
            f"(saved in {opencode_choice_path(TOOLS)})"
        )
    declined = preference.get("declinedRecommended") or []
    current = preference.get("version")
    if (
        current != OPENCODE_VERSION
        and preference.get("source") == "version"
        and OPENCODE_VERSION not in declined
    ):
        write_step(
            f"New recommended OpenCode: v{OPENCODE_VERSION} "
            "(asked once on the next interactive launch)"
        )
    history = preference.get("history") or []
    if history:
        write_step(f"OpenCode history ({len(history)} event(s), latest first):")
        for entry in reversed(history[-3:]):
            _write(
                f"    {entry.get('at', '?')}  {entry.get('action', '?')}  "
                f"v{entry.get('from', '?')} -> v{entry.get('to', '?')} "
                f"[{entry.get('source', '?')}; recommended v{entry.get('recommended', '?')}]"
            )


def show_launcher_status(no_update: bool = False) -> None:
    _write("")
    _write("  Launcher status", "cyan")
    _write("  ---------------", "darkcyan")
    show_opencode_status()
    baseline = ul.read_manifest(str(BASELINE_PATH))
    source = "local baseline"
    if not baseline:
        baseline = ul.read_manifest(str(MANIFEST_PATH))
        source = "shipped manifest"
    if not baseline:
        if (ROOT / ".git").exists():
            write_step("Git checkout: use 'git status' for local changes; updates come from origin/main.")
        else:
            write_warn("No manifest found. Download a release once to enable update tracking.")
        return

    write_step(f"Version:  v{baseline['version']} ({source})")
    if baseline.get("repo"):
        write_step(f"Repo:     {baseline['repo']}")
    write_step(f"Baseline: {BASELINE_PATH}")
    if not BASELINE_PATH.exists():
        write_step("No local baseline yet; the shipped manifest is adopted on the next launch.")
    if (ROOT / ".git").exists():
        write_step("Note: this is a git checkout; the shipped manifest can lag behind main.")

    changes = ul.local_changes(str(ROOT), baseline["files"])
    modified = changes["modified"]
    missing = changes["missing"]
    write_step(f"Tracked files: {len(baseline['files'])}")
    if not modified:
        write_step("Locally modified: none")
    else:
        write_step(f"Locally modified ({len(modified)}):")
        for path in modified:
            _write(f"    M {path}", "yellow")
    if missing:
        write_step(f"Missing ({len(missing)}):")
        for path in missing:
            _write(f"    ! {path}", "yellow")
    if changes["total"] > 0 and not no_update:
        write_step("Startup recovery: if local edits break startup, the latest release is restored")
        write_step("and your copies are saved under .runtime/backup/local-modifications/.")

    if no_update:
        write_step("Latest release: skipped (-NoUpdate)")
        return
    repo = baseline.get("repo") or REPO_SLUG
    release = ul.get_latest_release(repo)
    if release.get("status") == "ok":
        if ul.is_newer(release.get("version", ""), baseline["version"]):
            write_step(f"Latest release: v{release['version']} (update available)")
        else:
            write_step(f"Latest release: v{release['version']} (up to date)")
    elif release.get("status") == "none":
        write_step("Latest release: none published yet")
    else:
        write_warn(f"Latest release: unavailable ({release.get('message', '')})")

# --------------------------------------------------------------- toolchain


def _linux_arch() -> str:
    machine = platform.machine().lower()
    return {
        "x86_64": "x64", "amd64": "x64", "x64": "x64",
        "aarch64": "arm64", "arm64": "arm64",
    }.get(machine, machine)


def _is_musl() -> bool:
    try:
        for candidate in ("/lib/ld-musl-x86_64.so.1", "/lib/ld-musl-aarch64.so.1"):
            if os.path.exists(candidate):
                return True
        if shutil.which("ldd"):
            done = subprocess.run(["ldd", "--version"], capture_output=True, text=True, timeout=5)
            text = (done.stdout or "") + (done.stderr or "")
            return "musl" in text.lower()
    except Exception:
        pass
    return False


def extract_tar_gz(archive: str, destination: Path) -> None:
    """Safely extract a .tar.gz, refusing members that escape destination."""
    destination = Path(destination)
    if destination.exists():
        shutil.rmtree(destination, ignore_errors=True)
    destination.mkdir(parents=True, exist_ok=True)
    base = os.path.abspath(str(destination))
    with tarfile.open(archive, "r:gz") as tar:
        for member in tar.getmembers():
            name = member.name.replace("\\", "/")
            target = os.path.abspath(os.path.join(base, *name.split("/")))
            if os.path.commonpath([base, target]) != base:
                raise RuntimeError(f"unsafe path in archive: {member.name}")
            if member.issym() or member.islnk():
                link = member.linkname.replace("\\", "/")
                link_target = os.path.abspath(os.path.join(os.path.dirname(target), link))
                if os.path.commonpath([base, link_target]) != base:
                    raise RuntimeError(f"unsafe link in archive: {member.name}")
            if member.isdir():
                os.makedirs(target, exist_ok=True)
            elif member.isfile():
                os.makedirs(os.path.dirname(target), exist_ok=True)
                source = tar.extractfile(member)
                if source is None:
                    continue
                with source, open(target, "wb") as sink:
                    shutil.copyfileobj(source, sink)
                mode = member.mode & 0o777
                if mode:
                    try:
                        os.chmod(target, mode)
                    except OSError:
                        pass


def _find_file_named(root: Path, name: str) -> Path | None:
    if not root.exists():
        return None
    for path in root.rglob(name):
        if path.is_file():
            return path
    return None


def _remote_text(url: str, timeout: int = 15) -> str | None:
    try:
        return ul.fetch_text(url, timeout=timeout)
    except Exception:
        return None


def _parse_opencode_version(text: str) -> str | None:
    match = re.search(r"(\d+\.\d+\.\d+)", text or "")
    return match.group(1) if match else None


def _opencode_version(path: str | Path) -> str | None:
    try:
        done = subprocess.run(
            [str(path), "--version"], capture_output=True, text=True, timeout=15
        )
    except Exception:
        return None
    if done.returncode != 0:
        return None
    return _parse_opencode_version((done.stdout or "") + "\n" + (done.stderr or ""))


def normalize_opencode_version(value: Any) -> str | None:
    """Return a normalized OpenCode version (without a leading v), or None."""
    text = str(value or "").strip()
    if text[:1].lower() == "v":
        text = text[1:]
    if re.fullmatch(r"\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?", text):
        return text
    return None


def install_opencode(tools: Path = TOOLS, version: str | None = None) -> str:
    version = normalize_opencode_version(version) if version else OPENCODE_VERSION
    if not version:
        raise RuntimeError(f"Invalid OpenCode version: {version!r}")
    arch = _linux_arch()
    if arch not in {"x64", "arm64"}:
        raise RuntimeError(f"OpenCode has no Linux build for architecture {platform.machine()!r}")
    asset = f"opencode-linux-{arch}{'-musl' if _is_musl() else ''}.tar.gz"
    base = f"https://github.com/anomalyco/opencode/releases/download/v{version}"
    tools = Path(tools)
    downloads = tools / "downloads"
    downloads.mkdir(parents=True, exist_ok=True)
    write_step(f"Downloading OpenCode v{version} (~{125 if arch == 'x64' else 80} MB, one time)...")
    archive = downloads / asset
    # Large release asset: allow slow links (the 125 MB x64 archive was observed
    # at ~300 KB/s; a fixed 180 s limit aborts such downloads part-way).
    ul.download_file(f"{base}/{asset}", str(archive), timeout=600)
    expected = ul.get_sum_for_asset(f"{base}/SHA256SUMS", asset)
    if expected:
        actual = _sha256_of(str(archive))
        if actual.lower() != expected.lower():
            try:
                archive.unlink()
            except OSError:
                pass
            raise RuntimeError(
                f"OpenCode v{version} checksum mismatch. expected={expected} actual={actual}"
            )
    else:
        write_warn(f"No checksum published for OpenCode v{version}; skipping verification.")
    staging = tools / f".opencode-staging-{uuid.uuid4().hex}"
    try:
        extract_tar_gz(str(archive), staging)
        found = _find_file_named(staging, "opencode")
        if not found:
            raise RuntimeError("opencode was not found inside the archive.")
        reported = _opencode_version(found)
        if reported != version:
            raise RuntimeError(
                f"Downloaded OpenCode reported version {reported or 'unknown'}, expected {version}."
            )
        extract_dir = tools / "opencode"
        extract_dir.mkdir(parents=True, exist_ok=True)
        target = extract_dir / "opencode"
        temporary = extract_dir / f".opencode-{uuid.uuid4().hex}.tmp"
        try:
            shutil.copyfile(found, temporary)
            os.chmod(temporary, 0o755)
            os.replace(temporary, target)
        except Exception:
            try:
                temporary.unlink()
            except OSError:
                pass
            raise
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    try:
        archive.unlink()
    except OSError:
        pass
    return str(target)


def resolve_opencode(
    root: Path | None = None,
    tools: Path | None = None,
    version: str | None = None,
    *,
    use_vendor: bool = True,
    allow_fallback: bool = True,
) -> str:
    root = Path(root or ROOT)
    tools = Path(tools or TOOLS)
    version = normalize_opencode_version(version) if version else OPENCODE_VERSION
    if not version:
        raise RuntimeError(f"Invalid OpenCode version: {version!r}")
    vendor = root / "vendor" / "opencode" / "opencode"
    if use_vendor and vendor.is_file():
        vendor_version = _opencode_version(vendor)
        if vendor_version and vendor_version != OPENCODE_VERSION:
            write_warn(
                f"vendor/opencode reports v{vendor_version}, expected pinned "
                f"v{OPENCODE_VERSION}; using the vendor copy."
            )
        return str(vendor)

    cached = tools / "opencode" / "opencode"
    cached_version = _opencode_version(cached) if cached.is_file() else None
    if cached_version == version:
        return str(cached)

    # Prefer the pinned download over a global/PATH opencode: newer OpenCode
    # releases (v2.6.0+) hide free-tier reset times, while the pin shows them.
    try:
        return install_opencode(tools, version=version)
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001
        install_error = str(exc)

    if not allow_fallback:
        raise RuntimeError(install_error)

    install_label = (
        f"pinned OpenCode v{version}"
        if version == OPENCODE_VERSION else f"OpenCode v{version}"
    )
    if cached_version:
        write_warn(f"Could not download {install_label}: {install_error}")
        write_warn(f"Using cached OpenCode v{cached_version} at {cached}.")
        return str(cached)

    on_path = shutil.which("opencode")
    if on_path:
        path_version = _opencode_version(on_path) or "unknown version"
        write_warn(f"Could not download {install_label}: {install_error}")
        write_warn(f"Falling back to PATH opencode ({path_version}) at {on_path}.")
        return on_path

    fail(
        f"OpenCode is not available: {install_error}\n  Install OpenCode, place the "
        "opencode binary in vendor/opencode/, or retry with network access."
    )
    return ""


# --------------------------------------------------------- OpenCode preference


def opencode_choice_path(tools: Path = TOOLS) -> Path:
    return Path(tools) / OPENCODE_CHOICE_FILE


def load_opencode_preference(tools: Path = TOOLS) -> dict[str, Any] | None:
    path = opencode_choice_path(tools)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("expected a JSON object")
        source = str(data.get("source") or "").strip().lower()
        raw_version = str(data.get("version") or "").strip()
        if source == "version":
            version = normalize_opencode_version(raw_version)
            if not version:
                raise ValueError(f"invalid version {raw_version!r}")
        elif source == "path":
            version = normalize_opencode_version(raw_version) or raw_version or "unknown"
        else:
            raise ValueError(f"invalid source {source!r}")
        declined = data.get("declinedRecommended")
        history = data.get("history")
        # Accept a single scalar/dict too: Windows PowerShell 5.1 can unwrap
        # one-element arrays in some JSON writers, and the same .runtime may be
        # shared with a Windows checkout.
        declined_list = declined if isinstance(declined, list) else ([declined] if declined else [])
        history_list = history if isinstance(history, list) else ([history] if history else [])
        return {
            "version": version,
            "source": source,
            "path": data.get("path") if isinstance(data.get("path"), str) else None,
            "seenRecommended": data.get("seenRecommended"),
            "declinedRecommended": [str(v) for v in declined_list],
            "history": [h for h in history_list if isinstance(h, dict)],
        }
    except Exception as exc:  # noqa: BLE001
        write_warn(f"Could not read OpenCode preference {path}: {exc}; ignoring it.")
        return None


def save_opencode_preference(tools: Path, state: dict[str, Any]) -> bool:
    path = opencode_choice_path(tools)
    temporary = path.with_name(path.name + ".tmp-" + uuid.uuid4().hex)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary.write_text(
            json.dumps(state, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )
        os.replace(temporary, path)
        return True
    except Exception as exc:  # noqa: BLE001
        write_warn(f"Could not save OpenCode preference {path}: {exc}")
        try:
            temporary.unlink()
        except OSError:
            pass
        return False


def _new_opencode_preference(
    version: str,
    source: str,
    *,
    previous: dict[str, Any] | None = None,
    path: str | None = None,
    action: str = "select",
) -> dict[str, Any]:
    history = list((previous or {}).get("history") or [])
    entry = {
        "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "action": action,
        "to": version,
        "source": source,
        "recommended": OPENCODE_VERSION,
    }
    if previous and previous.get("version"):
        entry["from"] = previous.get("version")
    history.append(entry)
    return {
        "version": version,
        "source": source,
        "path": path,
        "seenRecommended": OPENCODE_VERSION,
        "declinedRecommended": list((previous or {}).get("declinedRecommended") or []),
        "history": history[-25:],
    }


def _find_path_opencode() -> dict[str, str | None] | None:
    candidate = shutil.which("opencode")
    if not candidate:
        return None
    return {"path": candidate, "version": _opencode_version(candidate)}


def _ask_line(ask: Any, prompt_text: str) -> str | None:
    reader = input if ask is None else ask
    try:
        return str(reader(prompt_text))
    except (EOFError, KeyboardInterrupt):
        return None


def _try_opencode_version(
    root: Path, tools: Path, version: str
) -> tuple[str | None, str | None]:
    try:
        binary = resolve_opencode(
            root, tools, version=version, use_vendor=False, allow_fallback=False
        )
        return binary, None
    except SystemExit as exc:
        return None, f"launcher exited ({exc.code})"
    except Exception as exc:  # noqa: BLE001
        return None, str(exc)


def prompt_first_run_opencode(
    root: Path,
    tools: Path,
    path_candidate: dict[str, str | None] | None = None,
    *,
    ask: Any = None,
    previous: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], str]:
    if path_candidate is None:
        path_candidate = _find_path_opencode()
    while True:
        options: list[tuple[str, str | None, str]] = [
            (
                "recommended",
                OPENCODE_VERSION,
                f"Recommended - v{OPENCODE_VERSION}: {OPENCODE_RECOMMENDED_NOTE}",
            )
        ]
        seen = {OPENCODE_VERSION}
        for known_version, note in OPENCODE_KNOWN_GOOD:
            normalized = normalize_opencode_version(known_version)
            if normalized and normalized not in seen:
                seen.add(normalized)
                options.append(("version", normalized, f"Tested older - v{normalized}: {note}"))
        if path_candidate:
            path_version = path_candidate.get("version") or "unknown version"
            options.append((
                "path",
                path_candidate.get("path"),
                f"Use OpenCode on PATH - v{path_version}: {path_candidate.get('path')}",
            ))
        options.append(("custom", None, "Enter a specific version (for example 2.5.1 or v2.6.2)"))
        _write("")
        _write("  OpenCode setup (first run)", "cyan")
        _write(
            f"  Recommended: v{OPENCODE_VERSION} - {OPENCODE_RECOMMENDED_NOTE}",
            "darkgray",
        )
        for index, (_kind, _value, label) in enumerate(options, start=1):
            _write(f"    [{index}] {label}")
        answer = _ask_line(ask, "  Select [1]: ")
        if answer is None:
            raise EOFError("OpenCode version selection cancelled.")
        answer = answer.strip() or "1"
        if not answer.isdigit() or not 1 <= int(answer) <= len(options):
            write_warn(f"Invalid choice '{answer}'. Enter a number from 1 to {len(options)}.")
            continue
        kind, value, _label = options[int(answer) - 1]
        if kind == "path":
            chosen_path = value or ""
            if not chosen_path or not Path(chosen_path).is_file():
                write_warn(f"PATH OpenCode is no longer available at {chosen_path or '(none)'}.")
                path_candidate = _find_path_opencode()
                continue
            actual = _opencode_version(chosen_path) or "unknown"
            preference = _new_opencode_preference(
                actual,
                "path",
                previous=previous,
                path=chosen_path,
                action="reselect" if previous else "select",
            )
            return preference, chosen_path
        if kind == "custom":
            while True:
                raw = _ask_line(ask, "  Version (blank to go back): ")
                if raw is None:
                    raise EOFError("OpenCode version selection cancelled.")
                if not raw.strip():
                    break
                version = normalize_opencode_version(raw)
                if not version:
                    write_warn(
                        f"'{raw.strip()}' is not a valid version; expected something like 2.5.1."
                    )
                    continue
                if version not in seen:
                    write_step(
                        f"OpenCode v{version} is not in this launcher's tested list; trying it anyway."
                    )
                binary, error = _try_opencode_version(root, tools, version)
                if binary:
                    preference = _new_opencode_preference(
                        version,
                        "version",
                        previous=previous,
                        action="update" if previous else "select",
                    )
                    return preference, binary
                write_warn(f"Could not install OpenCode v{version}: {error}")
                write_step("Check the version number and network, or enter another version.")
            continue
        version = value or OPENCODE_VERSION
        binary, error = _try_opencode_version(root, tools, version)
        if binary:
            preference = _new_opencode_preference(
                version,
                "version",
                previous=previous,
                action="update" if previous else "select",
            )
            return preference, binary
        write_warn(f"Could not install OpenCode v{version}: {error}")
        write_step("Choose another option, retry, or press Ctrl+C to cancel.")


def prompt_recommended_opencode_update(
    root: Path,
    tools: Path,
    state: dict[str, Any],
    current_version: str,
    *,
    ask: Any = None,
) -> tuple[dict[str, Any], str | None, bool]:
    recommended = OPENCODE_VERSION
    _write("")
    _write("  OpenCode recommendation changed", "cyan")
    _write(
        f"  This launcher now recommends v{recommended}: {OPENCODE_RECOMMENDED_NOTE}",
        "darkgray",
    )
    _write(f"  You are using v{current_version}.")
    answer = _ask_line(ask, f"  Switch to v{recommended}? [y/N]: ")
    if answer is None:
        answer = ""
    if answer.strip().lower() in {"y", "yes"}:
        binary, error = _try_opencode_version(root, tools, recommended)
        if binary:
            preference = _new_opencode_preference(
                recommended, "version", previous=state, action="switch"
            )
            return preference, binary, True
        write_warn(f"Could not install recommended OpenCode v{recommended}: {error}")
        write_warn(
            f"Keeping v{current_version}; switch later with --opencode-version {recommended}."
        )
        return state, None, False
    declined = list(state.get("declinedRecommended") or [])
    if recommended not in declined:
        declined.append(recommended)
    preference = dict(state)
    preference["seenRecommended"] = recommended
    preference["declinedRecommended"] = declined[-10:]
    history = list(state.get("history") or [])
    history.append({
        "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "action": "decline",
        "from": current_version,
        "to": current_version,
        "source": state.get("source"),
        "recommended": recommended,
    })
    preference["history"] = history[-25:]
    return preference, None, False


def resolve_opencode_for_launch(
    root: Path | None = None,
    tools: Path | None = None,
    *,
    interactive: bool = False,
    requested_version: str | None = None,
    ask: Any = None,
) -> str:
    root = Path(root or ROOT)
    tools = Path(tools or TOOLS)
    if os.environ.get("COMPUTER_USE_NO_OPENCODE_PROMPT", "").lower() in {"1", "true", "yes", "on"}:
        interactive = False

    vendor = root / "vendor" / "opencode" / "opencode"
    if vendor.is_file():
        return resolve_opencode(root, tools)

    state = load_opencode_preference(tools)
    path_candidate = _find_path_opencode()

    if requested_version:
        requested = normalize_opencode_version(requested_version)
        if not requested:
            fail(
                f"Invalid OpenCode version '{requested_version}'. "
                "Use a version such as 2.5.1."
            )
        try:
            binary = resolve_opencode(
                root, tools, version=requested, use_vendor=False, allow_fallback=False
            )
        except Exception as exc:  # noqa: BLE001
            fail(
                f"Could not install OpenCode v{requested}: {exc}\n"
                "  Check the version number and network, then try again."
            )
        preference = _new_opencode_preference(
            requested,
            "version",
            previous=state,
            action="switch" if state else "select",
        )
        save_opencode_preference(tools, preference)
        write_ok(f"OpenCode preference saved: v{requested}")
        return binary

    if state is None:
        if not interactive:
            return resolve_opencode(root, tools)
        try:
            preference, binary = prompt_first_run_opencode(
                root, tools, path_candidate, ask=ask
            )
        except EOFError as exc:
            fail(str(exc))
        save_opencode_preference(tools, preference)
        write_ok(
            f"OpenCode preference saved: v{preference.get('version')} "
            f"({opencode_choice_path(tools)})"
        )
        return binary

    source = str(state.get("source") or "")
    binary: str | None = None
    current_version = str(state.get("version") or "unknown")
    selected_version: str | None = None

    if source == "path":
        saved_path = state.get("path")
        if saved_path and Path(saved_path).is_file():
            binary = str(saved_path)
            current_version = _opencode_version(binary) or current_version
        else:
            write_warn(f"Saved PATH OpenCode is missing: {saved_path or '(none)'}")
            if interactive:
                try:
                    preference, binary = prompt_first_run_opencode(
                        root, tools, path_candidate, ask=ask, previous=state
                    )
                except EOFError as exc:
                    fail(str(exc))
                save_opencode_preference(tools, preference)
                return binary
            if path_candidate and path_candidate.get("path"):
                return str(path_candidate["path"])
            return resolve_opencode(root, tools)
    elif source == "version":
        selected_version = normalize_opencode_version(state.get("version"))
        if not selected_version:
            write_warn(
                f"OpenCode preference has an invalid version {state.get('version')!r}; resetting."
            )
            if interactive:
                try:
                    preference, binary = prompt_first_run_opencode(
                        root, tools, path_candidate, ask=ask, previous=state
                    )
                except EOFError as exc:
                    fail(str(exc))
                save_opencode_preference(tools, preference)
                return binary
            return resolve_opencode(root, tools)
        current_version = selected_version
    else:
        write_warn(f"OpenCode preference has an invalid source {source!r}; resetting.")
        if interactive:
            try:
                preference, binary = prompt_first_run_opencode(
                    root, tools, path_candidate, ask=ask, previous=state
                )
            except EOFError as exc:
                fail(str(exc))
            save_opencode_preference(tools, preference)
            return binary
        return resolve_opencode(root, tools)

    recommended = OPENCODE_VERSION
    if (
        interactive
        and current_version != recommended
        and recommended not in (state.get("declinedRecommended") or [])
        and state.get("seenRecommended") != recommended
    ):
        try:
            preference, switched_binary, switched = prompt_recommended_opencode_update(
                root, tools, state, current_version, ask=ask
            )
        except EOFError:
            preference, switched_binary, switched = state, None, False
        if switched and switched_binary:
            save_opencode_preference(tools, preference)
            write_ok(f"OpenCode switched to v{preference.get('version')}.")
            return switched_binary
        if preference != state:
            save_opencode_preference(tools, preference)

    if source == "path" and binary:
        return binary
    if selected_version:
        return resolve_opencode(
            root, tools, version=selected_version, use_vendor=False, allow_fallback=True
        )
    return resolve_opencode(root, tools)


def install_uv(tools: Path = TOOLS) -> str:
    version = UV_VERSION
    arch = _linux_arch()
    if arch not in {"x64", "arm64"}:
        raise RuntimeError(f"uv has no pinned Linux build for architecture {platform.machine()!r}")
    triple = "x86_64" if arch == "x64" else "aarch64"
    libc = "musl" if _is_musl() else "gnu"
    asset = f"uv-{triple}-unknown-linux-{libc}.tar.gz"
    base = f"https://github.com/astral-sh/uv/releases/download/{version}"
    write_step(f"Downloading uv v{version} (~25 MB, one time)...")
    archive = tools / "downloads" / asset
    ul.download_file(f"{base}/{asset}", str(archive), timeout=300)
    sums = _remote_text(f"{base}/{asset}.sha256")
    if sums:
        expected = sums.strip().split()[0] if sums.strip() else ""
        actual = _sha256_of(str(archive))
        if expected and actual.lower() != expected.lower():
            try:
                archive.unlink()
            except OSError:
                pass
            raise RuntimeError(
                f"uv v{version} checksum mismatch. expected={expected} actual={actual}"
            )
    extract_dir = tools / "uv"
    extract_tar_gz(str(archive), extract_dir)
    found = _find_file_named(extract_dir, "uv")
    if not found:
        raise RuntimeError("uv was not found inside the archive.")
    target = extract_dir / "uv"
    if found != target:
        shutil.move(str(found), str(target))
    try:
        os.chmod(target, 0o755)
    except OSError:
        pass
    try:
        archive.unlink()
    except OSError:
        pass
    return str(target)


def resolve_uv(root: Path | None = None, tools: Path | None = None) -> str | None:
    root = Path(root or ROOT)
    tools = Path(tools or TOOLS)
    for candidate in (
        root / "vendor" / "uv" / "uv",
        tools / "uv" / "uv",
    ):
        if candidate.is_file():
            return str(candidate)
    on_path = shutil.which("uv")
    if on_path:
        return on_path
    try:
        return install_uv(tools)
    except Exception as exc:  # noqa: BLE001
        write_warn(f"Could not download uv: {exc}")
        return None


def prepare_vendor(root: Path | None = None, tools: Path | None = None) -> int:
    """Copy the pinned OpenCode and uv binaries into vendor/ and return 0."""
    root = Path(root or ROOT)
    tools = Path(tools or TOOLS)
    vendor_opencode = root / "vendor" / "opencode" / "opencode"
    vendor_uv = root / "vendor" / "uv" / "uv"
    if vendor_opencode.exists() and vendor_uv.exists():
        _write("")
        write_ok("vendor/ already contains the pinned portable toolchain; nothing to do.")
        write_step("Delete vendor/opencode/opencode and vendor/uv/uv to rebuild it.")
        return 0
    _write("")
    write_step("Preparing the portable toolchain in vendor/ ...")
    try:
        cached_opencode = tools / "opencode" / "opencode"
        if not cached_opencode.is_file() or _opencode_version(cached_opencode) != OPENCODE_VERSION:
            install_opencode(tools)
        vendor_opencode.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(cached_opencode, vendor_opencode)
        os.chmod(vendor_opencode, 0o755)

        cached_uv = tools / "uv" / "uv"
        if not cached_uv.is_file():
            install_uv(tools)
        vendor_uv.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(cached_uv, vendor_uv)
        os.chmod(vendor_uv, 0o755)
    except Exception as exc:  # noqa: BLE001
        fail(f"Could not prepare the portable toolchain: {exc}")
    total = 0
    vendor = root / "vendor"
    if vendor.exists():
        for path in vendor.rglob("*"):
            if path.is_file():
                try:
                    total += path.stat().st_size
                except OSError:
                    pass
    _write("")
    write_ok(f"vendor/ toolchain is ready ({round(total / (1024 * 1024), 1)} MB).")
    write_step("On another machine the first run still downloads Python and packages (OpenCode needs internet anyway).")
    write_step("If you also copy .runtime, its bundled Python/uv cache lets the venv rebuild without re-downloading.")
    write_step("That rebuild restores the native tools.")
    return 0


# --------------------------------------------------------------- runtime


def _runtime_env() -> dict:
    env = dict(os.environ)
    env["UV_PYTHON_INSTALL_DIR"] = str(TOOLS / "python")
    env["UV_CACHE_DIR"] = str(TOOLS / "uv-cache")
    # Install one package at a time. uv's parallel copy phase intermittently
    # fails with ENOMEM inside WSL1 (observed as "failed to copy file ...
    # Cannot allocate memory"); serial installs complete reliably and the
    # dependency set is small.
    env["UV_CONCURRENT_INSTALLS"] = "1"
    return env


def run_external(cmd: list[str], cwd: Path | None = None, env: dict | None = None) -> int:
    """Run a native command with inherited stdio, returning its exit code."""
    try:
        done = subprocess.run(cmd, cwd=str(cwd) if cwd else None, env=env or os.environ)
        return int(done.returncode or 0)
    except FileNotFoundError:
        return 127
    except KeyboardInterrupt:
        return 130


def _python3_candidates() -> list[str]:
    found: list[str] = []
    for name in ("python3", "python"):
        path = shutil.which(name)
        if path and path not in found:
            found.append(path)
    return found


def new_runtime(uv: str | None, venv: Path = VENV, venv_py: Path = VENV_PY,
                tools: Path = TOOLS) -> None:
    write_step("Creating isolated Python runtime at .runtime/venv")
    env = _runtime_env()
    code = 1
    if uv:
        commands = [
            [uv, "venv", "--python", "3.12", "--relocatable", "--managed-python", str(venv)],
            [uv, "venv", "--python", "3.12", "--relocatable", str(venv)],
            [uv, "venv", "--python", "3.12", str(venv)],
            [uv, "venv", str(venv)],
        ]
        for command in commands:
            code = run_external(command, env=env)
            if code == 0:
                break
    else:
        for python in _python3_candidates():
            code = run_external([python, "-m", "venv", str(venv)], env=env)
            if code == 0:
                break
    if not venv_py.is_file():
        fail("Could not create the virtual environment. Check the network connection.")


def _install_packages(uv: str | None, venv_py: Path = VENV_PY,
                      packages: list[str] | None = None, label: str = "",
                      reinstall: bool = False) -> None:
    packages = packages or RUNTIME_PACKAGES
    write_step(label)
    if uv:
        command = [uv, "pip", "install", "--python", str(venv_py)]
        if reinstall:
            command.append("--reinstall")
        command.extend(packages)
        code = run_external(command, env=_runtime_env())
    else:
        command = [str(venv_py), "-m", "pip", "install", "--disable-pip-version-check"]
        if reinstall:
            command.extend(["--upgrade", "--force-reinstall"])
        command.extend(packages)
        code = run_external(command, env=_runtime_env())
    if code != 0:
        raise RuntimeError(f"Install failed: {' '.join(packages)}")


def test_runtime(venv_py: Path = VENV_PY, check_code: str = RUNTIME_IMPORT_CHECK) -> tuple[bool, str]:
    """Import the native runtime packages; returns (ok, captured error text)."""
    try:
        done = subprocess.run(
            [str(venv_py), "-c", check_code],
            capture_output=True, text=True, timeout=60,
        )
        text = ((done.stdout or "") + (done.stderr or "")).strip()
        return done.returncode == 0, text
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)


def format_runtime_error_lines(text: str, max_lines: int = 24) -> list[str]:
    lines = [line.rstrip() for line in re.split(r"\r?\n", text or "") if line.strip()]
    if len(lines) <= max_lines:
        return lines
    head = max_lines // 3
    tail = max_lines - head - 1
    return lines[:head] + ["..."] + lines[-tail:]


def show_runtime_error(text: str) -> None:
    if not text:
        return
    _write("  The import check reported:", "yellow")
    for line in format_runtime_error_lines(text):
        _write(f"    {line}", "darkgray")


def ensure_runtime(uv: str | None, reinstall: bool = False, venv: Path = VENV,
                   venv_py: Path = VENV_PY) -> None:
    if reinstall and venv.exists():
        write_step("Removing old runtime (requested --reinstall)...")
        shutil.rmtree(venv, ignore_errors=True)

    usable = False
    if venv_py.is_file():
        usable = run_external([str(venv_py), "-c", "import sys"]) == 0

    if not usable:
        if venv.exists():
            write_warn("The existing runtime does not run here (copied from another machine?). Rebuilding it.")
            shutil.rmtree(venv, ignore_errors=True)
        new_runtime(uv, venv, venv_py)
        try:
            _install_packages(uv, venv_py, label="Installing MCP server dependencies...")
        except Exception as exc:  # noqa: BLE001
            # WSL1 occasionally returns ENOMEM from one uv copy; the cache is
            # already populated, so one retry almost always succeeds.
            write_warn(f"Dependency install failed ({exc}); retrying once...")
            try:
                _install_packages(uv, venv_py, label="Retrying MCP server dependency install...")
            except Exception as retry_exc:  # noqa: BLE001
                fail(f"Could not install the MCP server dependencies: {retry_exc}")
        ok, error_text = test_runtime(venv_py)
        if not ok:
            show_runtime_error(error_text)
            fail("The isolated runtime cannot import mcp/Pillow/python-xlib.")
        return

    ok, error_text = test_runtime(venv_py)
    if ok:
        return
    write_warn("Runtime is incomplete; repairing base dependencies.")
    show_runtime_error(error_text)
    try:
        _install_packages(uv, venv_py, label="Force-reinstalling MCP server dependencies...", reinstall=True)
    except Exception as exc:  # noqa: BLE001
        write_warn(str(exc))
    ok, error_text = test_runtime(venv_py)
    if ok:
        return
    write_warn("The repair did not fix the imports; rebuilding the isolated runtime from scratch.")
    shutil.rmtree(venv, ignore_errors=True)
    new_runtime(uv, venv, venv_py)
    try:
        _install_packages(uv, venv_py, label="Installing MCP server dependencies into the fresh runtime...", reinstall=True)
    except Exception as exc:  # noqa: BLE001
        write_warn(str(exc))
    ok, error_text = test_runtime(venv_py)
    if not ok:
        show_runtime_error(error_text)
        fail("The isolated runtime still cannot import mcp/Pillow/python-xlib after a clean rebuild.")

# --------------------------------------------------------------- local modifications


def launcher_local_changes(root: Path | None = None, baseline_path: Path | None = None,
                           manifest_path: Path | None = None) -> dict | None:
    root = Path(root or ROOT)
    baseline_path = Path(baseline_path or BASELINE_PATH)
    manifest_path = Path(manifest_path or MANIFEST_PATH)
    baseline = ul.read_manifest(str(baseline_path))
    source = "local baseline"
    if not baseline:
        baseline = ul.read_manifest(str(manifest_path))
        source = "shipped manifest"
    if not baseline:
        return None
    changes = ul.local_changes(str(root), baseline["files"])
    changes["baseline"] = baseline
    changes["source"] = source
    return changes


def show_local_modification_warning(state: dict | None) -> bool:
    if not state or state.get("total", 0) <= 0:
        return False
    items = [f"M {p}" for p in state.get("modified", [])]
    items += [f"! {p}" for p in state.get("missing", [])]
    write_warn(f"Local source modifications detected ({state['total']} tracked file(s)):")
    for item in items[:12]:
        _write(f"    {item}", "yellow")
    if len(items) > 12:
        write_step(f"    ... and {len(items) - 12} more")
    write_step("These files are kept across updates. If they stop startup, the launcher")
    write_step("restores the latest GitHub release and saves your copies under")
    write_step(".runtime/backup/local-modifications/ (plain backup files, not a version).")
    return True


def _run_recovery_script(reason: str = "", on_line=None) -> tuple[int, list[str]]:
    """Run the self-contained recovery script; 0 recovered, 2 nothing, 1 failed."""
    if not RECOVER_SCRIPT.is_file():
        on_line(f"  recovery script missing: {RECOVER_SCRIPT}") if on_line else None
        return 1, []
    command = [sys.executable, str(RECOVER_SCRIPT)]
    if reason:
        command += ["--reason", reason]
    lines: list[str] = []
    try:
        process = subprocess.Popen(
            command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, errors="replace", bufsize=1,
        )
    except OSError as exc:
        if on_line:
            on_line(f"  recovery failed to start: {exc}")
        return 1, []
    assert process.stdout is not None
    for raw in process.stdout:
        line = raw.rstrip("\r\n")
        if line:
            lines.append(line)
            if on_line:
                on_line(line)
    return int(process.wait() or 0), lines


def test_server_selfcheck(venv_py: Path, server: Path, timeout: int = 30) -> dict:
    """Run the MCP server --self-check with a temporary session token."""
    env = dict(os.environ)
    saved = {key: env.get(key) for key in (
        "COMPUTER_USE_SESSION_TOKEN", "COMPUTER_USE_PARENT_PID", "COMPUTER_USE_READ_ONLY")}
    env["COMPUTER_USE_SESSION_TOKEN"] = "startup-preflight"
    env["COMPUTER_USE_PARENT_PID"] = str(os.getpid())
    env.pop("COMPUTER_USE_READ_ONLY", None)
    try:
        done = subprocess.run(
            [str(venv_py), str(server), "--self-check"],
            stdin=subprocess.DEVNULL, capture_output=True, text=True,
            timeout=timeout, env=env, errors="replace",
        )
        text = ((done.stdout or "") + "\n" + (done.stderr or "")).replace("\r", "").strip()
    except subprocess.TimeoutExpired:
        return {"ok": False, "detail": f"server self-check timed out after {timeout} s"}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "detail": str(exc)}
    ok = ("self-check ok" in text) or ("MCP server up" in text)
    detail = ""
    if not ok:
        detail = "\n".join(text.splitlines()[:12]).strip()
    return {"ok": ok, "detail": detail}


def _compile_issue(path: Path, relative: str) -> str | None:
    try:
        source = path.read_bytes()
        compile(source, str(path), "exec")
        return None
    except SyntaxError as exc:
        return f"Python syntax error in {relative}: {exc.msg} (line {exc.lineno})"
    except Exception as exc:  # noqa: BLE001
        return f"Could not read {relative}: {exc}"


def test_launcher_startup_sources(venv_py: Path = VENV_PY, root: Path | None = None) -> dict:
    root = Path(root or ROOT)
    issues: list[str] = []
    # Compile every tracked Python script (and the critical launchers even when
    # no manifest baseline exists).
    paths: set[str] = set()
    state = launcher_local_changes(root)
    if state:
        for key in state["baseline"]["files"]:
            if key.endswith(".py"):
                paths.add(key)
    for critical in (
        "scripts/launcher_linux.py", "scripts/update_lib_linux.py",
        "scripts/launcher_recover_linux.py", "scripts/selftest_linux.py",
        "scripts/computer_use_mcp_linux.py",
    ):
        paths.add(critical)
    for rel in sorted(paths):
        full = root.joinpath(*rel.split("/"))
        if full.is_file():
            issue = _compile_issue(full, rel)
            if issue:
                issues.append(issue)

    if not SERVER_SCRIPT.is_file():
        issues.append(f"Missing MCP server script: {SERVER_SCRIPT}")
    elif venv_py and Path(venv_py).is_file():
        result = test_server_selfcheck(Path(venv_py), SERVER_SCRIPT)
        if not result["ok"]:
            issues.append(f"MCP server self-check failed: {result['detail']}")
    return {"ok": not issues, "issues": issues}


def resolve_launcher_startup_sources(venv_py: Path = VENV_PY) -> None:
    check = test_launcher_startup_sources(venv_py)
    if check["ok"]:
        return
    issues = list(check["issues"])
    reason_text = "; ".join(issues)
    write_warn(f"Startup check failed: {reason_text}")
    state = launcher_local_changes()
    final_issues = list(issues)
    if state and state["total"] > 0:
        write_warn(
            f"Local source modifications detected ({state['total']} file(s)); "
            "attempting recovery with the latest working release..."
        )
        code, _lines = _run_recovery_script(reason_text, lambda line: write_step(line))
        if code == 0:
            write_ok("Restored the latest working release; retrying the startup check...")
            retry = test_launcher_startup_sources(venv_py)
            if retry["ok"]:
                return
            final_issues = list(retry["issues"])
            write_warn(f"Startup check still fails after recovery: {'; '.join(final_issues)}")
        else:
            message = "Recovery failed; see the messages above."
            write_warn(message)
            final_issues = list(issues) + [message]
    else:
        write_step("No local source modifications were detected; recovery is not attempted.")
    fail(f"Cannot start: {'; '.join(final_issues)}")


# --------------------------------------------------------------- pair mode


def _run_capture(cmd: list[str], cwd: Path | None = None) -> tuple[str, int]:
    try:
        done = subprocess.run(
            cmd, cwd=str(cwd) if cwd else None, capture_output=True, text=True,
            timeout=120, errors="replace",
        )
        output = ((done.stdout or "")).strip()
        return output, int(done.returncode or 0)
    except Exception:
        return "", 1


def _service_http(method: str, url: str, headers: dict[str, str],
                  body: bytes | None = None, timeout: int = 30) -> tuple[int, bytes]:
    request = urllib.request.Request(url, data=body, method=method.upper())
    for key, value in headers.items():
        request.add_header(key, value)
    if body is not None:
        request.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return int(getattr(response, "status", response.getcode())), response.read()
    except urllib.error.HTTPError as exc:
        data = b""
        try:
            data = exc.read()
        except Exception:
            pass
        return int(exc.code), data


def run_pair_mode(opencode: str, opencode_args: list[str], run_directory: str,
                  read_only_mode: bool, server_environment: dict,
                  timeout: int = 30) -> int:
    pair_help = any(arg in {"--help", "-h", "--version", "-v"} for arg in opencode_args)
    _write("")
    write_step("Pair mode uses OpenCode's background service (not --standalone).")
    write_step(f"Computer use will be added for this folder only: {run_directory}")
    if read_only_mode:
        write_warn("Read-only mode: the paired session can inspect the desktop but cannot act.")

    service_was_running = False
    before_output, before_code = _run_capture([opencode, "service", "status"], Path(run_directory))
    if before_code == 0 and re.match(r"^https?://", before_output):
        service_was_running = True

    pair_exit = 1
    runtime_attached = False
    started_service = False
    service_url = ""
    mcp_uri = ""
    headers: dict[str, str] = {}

    # `opencode pair` starts or reuses the shared background service. Drop the
    # launcher-only inline config/token so they are not inherited by it.
    saved_env = {key: os.environ.get(key) for key in (
        "OPENCODE_CONFIG_CONTENT", "COMPUTER_USE_SESSION_TOKEN",
        "COMPUTER_USE_PARENT_PID", "COMPUTER_USE_READ_ONLY")}
    for key in saved_env:
        os.environ.pop(key, None)
    try:
        pair_exit = run_external([opencode, *opencode_args], cwd=Path(run_directory))
        if pair_exit != 0:
            write_warn(f"OpenCode pairing exited with code {pair_exit}.")
        elif pair_help:
            pass
        else:
            status_output, status_code = _run_capture([opencode, "service", "status"], Path(run_directory))
            if status_code != 0 or not re.match(r"^https?://", status_output):
                write_warn("Pairing finished, but the background service was not found.")
                pair_exit = 1
            else:
                service_url = status_output.strip().rstrip("/")
                started_service = not service_was_running
                password_output, _ = _run_capture([opencode, "service", "get", "password"], Path(run_directory))
                if not password_output:
                    write_warn("Could not read the background service password.")
                    pair_exit = 1
                else:
                    basic = base64.b64encode(f"opencode:{password_output}".encode("utf-8")).decode("ascii")
                    headers = {"Authorization": f"Basic {basic}"}
                    query = "location%5Bdirectory%5D=" + urllib.parse.quote(run_directory, safe="")
                    mcp_uri = f"{service_url}/api/experimental/mcp/computer?{query}"

                    # Do not hijack an existing `computer` server (for example a
                    # different Computer-Use window that is still attached).
                    existing = None
                    try:
                        status, data = _service_http("GET", f"{service_url}/api/mcp?{query}", headers)
                        if status == 200:
                            parsed = json.loads(data.decode("utf-8", errors="replace"))
                            for item in parsed.get("data") or []:
                                if item.get("name") == "computer":
                                    existing = item
                                    break
                    except Exception as exc:  # noqa: BLE001
                        write_step(f"Could not inspect existing MCP servers: {exc}")

                    if existing:
                        status_obj = (existing.get("status") or {}).get("status", "unknown")
                        write_warn(
                            f"A 'computer' MCP server is already registered for this folder "
                            f"(status: {status_obj})."
                        )
                        write_step(
                            "Close the other Computer-Use window, or run 'opencode service restart' "
                            "to clear a stale entry."
                        )
                        pair_exit = 1
                    else:
                        payload = json.dumps(
                            {"config": {
                                "type": "local",
                                "command": [str(VENV_PY), str(SERVER_SCRIPT)],
                                "cwd": str(ROOT),
                                "environment": dict(server_environment),
                                "timeout": {"startup": 120000, "catalog": 60000},
                            }},
                            separators=(",", ":"),
                        ).encode("utf-8")
                        for attempt in range(1, 9):
                            try:
                                status, _ = _service_http("PUT", mcp_uri, headers, payload)
                                if status in (200, 204):
                                    runtime_attached = True
                                    break
                            except Exception as exc:  # noqa: BLE001
                                if attempt == 8:
                                    write_warn(f"Could not attach computer use: {exc}")
                                else:
                                    time.sleep(0.5)
                        if not runtime_attached:
                            pair_exit = 1
                        else:
                            ready = False
                            for _attempt in range(40):
                                try:
                                    status, data = _service_http("GET", f"{service_url}/api/mcp?{query}", headers)
                                    if status == 200:
                                        parsed = json.loads(data.decode("utf-8", errors="replace"))
                                        entry = next(
                                            (i for i in (parsed.get("data") or []) if i.get("name") == "computer"),
                                            None,
                                        )
                                        entry_status = ((entry or {}).get("status") or {}).get("status")
                                        if entry and entry_status == "connected":
                                            ready = True
                                            break
                                        if entry and entry_status == "failed":
                                            break
                                except Exception:
                                    pass
                                time.sleep(0.5)
                            _write("")
                            if ready:
                                write_ok("Computer use is attached to the background service.")
                            else:
                                write_warn("Computer use was added but has not reported 'connected' yet.")
                                write_step("The paired session can retry once the MCP server finishes starting.")
                            if read_only_mode:
                                write_step("MCP server policy: read-only (inspection tools only).")
                            write_step(f"Background service: {service_url}")
                            write_step(f"In the paired app, open this folder as the project: {run_directory}")
                            write_step("The pairing links above are one-time and expire after five minutes.")
                            write_step("Keep this window open while the paired app is in use.")

                            hold_seconds = 0
                            try:
                                hold_seconds = int(str(os.environ.get("COMPUTER_USE_PAIR_HOLD_SECONDS", "0")).strip() or 0)
                            except ValueError:
                                hold_seconds = 0
                            if hold_seconds > 0:
                                write_step(f"Auto-detaching after {hold_seconds} seconds (COMPUTER_USE_PAIR_HOLD_SECONDS).")
                                time.sleep(hold_seconds)
                            elif not sys.stdin.isatty():
                                write_step("Input is not interactive: keep this process running; press Ctrl+C to detach.")
                                while True:
                                    time.sleep(60)
                            else:
                                write_step("Press Enter here to detach and clean up.")
                                try:
                                    sys.stdin.readline()
                                except (EOFError, KeyboardInterrupt):
                                    pass
    finally:
        if runtime_attached and mcp_uri and headers:
            removed = False
            for _attempt in range(5):
                try:
                    status, _ = _service_http("DELETE", mcp_uri, headers)
                    if status in (200, 204):
                        removed = True
                        break
                except Exception:
                    pass
                time.sleep(0.4)
            if removed:
                write_step("Removed the runtime computer-use server from the background service.")
            else:
                write_warn("Could not remove the runtime computer-use server; it is inert once this window closes.")
        if started_service:
            after_output, after_code = _run_capture([opencode, "service", "status"], Path(run_directory))
            if after_code == 0 and re.match(r"^https?://", after_output):
                _run_capture([opencode, "service", "stop"], Path(run_directory))
                write_step("Stopped the background service this launcher started.")
        for key, value in saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        _write("")
        if pair_exit == 0:
            _write("  Pairing detached. The computer-use tools are no longer attached.", "cyan")
        else:
            _write(f"  Pairing ended with code {pair_exit}. Nothing was left attached.", "yellow")
    return pair_exit

# --------------------------------------------------------------- main flow


def parse_arguments(argv: list[str], env: dict | None = None) -> dict:
    """Parse launcher flags and passthrough OpenCode arguments."""
    env = os.environ if env is None else env
    flags = {
        "reinstall": False, "selftest": False, "prepare_vendor": False,
        "read_only": False, "no_update": False, "print_config": False,
        "status": False, "doctor": False, "opencode_version": None,
    }
    read_only = bool(re.match(r"^(1|true|yes|on)$", str(env.get("COMPUTER_USE_READ_ONLY", "")).lower()))
    flags["read_only"] = read_only
    directory: str | None = None
    directory_error = ""
    opencode_version_error = ""
    passthrough: list[str] = []
    index = 0
    while index < len(argv):
        arg = str(argv[index])
        low = arg.lower()
        if low in {"--read-only", "-readonly"}:
            flags["read_only"] = True
        elif low in {"--no-update", "-noupdate"}:
            flags["no_update"] = True
        elif low in {"--status", "-status"}:
            flags["status"] = True
        elif low in {"--doctor", "-doctor"}:
            flags["doctor"] = True
        elif low in {"--reinstall", "-reinstall"}:
            flags["reinstall"] = True
        elif low in {"--selftest", "--self-test", "-selftest"}:
            flags["selftest"] = True
        elif low in {"--prepare-vendor", "--prepare_vendor", "-preparevendor"}:
            flags["prepare_vendor"] = True
        elif low in {"--print-config", "-printconfig"}:
            flags["print_config"] = True
        elif low in {"--opencode-version", "-opencodeversion"}:
            if index + 1 >= len(argv):
                opencode_version_error = "--opencode-version requires a version."
                break
            flags["opencode_version"] = str(argv[index + 1])
            index += 1
        elif re.match(r"^-{1,2}opencode-version=(.+)$", arg, re.I):
            flags["opencode_version"] = arg.split("=", 1)[1]
        elif low in {"-directory", "--directory"}:
            if index + 1 >= len(argv):
                directory_error = "-Directory requires a folder path."
                break
            directory = str(argv[index + 1])
            index += 1
        elif re.match(r"^-{1,2}directory=(.+)$", arg, re.I):
            directory = arg.split("=", 1)[1]
        else:
            passthrough.append(arg)
        index += 1
    flags["directory"] = directory
    flags["directory_error"] = directory_error
    flags["opencode_version_error"] = opencode_version_error
    flags["args"] = passthrough
    return flags


def main(argv: list[str] | None = None) -> int:
    global TOOLS, VENV, VENV_PY
    argv = list(sys.argv[1:] if argv is None else argv)
    opts = parse_arguments(argv)
    if opts["directory_error"]:
        fail(opts["directory_error"])
    if opts.get("opencode_version_error"):
        fail(opts["opencode_version_error"])
    read_only_mode = opts["read_only"]
    no_update_mode = opts["no_update"]
    opencode_args = opts["args"]
    directory = opts["directory"]

    if opts["status"]:
        show_launcher_status(no_update_mode)
        return 0

    if opts["doctor"]:
        # Diagnostic: print the server's JSON doctor report to stdout with no
        # launcher banner, no update check and no session token required.
        TOOLS.mkdir(parents=True, exist_ok=True)
        uv = resolve_uv(ROOT, TOOLS)
        ensure_runtime(uv, reinstall=False, venv=VENV, venv_py=VENV_PY)
        env = dict(os.environ)
        for key in ("COMPUTER_USE_SESSION_TOKEN", "COMPUTER_USE_PARENT_PID",
                    "COMPUTER_USE_READ_ONLY"):
            env.pop(key, None)
        return run_external([str(VENV_PY), str(SERVER_SCRIPT), "--doctor"], env=env)

    show_launcher_header()
    if not no_update_mode:
        write_step("Checking GitHub for launcher updates...")
    is_git = (ROOT / ".git").exists()
    if is_git:
        update_result = update_launcher_repo(
            ROOT, no_update_mode,
            on_start=lambda: show_update_panel("LAUNCHER UPDATE LOG"),
            on_line=write_update_log,
        )
    else:
        update_result = update_release_folder(
            ROOT, no_update=no_update_mode,
            on_start=lambda: show_update_panel("LAUNCHER UPDATE LOG"),
            on_line=write_update_log,
        )
    status = update_result.get("status")
    if status == "updated":
        close_update_panel("Update complete - ready for launch", "green")
        time.sleep(1.2)
        clear_launcher_screen()
        show_launcher_header()
        write_ok(update_result["message"])
    elif status == "failed":
        close_update_panel("Update failed - continuing with local version", "yellow")
        write_warn(update_result["message"])
    elif update_result.get("message"):
        if update_result.get("warning"):
            write_warn(update_result["message"])
        else:
            write_step(update_result["message"])

    local_state = launcher_local_changes()
    if local_state and local_state["total"] > 0:
        show_local_modification_warning(local_state)

    if not SERVER_SCRIPT.is_file():
        write_warn(f"Missing MCP server script: {SERVER_SCRIPT}")
        repair_state = launcher_local_changes()
        if repair_state and repair_state["total"] > 0:
            write_warn("Local source modifications detected; attempting recovery before setup...")
            code, _lines = _run_recovery_script("missing MCP server script",
                                                lambda line: write_step(line))
            if code == 0:
                write_ok("Restored the latest working release.")
            else:
                write_warn("Recovery failed; see the messages above.")
        if not SERVER_SCRIPT.is_file():
            fail(f"Missing {SERVER_SCRIPT}. Keep the scripts folder next to Computer-Use.sh.")

    LOG_DIR.mkdir(parents=True, exist_ok=True)
    TOOLS.mkdir(parents=True, exist_ok=True)

    if opts["prepare_vendor"]:
        opencode = resolve_opencode(ROOT, TOOLS)
    else:
        interactive_opencode = (
            _input_interactive()
            and not opts["selftest"]
            and not opts["print_config"]
            and not opts["status"]
            and not opts["doctor"]
        )
        opencode = resolve_opencode_for_launch(
            ROOT,
            TOOLS,
            interactive=interactive_opencode,
            requested_version=opts.get("opencode_version"),
        )
    uv = resolve_uv(ROOT, TOOLS)
    py_fallback = None
    if not uv:
        candidates = _python3_candidates()
        if not candidates:
            fail(
                "Need uv or python3 to build the isolated runtime.\n"
                "  Put the uv binary in vendor/uv/ or run once with network access and Python 3."
            )
        py_fallback = candidates[0]

    os.environ["UV_PYTHON_INSTALL_DIR"] = str(TOOLS / "python")
    os.environ["UV_CACHE_DIR"] = str(TOOLS / "uv-cache")

    opencode_label = opencode
    for portable in (ROOT / "vendor" / "opencode" / "opencode",
                     TOOLS / "opencode" / "opencode"):
        if Path(opencode) == portable:
            opencode_label = f"{opencode} (portable)"
            break
    write_step(f"OpenCode: {opencode_label}")
    if uv:
        write_step(f"uv:       {uv}")

    if opts["prepare_vendor"]:
        return prepare_vendor(ROOT, TOOLS)

    ensure_runtime(uv, reinstall=opts["reinstall"], venv=VENV, venv_py=VENV_PY)

    if opts["selftest"]:
        _write("")
        write_step("Running self-test (no OpenCode, no global changes)...")
        env = dict(os.environ)
        env["COMPUTER_USE_SESSION_TOKEN"] = "selftest"
        env.pop("COMPUTER_USE_READ_ONLY", None)
        if not SELFTEST_SCRIPT.is_file():
            fail(f"Missing self-test script: {SELFTEST_SCRIPT}")
        code = run_external([str(VENV_PY), str(SELFTEST_SCRIPT)], env=env)
        _write("")
        _write(f"  Self-test exit code {code}. Nothing was left running.", "cyan")
        return code

    resolve_launcher_startup_sources(VENV_PY)

    token = uuid.uuid4().hex
    server_environment = {
        "COMPUTER_USE_SESSION_TOKEN": token,
        "COMPUTER_USE_PARENT_PID": str(os.getpid()),
    }
    if read_only_mode:
        server_environment["COMPUTER_USE_READ_ONLY"] = "1"
    server_entry = {
        "type": "local",
        "command": [str(VENV_PY), str(SERVER_SCRIPT)],
        "cwd": str(ROOT),
        "environment": server_environment,
        "timeout": {"startup": 120000, "catalog": 60000},
    }

    start_directory = Path.cwd()
    run_directory = start_directory if start_directory.is_dir() else ROOT
    if directory:
        target = Path(directory).expanduser()
        if not target.is_dir():
            fail(f"Directory not found: {directory}")
        run_directory = target.resolve()
    run_directory_text = str(run_directory)

    pair_mode = bool(opencode_args) and opencode_args[0].lower() == "pair"
    if pair_mode:
        return run_pair_mode(opencode, opencode_args, run_directory_text,
                             read_only_mode, server_environment)

    if not INSTRUCTIONS_PATH.is_file():
        write_warn(f"Agent guide missing: {INSTRUCTIONS_PATH}")
    config_json = None
    existing = os.environ.get("OPENCODE_CONFIG_CONTENT")
    if existing:
        try:
            base = json.loads(existing)
            if not isinstance(base, dict):
                raise ValueError("OPENCODE_CONFIG_CONTENT is not a JSON object")
            if not isinstance(base.get("mcp"), dict):
                base["mcp"] = {}
            if not isinstance(base["mcp"].get("servers"), dict):
                base["mcp"]["servers"] = {}
            base["mcp"]["servers"]["computer"] = server_entry
            instructions = base.get("instructions")
            if isinstance(instructions, list):
                instructions = list(instructions)
            elif instructions:
                instructions = [instructions]
            else:
                instructions = []
            if str(INSTRUCTIONS_PATH) not in instructions:
                instructions.append(str(INSTRUCTIONS_PATH))
            base["instructions"] = instructions
            config_json = json.dumps(base, separators=(",", ":"), ensure_ascii=False)
        except Exception:
            write_warn("Could not merge OPENCODE_CONFIG_CONTENT; replacing it for this session.")
    if not config_json:
        config_json = json.dumps(
            {
                "$schema": "https://opencode.ai/config.json",
                "mcp": {"servers": {"computer": server_entry}},
                "instructions": [str(INSTRUCTIONS_PATH)],
            },
            separators=(",", ":"), ensure_ascii=False,
        )

    if opts["print_config"]:
        safe_config = config_json.replace(token, "<session-token>")
        sys.stdout.write(safe_config + "\n")
        return 0

    if read_only_mode:
        write_ok("Native computer use attached for this session in READ-ONLY mode.")
        write_step("Inspection only: explore/snapshot/tree/screenshots/reads/waits; actions are blocked.")
    else:
        write_ok("Native computer use attached for this session (X11/XWayland + screen/mouse/keyboard).")
    write_step("Agent guide: choose the best route; native GUI tools for visible GUI work.")
    write_step(f"Session token: {token[:8]}... (dies with this process)")
    write_step(f"Working folder: {run_directory_text}")
    write_step("No global config was modified. Ctrl+C / exit OpenCode to detach.")

    show_computer_use_warning(run_directory_text, read_only_mode)

    arguments = ["--standalone"]
    if directory:
        arguments.append(directory)
    arguments.extend(opencode_args)

    env = dict(os.environ)
    env["COMPUTER_USE_SESSION_TOKEN"] = token
    env["OPENCODE_CONFIG_CONTENT"] = config_json
    os.environ["COMPUTER_USE_SESSION_TOKEN"] = token
    os.environ["OPENCODE_CONFIG_CONTENT"] = config_json
    previous_config = existing

    exit_code = 1
    try:
        try:
            process = subprocess.Popen([opencode, *arguments], cwd=run_directory_text, env=env)
        except FileNotFoundError:
            fail(f"Could not start OpenCode: {opencode}")
        except OSError as exc:
            fail(f"Could not start OpenCode: {exc}")
        exit_code = int(process.wait() or 0)
    except KeyboardInterrupt:
        exit_code = 130
    finally:
        os.environ.pop("COMPUTER_USE_SESSION_TOKEN", None)
        if previous_config is None:
            os.environ.pop("OPENCODE_CONFIG_CONTENT", None)
        else:
            os.environ["OPENCODE_CONFIG_CONTENT"] = previous_config
        _write("")
        _write(f"  Computer use detached. OpenCode exited with code {exit_code}.", "cyan")
    return exit_code


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(130)
