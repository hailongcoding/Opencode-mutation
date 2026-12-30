#!/usr/bin/env python3
"""Linux self-test: proves the launcher runtime and MCP server are sane.

Offline checks (no DISPLAY needed):
  * every launcher/MCP Python script compiles
  * --self-check registers the 46 expected tools and nothing forbidden
  * the server refuses to start without a session token
  * a detached launcher lease blocks tool calls with DETACHED
  * read-only and paused policies block mutating tools
  * audit logging redacts typed text and rotates above 5 MB
  * per-app knowledge persists and clears under .runtime/knowledge
  * update_lib manifest/plan/apply/restore and launcher argument parsing
  * the self-contained recovery helper matches text fingerprints

Live checks (only when DISPLAY is set): start the MCP server over stdio and
verify runtime_status, screen_info, screenshot images, list_windows and the
pause policy against the real desktop. Nothing is left running.
"""

from __future__ import annotations

import asyncio
import base64
import importlib.util
import io
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
SERVER = HERE / "computer_use_mcp_linux.py"
LAUNCHER = HERE / "launcher_linux.py"
UPDATE_LIB = HERE / "update_lib_linux.py"
RECOVER = HERE / "launcher_recover_linux.py"

EXPECTED_TOOLS = {
    "screenshot", "screen_info", "click", "move", "probe", "drag", "drag_element",
    "scroll", "type_text", "press_keys", "key_down", "key_up", "hold_key",
    "mouse_button", "clipboard", "knowledge", "list_windows", "focus_window",
    "close_window", "launch", "wait", "ui_tree", "snapshot", "explore",
    "find_elements", "click_element", "invoke_element", "set_element_text",
    "read_element", "wait_for_window", "wait_for_element", "window_action",
    "runtime_status", "scroll_into_view", "get_element_state", "read_table",
    "select_element", "menu", "file_dialog", "find_text", "click_text",
    "highlight_element", "wait_for_idle", "wait_for_change", "pause",
    "release_all",
}
EXPECTED_TOOL_COUNT = 46
FORBIDDEN_TOOLS = {
    "git", "shell", "exec", "run_command", "powershell", "cmd", "terminal",
    "process", "registry", "service",
}

RESULTS: list[tuple[str, bool, str]] = []

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass


def record(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((name, ok, detail))
    mark = "ok" if ok else "!!"
    print(f"  [{mark}] {name}" + (f" - {detail}" if detail else ""), flush=True)


def load_server(audit_path: str, extra_env: dict[str, str] | None = None):
    """Import the Linux MCP server with a throwaway audit log."""
    keys = ("COMPUTER_USE_SESSION_TOKEN", "COMPUTER_USE_PARENT_PID",
            "COMPUTER_USE_READ_ONLY", "COMPUTER_USE_KNOWLEDGE_DIR")
    saved = {key: os.environ.get(key) for key in keys}
    os.environ["COMPUTER_USE_SESSION_TOKEN"] = "selftest"
    os.environ["COMPUTER_USE_PARENT_PID"] = str(os.getpid())
    os.environ.pop("COMPUTER_USE_READ_ONLY", None)
    os.environ.pop("COMPUTER_USE_KNOWLEDGE_DIR", None)
    for key, value in (extra_env or {}).items():
        os.environ[key] = value
    try:
        name = f"cu_linux_selftest_{uuid.uuid4().hex}"
        spec = importlib.util.spec_from_file_location(name, str(SERVER))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        module._AUDIT_PATH = audit_path
        return module
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def check_compile() -> None:
    failures = []
    targets = sorted(HERE.glob("*.py")) + [RECOVER]
    seen: set[Path] = set()
    for path in targets:
        if path in seen or not path.is_file():
            continue
        seen.add(path)
        try:
            with open(path, "rb") as handle:
                compile(handle.read(), str(path), "exec")
        except SyntaxError as exc:
            failures.append(f"{path.name}: {exc.msg} (line {exc.lineno})")
        except Exception as exc:  # noqa: BLE001
            failures.append(f"{path.name}: {exc}")
    record("Python scripts compile", not failures, "; ".join(failures))


def check_server_module(temp_dir: str) -> None:
    audit = os.path.join(temp_dir, "module-audit.log")
    module = load_server(audit)
    names = sorted(tool.name for tool in module.mcp._tool_manager.list_tools())
    expected = sorted(EXPECTED_TOOLS)
    record("MCP tool count is 46", len(names) == EXPECTED_TOOL_COUNT, f"got {len(names)}")
    record("MCP tool names match", names == expected,
           "missing/extra: " + ", ".join(sorted(set(expected) ^ set(names))) if names != expected else "")
    record("No shell/process tools exposed", not (set(names) & FORBIDDEN_TOOLS))
    empty_docs = [tool.name for tool in module.mcp._tool_manager.list_tools()
                  if not (tool.description or "").strip()]
    record("Every tool has a description", not empty_docs, ", ".join(empty_docs))
    instructions = module.INSTRUCTIONS
    required = ("list_windows", "explore", "read-only", "receipt", "XTEST",
                "find_text", "Ctrl+Alt+F12", "accuracy" if False else "accessibility tree")
    missing = [item for item in required if item.casefold() not in instructions.casefold()]
    record("Server instructions cover Linux backend", not missing, ", ".join(missing))
    # Mixed image/text results must use FastMCP's content conversion, not a
    # structured-output schema (which cannot serialize the Image helper).
    try:
        tool = module.mcp._tool_manager.get_tool("snapshot")
        converted = tool.fn_metadata.convert_result(
            [module.MCPImage(data=b"png", format="png"), "summary"]
        )
        kinds = [type(item).__name__ for item in converted]
        ok = tool.output_schema is None and kinds == ["ImageContent", "TextContent"]
        detail = f"schema={tool.output_schema is not None} kinds={kinds}"
    except Exception as exc:  # noqa: BLE001
        ok, detail = False, f"{type(exc).__name__}: {exc}"
    record("snapshot result serializes image + text", ok, detail)
    header = ("level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop"
              "\twidth\theight\tconf\ttext")
    tsv = "\n".join([
        header,
        "5\t1\t1\t1\t1\t1\t10\t10\t90\t20\t12\t[/SELFTEST",
        "5\t1\t1\t1\t1\t2\t105\t10\t60\t20\t91\tLINUX",
        "5\t1\t1\t1\t1\t3\t170\t10\t40\t20\t4\t132d4b",
        "4\t1\t1\t1\t1\t0\t10\t10\t200\t20\t-1\t",
    ])
    parsed = module._parse_ocr_tsv(tsv)
    record("Low-confidence OCR words stay searchable",
           len(parsed) == 1
           and parsed[0]["text"] == "[/SELFTEST LINUX 132d4b"
           and parsed[0]["confidence"] == 4.0,
           str(parsed)[:140])


def check_server_processes(temp_dir: str) -> None:
    env = dict(os.environ)
    env["COMPUTER_USE_SESSION_TOKEN"] = "selftest"
    env["COMPUTER_USE_PARENT_PID"] = str(os.getpid())
    env.pop("COMPUTER_USE_READ_ONLY", None)
    done = subprocess.run([sys.executable, str(SERVER), "--self-check"],
                          capture_output=True, text=True, timeout=30, env=env)
    output = (done.stdout or "") + (done.stderr or "")
    record("--self-check passes", done.returncode == 0 and f"self-check ok ({EXPECTED_TOOL_COUNT} tools)" in output,
           output.strip()[:120])
    env.pop("COMPUTER_USE_SESSION_TOKEN", None)
    without = subprocess.run([sys.executable, str(SERVER), "--self-check"],
                             capture_output=True, text=True, timeout=30, env=env)
    err = (without.stdout or "") + (without.stderr or "")
    record("Server refuses to start without token",
           without.returncode == 2 and "Computer-Use.sh" in err, err.strip().splitlines()[0] if err else "")

    # Detached lease: a launcher pid that has exited must stop tool calls.
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait(timeout=20)
    audit = os.path.join(temp_dir, "lease-audit.log")
    module = load_server(audit)
    saved = os.environ.get("COMPUTER_USE_PARENT_PID")
    os.environ["COMPUTER_USE_PARENT_PID"] = str(dead.pid)
    try:
        alive = module._process_alive(dead.pid)
        status = module.runtime_status()
        record("Dead launcher lease returns DETACHED", (not alive) and status.startswith("DETACHED"),
               status[:80])
    finally:
        if saved is None:
            os.environ.pop("COMPUTER_USE_PARENT_PID", None)
        else:
            os.environ["COMPUTER_USE_PARENT_PID"] = saved


def check_policies(temp_dir: str) -> None:
    audit = os.path.join(temp_dir, "policy-audit.log")
    ro = load_server(audit)
    os.environ["COMPUTER_USE_READ_ONLY"] = "1"
    try:
        blocked = [ro.click(1, 1), ro.key_down("shift"), ro.type_text("x"), ro.launch("true"),
                   ro.knowledge(action="append", app="selftest", note="x"),
                   ro.clipboard(action="set", text="x")]
        inspection_ok = (ro.pause("status").startswith("automation")
                         and ro.release_all().startswith("released"))
    finally:
        os.environ.pop("COMPUTER_USE_READ_ONLY", None)
    record("Read-only blocks mutating tools", all(text.startswith("BLOCKED:") for text in blocked),
           str(blocked[0])[:60])
    record("Read-only allows inspection helpers", inspection_ok, ro.release_all())

    audit2 = os.path.join(temp_dir, "paused-audit.log")
    module = load_server(audit2)
    module.pause("on")
    paused = module.click(1, 1)
    record("Pause blocks actions", paused.startswith("PAUSED:"), paused[:60])
    record("release_all allowed while paused", module.release_all().startswith("released"))
    resumed = module.pause("off")
    record("Pause can resume", resumed.startswith("automation running"), resumed)


def check_audit(temp_dir: str) -> None:
    path = os.path.join(temp_dir, "audit-rotation.log")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    original = 5 * 1024 * 1024 + 10
    with open(path, "wb") as handle:
        handle.write(b"x" * original)
    module = load_server(path)
    module._audit("rotation_probe", {}, "ok", 1)
    backup = path + ".1"
    new_size = os.path.getsize(path)
    backup_size = os.path.getsize(backup) if os.path.exists(backup) else -1
    record("Audit log rotates above 5 MB", new_size < 4096 and backup_size == original,
           f"new={new_size} backup={backup_size}")
    args = module._audit_args({"text": "topsecret-password", "x": 1})
    module._audit("type_text", args, "ok", 5)
    text = Path(path).read_text(encoding="utf-8")
    encrypted_record = json.loads(text.splitlines()[-1])
    record("Audit log redacts typed text",
           "topsecret-password" not in text and encrypted_record["args"]["text"] == "<18 chars>")


def check_knowledge(temp_dir: str) -> None:
    store = os.path.join(temp_dir, "knowledge")
    os.environ["COMPUTER_USE_KNOWLEDGE_DIR"] = store
    try:
        module = load_server(os.path.join(temp_dir, "knowledge-audit.log"))
        added = module.knowledge(action="append", app="firefox", note="Ctrl+D bookmarks")
        loaded = module._knowledge_load("firefox")
        read = module.knowledge(action="read", app="firefox")
        listed = module.knowledge(action="list")
        cleared = module.knowledge(action="clear", app="firefox")
        record("Knowledge notes persist per app",
               "saved note" in added and loaded and loaded["notes"][0]["text"] == "Ctrl+D bookmarks"
               and "Ctrl+D bookmarks" in read and "firefox" in listed and "cleared 1" in cleared,
               added[:60])
    finally:
        os.environ.pop("COMPUTER_USE_KNOWLEDGE_DIR", None)


def check_update_library(temp_dir: str) -> None:
    spec = importlib.util.spec_from_file_location("cu_update_lib_linux_selftest", str(UPDATE_LIB))
    ul = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ul)
    root = Path(temp_dir) / "upd-root"
    (root / "scripts").mkdir(parents=True)
    (root / "README.md").write_bytes(b"\xef\xbb\xbf# Title\r\nline\r\n")
    (root / "Computer-Use.sh").write_bytes(b"#!/usr/bin/env bash\r\necho hi\r\n")
    (root / "scripts" / "a.py").write_text("print('old')\n", encoding="utf-8")
    record("Text fingerprints include .sh and BOM/CRLF",
           ul.is_text_path("Computer-Use.sh") and ul.is_text_path("scripts/x.sh")
           and ul.normalize_bytes(b"\xef\xbb\xbfa\r\nb", "x.md") == b"a\nb")
    baseline = ul.new_manifest(str(root), "1.0.0", "example/repo",
                               ["README.md", "Computer-Use.sh", "scripts/a.py"])
    record("Manifest fingerprints tracked files", len(baseline["files"]) == 3,
           f"{len(baseline['files'])} files")
    same = ul.local_changes(str(root), baseline["files"])
    record("CRLF/BOM files compare equal to normalized manifest", same["total"] == 0, str(same))

    (root / "README.md").write_text("# Edited locally\n", encoding="utf-8")
    (root / "scripts" / "a.py").write_text("print('local edit')\n", encoding="utf-8")
    changed = ul.local_changes(str(root), baseline["files"])
    record("Local modification detected",
           changed["modified"] == ["README.md", "scripts/a.py"], str(changed))

    staged = Path(temp_dir) / "upd-staging"
    (staged / "scripts").mkdir(parents=True)
    (staged / "README.md").write_text("# Title v2\n", encoding="utf-8")
    (staged / "Computer-Use.sh").write_bytes(b"#!/usr/bin/env bash\necho hi v2\n")
    (staged / "scripts" / "a.py").write_text("print('new')\n", encoding="utf-8")
    (staged / "scripts" / "b.py").write_text("print('added')\n", encoding="utf-8")
    new_manifest = ul.new_manifest(str(staged), "2.0.0", "example/repo",
                                   ["README.md", "Computer-Use.sh", "scripts/a.py", "scripts/b.py"])
    plan = ul.update_plan(str(root), baseline["files"], new_manifest["files"])
    record("Update plan separates replace/conflict/add",
           [e["path"] for e in plan["replace"]] == ["Computer-Use.sh"]
           and [e["path"] for e in plan["conflict"]] == ["README.md", "scripts/a.py"]
           and [e["path"] for e in plan["add"]] == ["scripts/b.py"],
           {k: [e["path"] for e in v] for k, v in plan.items() if v})
    backup = ul.backup_local_changes(str(root), str(Path(temp_dir) / "upd-backup"), changed)
    backup_root = Path(backup["path"])
    record("Edited files backed up before apply",
           backup["files"] == ["README.md", "scripts/a.py"]
           and (backup_root / "README.md").read_text(encoding="utf-8") == "# Edited locally\n"
           and (backup_root / "scripts" / "a.py").read_text(encoding="utf-8") == "print('local edit')\n",
           backup["path"])
    applied = ul.apply_update_plan(plan, str(root), str(staged),
                                   str(Path(temp_dir) / "upd-backup" / "2.0.0"), "2.0.0")
    record("Apply reports no errors",
           not applied["errors"] and applied["replaced"] == 1 and applied["added"] == 1
           and applied["conflicts"] == 2, str(applied))
    record("Apply keeps local conflict and writes .new",
           (root / "README.md").read_text(encoding="utf-8") == "# Edited locally\n"
           and (root / "scripts" / "a.py").read_text(encoding="utf-8") == "print('local edit')\n"
           and (root / "README.md.new").read_text(encoding="utf-8") == "# Title v2\n"
           and (root / "scripts" / "a.py.new").read_text(encoding="utf-8") == "print('new')\n"
           and (root / "Computer-Use.sh").read_text(encoding="utf-8") == "#!/usr/bin/env bash\necho hi v2\n"
           and (root / "scripts" / "b.py").exists())
    restored = ul.restore_release_files(str(root), str(staged), new_manifest["files"],
                                        baseline["files"])
    record("Release restore replaces tracked files without errors",
           not restored["errors"] and restored["restored"] == 2 and restored["unchanged"] == 2
           and (root / "README.md").read_text(encoding="utf-8") == "# Title v2\n"
           and (root / "scripts" / "a.py").read_text(encoding="utf-8") == "print('new')\n"
           and (root / "scripts" / "b.py").exists(), str(restored))
    record("Version comparison is numeric-aware",
           ul.is_newer("1.10.0", "1.9.9") and not ul.is_newer("1.4.0", "1.4.0")
           and ul.format_version("v1.5.0") == "1.5.0")


def check_recover_helper(temp_dir: str) -> None:
    spec = importlib.util.spec_from_file_location("cu_recover_selftest", str(RECOVER))
    recover = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(recover)
    sample = Path(temp_dir) / "Computer-Use.sh"
    sample.write_bytes(b"\xef\xbb\xbf#!/usr/bin/env bash\r\necho hi\r\n")
    fp = recover.fingerprint(sample, "Computer-Use.sh")
    normal = recover.normalize_bytes(sample.read_bytes(), "Computer-Use.sh")
    expected = __import__("hashlib").sha256(normal).hexdigest()
    record("Recovery helper normalizes shell text fingerprints",
           fp and fp["sha256"] == expected and recover.is_text_path("Computer-Use.sh")
           and recover.read_manifest(RECOVER.parent.parent / "manifest.json") is not None
           if (RECOVER.parent.parent / "manifest.json").is_file() else bool(fp and fp["sha256"] == expected))


def check_launcher(temp_dir: str) -> None:
    spec = importlib.util.spec_from_file_location("cu_launcher_linux_selftest", str(LAUNCHER))
    launcher = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(launcher)
    opts = launcher.parse_arguments(
        ["--read-only", "--no-update", "--directory", "/tmp/project", "--prompt", "hi", "pair"],
        {"COMPUTER_USE_READ_ONLY": ""},
    )
    record("Launcher flags and passthrough parse",
           opts["read_only"] and opts["no_update"] and opts["directory"] == "/tmp/project"
           and opts["args"] == ["--prompt", "hi", "pair"], str(opts))
    opts_eq = launcher.parse_arguments(["--directory=/tmp/x", "run", "build"], {})
    record("--directory=PATH and subcommands pass through",
           opts_eq["directory"] == "/tmp/x" and opts_eq["args"] == ["run", "build"], str(opts_eq))
    missing = launcher.parse_arguments(["-Directory"], {})
    record("Missing -Directory value reports an error",
           missing["directory_error"] == "-Directory requires a folder path.", missing["directory_error"])
    env_ro = launcher.parse_arguments([], {"COMPUTER_USE_READ_ONLY": "true"})
    record("COMPUTER_USE_READ_ONLY env enables read-only", env_ro["read_only"])
    version_opt = launcher.parse_arguments(
        ["--opencode-version", "v2.3.2", "pair"], {"COMPUTER_USE_READ_ONLY": ""}
    )
    version_opt_eq = launcher.parse_arguments(
        ["--opencode-version=2.6.2"], {"COMPUTER_USE_READ_ONLY": ""}
    )
    version_opt_alias = launcher.parse_arguments(
        ["-OpenCodeVersion", "2.5.1"], {"COMPUTER_USE_READ_ONLY": ""}
    )
    version_opt_missing = launcher.parse_arguments(
        ["--opencode-version"], {"COMPUTER_USE_READ_ONLY": ""}
    )
    record("--opencode-version parses value/equals/aliases and keeps passthrough",
           version_opt["opencode_version"] == "v2.3.2"
           and version_opt["args"] == ["pair"]
           and version_opt_eq["opencode_version"] == "2.6.2"
           and version_opt_alias["opencode_version"] == "2.5.1"
           and version_opt_missing["opencode_version_error"]
           == "--opencode-version requires a version.",
           str((version_opt, version_opt_eq, version_opt_missing)))
    record("OpenCode version normalization accepts v-prefixed semver and rejects junk",
           launcher.normalize_opencode_version("v2.5.1") == "2.5.1"
           and launcher.normalize_opencode_version(" 2.6.2-rc.1+build ") == "2.6.2-rc.1+build"
           and launcher.normalize_opencode_version("2.5") is None
           and launcher.normalize_opencode_version("latest") is None)

    relay = Path(temp_dir) / "relay-root"
    relay.mkdir()
    (relay / "VERSION").write_text("9.9.9\n", encoding="utf-8")
    (relay / "manifest.json").write_text(
        json.dumps({"version": "1.2.3", "files": {"README.md": "abc"}}), encoding="utf-8")
    record("Release folder trusts manifest version over VERSION",
           launcher.launcher_version(relay, relay / "none.json", relay / "manifest.json") == "1.2.3")
    (relay / ".git").mkdir()
    record("Git checkout trusts VERSION",
           launcher.launcher_version(relay, relay / "none.json", relay / "manifest.json") == "9.9.9")
    skipped = launcher.update_release_folder(
        relay, relay / "installed.json", relay / "manifest.json", relay / "update",
        relay / "backup", no_update=True)
    record("NoUpdate skips the release update check", skipped["status"] == "skipped", str(skipped))
    check = launcher.test_server_selfcheck(Path(sys.executable), SERVER, timeout=30)
    record("Launcher preflight helper accepts the server", check["ok"], check["detail"][:80])

    record("OpenCode pin stays on v2.5.1 with visible free-tier reset times",
           launcher.OPENCODE_VERSION == "2.5.1", launcher.OPENCODE_VERSION)

    # OpenCode resolution: vendor -> pinned cache/download -> PATH fallback.
    saved_which = launcher.shutil.which
    saved_install = launcher.install_opencode
    saved_warn = launcher.write_warn
    warnings: list[str] = []
    launcher.write_warn = lambda message: warnings.append(str(message))
    saved_write = launcher._write
    output_lines: list[str] = []
    launcher._write = lambda text="", color=None: output_lines.append(str(text))

    def write_fake_opencode(path: Path, version: str | None) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        if version is None:
            path.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        else:
            path.write_text(f"#!/bin/sh\necho 'opencode v{version}'\n", encoding="utf-8")
        os.chmod(path, 0o755)

    try:
        res_root = Path(temp_dir) / "opencode-resolve"
        res_tools = res_root / "runtime-tools"
        res_path = res_root / "path-bin"
        vendor = res_root / "vendor" / "opencode" / "opencode"
        cached = res_tools / "opencode" / "opencode"
        path_bin = res_path / "opencode"
        res_path.mkdir(parents=True, exist_ok=True)
        write_fake_opencode(path_bin, "2.6.7")
        install_calls: list[Path] = []

        def install_fails(tools, version=None):
            install_calls.append(Path(tools))
            raise RuntimeError("simulated offline")

        def install_writes_pinned(tools, version=None):
            install_calls.append(Path(tools))
            target = Path(tools) / "opencode" / "opencode"
            write_fake_opencode(target, version or launcher.OPENCODE_VERSION)
            return str(target)

        launcher.install_opencode = install_writes_pinned
        launcher.shutil.which = (
            lambda name: str(path_bin) if name == "opencode" else saved_which(name)
        )

        write_fake_opencode(vendor, "9.9.9")
        write_fake_opencode(cached, launcher.OPENCODE_VERSION)
        vendor_result = launcher.resolve_opencode(res_root, res_tools)
        record("OpenCode resolution prefers vendor over pinned cache",
               vendor_result == str(vendor) and not install_calls, vendor_result)

        vendor.unlink()
        cached_result = launcher.resolve_opencode(res_root, res_tools)
        record("OpenCode pinned cache wins over PATH without downloading",
               cached_result == str(cached) and not install_calls, cached_result)

        write_fake_opencode(cached, "2.3.2")
        install_calls.clear()
        upgraded = launcher.resolve_opencode(res_root, res_tools)
        record("Stale OpenCode cache is replaced by the pinned download over PATH",
               upgraded == str(cached) and len(install_calls) == 1
               and launcher._opencode_version(cached) == launcher.OPENCODE_VERSION,
               upgraded)

        write_fake_opencode(cached, "2.3.2")
        launcher.install_opencode = install_fails
        install_calls.clear()
        warnings.clear()
        cached_fallback = launcher.resolve_opencode(res_root, res_tools)
        record("Failed pinned download falls back to cached OpenCode before PATH",
               cached_fallback == str(cached)
               and any("Using cached OpenCode v2.3.2" in item for item in warnings),
               cached_fallback)

        cached.unlink()
        warnings.clear()
        path_fallback = launcher.resolve_opencode(res_root, res_tools)
        record("Failed pinned download without cache falls back to PATH",
               path_fallback == str(path_bin)
               and any("PATH opencode (2.6.7)" in item for item in warnings),
               path_fallback)

        launcher.shutil.which = lambda name: None
        try:
            launcher.resolve_opencode(res_root, res_tools)
            no_opencode_failed = False
        except SystemExit as exc:
            no_opencode_failed = exc.code == 1
        record("Missing OpenCode and failed download report a launcher error",
               no_opencode_failed)

        # ---- First-run choice, persistence, recommendation prompts -----------
        available_versions = {"2.5.1", "2.3.2", "2.5.2", "2.6.2"}
        version_installs: list[tuple[Path, str | None]] = []

        def install_version(tools, version=None):
            normalized = (
                launcher.normalize_opencode_version(version)
                if version else launcher.OPENCODE_VERSION
            )
            version_installs.append((Path(tools), normalized))
            if normalized not in available_versions:
                raise RuntimeError(f"simulated unavailable release v{normalized}")
            target = Path(tools) / "opencode" / "opencode"
            write_fake_opencode(target, normalized)
            return str(target)

        launcher.install_opencode = install_version

        def make_ask(*values):
            items = list(values)
            prompts: list[str] = []

            def ask(prompt_text):
                prompts.append(str(prompt_text))
                if not items:
                    raise AssertionError(f"unexpected prompt: {prompt_text}")
                return items.pop(0)

            return ask, prompts, items

        def reject_ask(prompt_text):
            raise AssertionError(f"unexpected prompt: {prompt_text}")

        def read_choice(tools):
            return json.loads((Path(tools) / "opencode-choice.json").read_text(encoding="utf-8"))

        # Recommended (default Enter) selection on first run.
        tools_recommended = res_root / "choice-recommended"
        launcher.shutil.which = lambda name: None
        warnings.clear()
        output_lines.clear()
        ask, prompts, left = make_ask("")
        binary_recommended = launcher.resolve_opencode_for_launch(
            res_root, tools_recommended, interactive=True, ask=ask
        )
        state_recommended = read_choice(tools_recommended)
        output_text = "\n".join(output_lines)
        record("First-run menu offers recommended, tested older, and custom choices",
               "OpenCode setup (first run)" in output_text
               and "Recommended - v2.5.1" in output_text
               and "Tested older - v2.3.2" in output_text
               and "Enter a specific version" in output_text
               and "Use OpenCode on PATH" not in output_text
               and not left,
               output_text[:240])
        record("First-run default selects and remembers the recommended version",
               binary_recommended == str(tools_recommended / "opencode" / "opencode")
               and launcher._opencode_version(binary_recommended) == "2.5.1"
               and state_recommended["version"] == "2.5.1"
               and state_recommended["source"] == "version"
               and state_recommended["seenRecommended"] == "2.5.1"
               and state_recommended["history"][-1]["action"] == "select"
               and state_recommended["history"][-1]["to"] == "2.5.1",
               str(state_recommended))

        # Tested older version choice.
        tools_older = res_root / "choice-older"
        ask, prompts, left = make_ask("2")
        binary_older = launcher.resolve_opencode_for_launch(
            res_root, tools_older, interactive=True, ask=ask
        )
        state_older = read_choice(tools_older)
        record("First-run menu can pick a tested older version",
               launcher._opencode_version(binary_older) == "2.3.2"
               and state_older["version"] == "2.3.2"
               and state_older["source"] == "version",
               str(state_older))

        # PATH option appears only when opencode is on PATH and is persisted.
        tools_path = res_root / "choice-path"
        launcher.shutil.which = (
            lambda name: str(path_bin) if name == "opencode" else saved_which(name)
        )
        warnings.clear()
        output_lines.clear()
        ask, prompts, left = make_ask("3")
        before_path_installs = len(version_installs)
        binary_path = launcher.resolve_opencode_for_launch(
            res_root, tools_path, interactive=True, ask=ask
        )
        state_path = read_choice(tools_path)
        output_text = "\n".join(output_lines)
        record("First-run menu detects PATH opencode and remembers it",
               "Use OpenCode on PATH - v2.6.7" in output_text
               and str(path_bin) in output_text
               and binary_path == str(path_bin)
               and len(version_installs) == before_path_installs
               and state_path["source"] == "path"
               and state_path["path"] == str(path_bin)
               and state_path["version"] == "2.6.7"
               and state_path["history"][-1]["source"] == "path",
               str(state_path))
        history_path_before = len(state_path["history"])
        binary_path_again = launcher.resolve_opencode_for_launch(
            res_root, tools_path, interactive=True, ask=reject_ask
        )
        record("Saved PATH choice is reused without prompting or reinstalling",
               binary_path_again == str(path_bin)
               and len(version_installs) == before_path_installs
               and len(read_choice(tools_path)["history"]) == history_path_before,
               binary_path_again)

        # Invalid menu input re-asks instead of aborting.
        launcher.shutil.which = lambda name: None
        tools_retry = res_root / "choice-retry"
        warnings.clear()
        ask, prompts, left = make_ask("99", "0", "1")
        binary_retry = launcher.resolve_opencode_for_launch(
            res_root, tools_retry, interactive=True, ask=ask
        )
        record("Invalid first-run menu choice warns and re-asks",
               launcher._opencode_version(binary_retry) == "2.5.1"
               and any("Invalid choice '99'" in item for item in warnings)
               and any("Invalid choice '0'" in item for item in warnings)
               and len(prompts) == 3 and not left,
               " | ".join(warnings))

        # Custom input: invalid format, unavailable release, then a valid one.
        tools_custom = res_root / "choice-custom"
        warnings.clear()
        output_lines.clear()
        ask, prompts, left = make_ask("3", "banana", "2.5", "9.9.8", "v2.6.2")
        binary_custom = launcher.resolve_opencode_for_launch(
            res_root, tools_custom, interactive=True, ask=ask
        )
        state_custom = read_choice(tools_custom)
        output_text = "\n".join(output_lines)
        record("Custom version rejects bad format and unavailable releases, then retries",
               launcher._opencode_version(binary_custom) == "2.6.2"
               and state_custom["version"] == "2.6.2"
               and state_custom["source"] == "version"
               and state_custom["history"][-1]["to"] == "2.6.2"
               and any("'banana' is not a valid version" in item for item in warnings)
               and any("'2.5' is not a valid version" in item for item in warnings)
               and any("Could not install OpenCode v9.9.8" in item for item in warnings)
               and any("simulated unavailable release v9.9.8" in item for item in warnings)
               and "not in this launcher's tested list" in output_text
               and not left,
               " | ".join(warnings))
        custom_history_before = len(state_custom["history"])
        custom_installs_before = len(version_installs)
        binary_custom_again = launcher.resolve_opencode_for_launch(
            res_root, tools_custom, interactive=True, ask=reject_ask
        )
        binary_custom_silent = launcher.resolve_opencode_for_launch(
            res_root, tools_custom, interactive=False, ask=reject_ask
        )
        record("Saved custom version is reused on later launches without prompting",
               binary_custom_again == binary_custom
               and binary_custom_silent == binary_custom
               and launcher._opencode_version(binary_custom_again) == "2.6.2"
               and len(version_installs) == custom_installs_before
               and len(read_choice(tools_custom)["history"]) == custom_history_before,
               binary_custom_again)

        # Blank custom input returns to the menu.
        tools_blank = res_root / "choice-blank"
        ask, prompts, left = make_ask("3", "", "1")
        binary_blank = launcher.resolve_opencode_for_launch(
            res_root, tools_blank, interactive=True, ask=ask
        )
        record("Blank custom version returns to the first-run menu",
               launcher._opencode_version(binary_blank) == "2.5.1"
               and read_choice(tools_blank)["version"] == "2.5.1"
               and any("Version (blank to go back)" in item for item in prompts)
               and not left,
               str(read_choice(tools_blank)))

        # Explicit --opencode-version switches and records history.
        warnings.clear()
        output_lines.clear()
        binary_switch = launcher.resolve_opencode_for_launch(
            res_root, tools_custom, interactive=True,
            requested_version="v2.3.2", ask=reject_ask,
        )
        state_switch = read_choice(tools_custom)
        record("Explicit --opencode-version switches, saves, and appends history",
               launcher._opencode_version(binary_switch) == "2.3.2"
               and state_switch["version"] == "2.3.2"
               and state_switch["seenRecommended"] == "2.5.1"
               and len(state_switch["history"]) == custom_history_before + 1
               and state_switch["history"][-1]["action"] == "switch"
               and state_switch["history"][-1]["from"] == "2.6.2"
               and state_switch["history"][-1]["to"] == "2.3.2",
               str(state_switch["history"][-1]))
        invalid_switch_failed = False
        try:
            launcher.resolve_opencode_for_launch(
                res_root, tools_custom, interactive=True,
                requested_version="latest", ask=reject_ask,
            )
        except SystemExit as exc:
            invalid_switch_failed = exc.code == 1
        unavailable_switch_failed = False
        try:
            launcher.resolve_opencode_for_launch(
                res_root, tools_custom, interactive=True,
                requested_version="9.9.7", ask=reject_ask,
            )
        except SystemExit as exc:
            unavailable_switch_failed = exc.code == 1
        state_after_bad_switches = read_choice(tools_custom)
        record("Invalid or unavailable explicit version fails without changing the saved choice",
               invalid_switch_failed and unavailable_switch_failed
               and state_after_bad_switches["version"] == "2.3.2"
               and len(state_after_bad_switches["history"]) == custom_history_before + 1,
               str(state_after_bad_switches["version"]))

        # Non-interactive first run does not prompt or write preference state.
        tools_silent = res_root / "choice-silent"
        binary_silent = launcher.resolve_opencode_for_launch(
            res_root, tools_silent, interactive=False, ask=reject_ask
        )
        record("Non-interactive first run skips the chooser and writes no preference",
               launcher._opencode_version(binary_silent) == "2.5.1"
               and not (tools_silent / "opencode-choice.json").exists(),
               binary_silent)
        saved_no_prompt = os.environ.get("COMPUTER_USE_NO_OPENCODE_PROMPT")
        os.environ["COMPUTER_USE_NO_OPENCODE_PROMPT"] = "1"
        try:
            tools_no_prompt = res_root / "choice-no-prompt"
            binary_no_prompt = launcher.resolve_opencode_for_launch(
                res_root, tools_no_prompt, interactive=True, ask=reject_ask
            )
            record("COMPUTER_USE_NO_OPENCODE_PROMPT suppresses the chooser",
                   launcher._opencode_version(binary_no_prompt) == "2.5.1"
                   and not (tools_no_prompt / "opencode-choice.json").exists(),
                   binary_no_prompt)
        finally:
            if saved_no_prompt is None:
                os.environ.pop("COMPUTER_USE_NO_OPENCODE_PROMPT", None)
            else:
                os.environ["COMPUTER_USE_NO_OPENCODE_PROMPT"] = saved_no_prompt

        # Recommendation change: decline is remembered for that version only.
        def seed_old_choice(tools, version="2.3.2", seen="2.4.0"):
            state = launcher._new_opencode_preference(version, "version", action="select")
            state["history"][-1]["recommended"] = seen
            state["seenRecommended"] = seen
            launcher.save_opencode_preference(tools, state)
            write_fake_opencode(Path(tools) / "opencode" / "opencode", version)
            return state

        tools_decline = res_root / "choice-decline"
        seed_old_choice(tools_decline)
        warnings.clear()
        output_lines.clear()
        ask, prompts, left = make_ask("n")
        binary_declined = launcher.resolve_opencode_for_launch(
            res_root, tools_decline, interactive=True, ask=ask
        )
        state_declined = read_choice(tools_decline)
        output_text = "\n".join(output_lines)
        record("Changed recommendation prompts once and remembers a decline",
               launcher._opencode_version(binary_declined) == "2.3.2"
               and "OpenCode recommendation changed" in output_text
               and any("Switch to v2.5.1? [y/N]" in item for item in prompts)
               and state_declined["version"] == "2.3.2"
               and state_declined["seenRecommended"] == "2.5.1"
               and "2.5.1" in state_declined["declinedRecommended"]
               and state_declined["history"][-1]["action"] == "decline"
               and state_declined["history"][-1]["from"] == "2.3.2"
               and state_declined["history"][-1]["to"] == "2.3.2",
               str(state_declined))
        declined_history_len = len(state_declined["history"])
        binary_declined_again = launcher.resolve_opencode_for_launch(
            res_root, tools_decline, interactive=True, ask=reject_ask
        )
        record("Declined recommendation is not asked again on later launches",
               launcher._opencode_version(binary_declined_again) == "2.3.2"
               and len(read_choice(tools_decline)["history"]) == declined_history_len,
               binary_declined_again)

        # Accepting the recommendation switches and saves history.
        tools_accept = res_root / "choice-accept"
        seed_old_choice(tools_accept)
        warnings.clear()
        ask, prompts, left = make_ask("y")
        binary_accepted = launcher.resolve_opencode_for_launch(
            res_root, tools_accept, interactive=True, ask=ask
        )
        state_accepted = read_choice(tools_accept)
        record("Accepting a changed recommendation installs and remembers the new version",
               launcher._opencode_version(binary_accepted) == "2.5.1"
               and state_accepted["version"] == "2.5.1"
               and state_accepted["source"] == "version"
               and state_accepted["seenRecommended"] == "2.5.1"
               and state_accepted["history"][-1]["action"] == "switch"
               and state_accepted["history"][-1]["from"] == "2.3.2"
               and state_accepted["history"][-1]["to"] == "2.5.1",
               str(state_accepted))

        # Failed install of the recommendation keeps current choice and asks later.
        tools_rec_fail = res_root / "choice-rec-fail"
        seed_old_choice(tools_rec_fail)
        warnings.clear()
        available_versions.discard("2.5.1")
        try:
            ask, prompts, left = make_ask("y")
            binary_rec_failed = launcher.resolve_opencode_for_launch(
                res_root, tools_rec_fail, interactive=True, ask=ask
            )
            state_rec_failed = read_choice(tools_rec_fail)
            failed_ok = (
                launcher._opencode_version(binary_rec_failed) == "2.3.2"
                and state_rec_failed["version"] == "2.3.2"
                and state_rec_failed["seenRecommended"] == "2.4.0"
                and len(state_rec_failed["history"]) == 1
                and any("Could not install recommended OpenCode v2.5.1" in item
                        for item in warnings)
            )
            warnings.clear()
            ask, prompts, left = make_ask("n")
            binary_rec_failed_retry = launcher.resolve_opencode_for_launch(
                res_root, tools_rec_fail, interactive=True, ask=ask
            )
            state_rec_failed_retry = read_choice(tools_rec_fail)
            record("Failed recommendation install keeps the choice and asks again later",
                   failed_ok
                   and launcher._opencode_version(binary_rec_failed_retry) == "2.3.2"
                   and "2.5.1" in state_rec_failed_retry["declinedRecommended"],
                   " | ".join(warnings))
        finally:
            available_versions.add("2.5.1")

        # A later recommendation change prompts again after an earlier decline.
        tools_new_rec = res_root / "choice-new-rec"
        seed_old_choice(tools_new_rec, seen="2.5.1")
        old_state = read_choice(tools_new_rec)
        old_state["declinedRecommended"] = ["2.5.1"]
        launcher.save_opencode_preference(tools_new_rec, old_state)
        saved_version = launcher.OPENCODE_VERSION
        launcher.OPENCODE_VERSION = "2.5.2"
        try:
            ask, prompts, left = make_ask("y")
            binary_new_rec = launcher.resolve_opencode_for_launch(
                res_root, tools_new_rec, interactive=True, ask=ask
            )
            state_new_rec = read_choice(tools_new_rec)
            record("A newer recommendation prompts again despite an older decline",
                   launcher._opencode_version(binary_new_rec) == "2.5.2"
                   and state_new_rec["version"] == "2.5.2"
                   and state_new_rec["seenRecommended"] == "2.5.2"
                   and "2.5.1" in state_new_rec["declinedRecommended"]
                   and any("Switch to v2.5.2? [y/N]" in item for item in prompts),
                   str(state_new_rec))
        finally:
            launcher.OPENCODE_VERSION = saved_version

        # vendor/ stays highest priority and is never modified.
        tools_vendor = res_root / "choice-vendor"
        seed_old_choice(tools_vendor, version="2.6.2")
        state_vendor_before = (tools_vendor / "opencode-choice.json").read_text(encoding="utf-8")
        write_fake_opencode(vendor, "9.9.9")
        warnings.clear()
        binary_vendor = launcher.resolve_opencode_for_launch(
            res_root, tools_vendor, interactive=True,
            requested_version="2.3.2", ask=reject_ask,
        )
        record("vendor/ OpenCode wins over saved choice and explicit version without prompt",
               binary_vendor == str(vendor)
               and (tools_vendor / "opencode-choice.json").read_text(encoding="utf-8")
               == state_vendor_before
               and any("using the vendor copy" in item for item in warnings),
               binary_vendor)
        vendor.unlink()

        # Corrupt preference is ignored with a warning and repaired by the chooser.
        tools_corrupt = res_root / "choice-corrupt"
        tools_corrupt.mkdir(parents=True, exist_ok=True)
        (tools_corrupt / "opencode-choice.json").write_text("{not json", encoding="utf-8")
        warnings.clear()
        ask, prompts, left = make_ask("1")
        binary_corrupt = launcher.resolve_opencode_for_launch(
            res_root, tools_corrupt, interactive=True, ask=ask
        )
        state_corrupt = read_choice(tools_corrupt)
        record("Corrupt preference warns, resets, and is repaired by the chooser",
               launcher._opencode_version(binary_corrupt) == "2.5.1"
               and state_corrupt["version"] == "2.5.1"
               and any("Could not read OpenCode preference" in item for item in warnings),
               " | ".join(warnings))

        # Status shows recommendation, saved choice, and history.
        saved_root = launcher.ROOT
        saved_tools = launcher.TOOLS
        try:
            launcher.ROOT = res_root
            launcher.TOOLS = tools_custom
            output_lines.clear()
            launcher.show_opencode_status()
            status_text = "\n".join(output_lines)
            record("Status prints OpenCode recommendation, saved choice, and history",
                   "OpenCode recommended: v2.5.1" in status_text
                   and "OpenCode tested: v2.5.1" in status_text
                   and "v2.3.2" in status_text
                   and "OpenCode choice: v2.3.2" in status_text
                   and "OpenCode history" in status_text
                   and "v2.6.2 -> v2.3.2" in status_text,
                   status_text[:240])
            launcher.TOOLS = tools_decline
            output_lines.clear()
            launcher.show_opencode_status()
            declined_status = "\n".join(output_lines)
            record("Status shows a declined recommendation without asking again",
                   "OpenCode choice: v2.3.2" in declined_status
                   and "New recommended OpenCode" not in declined_status
                   and "decline  v2.3.2 -> v2.3.2" in declined_status,
                   declined_status[:240])
        finally:
            launcher.ROOT = saved_root
            launcher.TOOLS = saved_tools
    finally:
        launcher.install_opencode = saved_install
        launcher.shutil.which = saved_which
        launcher.write_warn = saved_warn
        launcher._write = saved_write


def _load_helper(name: str):
    spec = importlib.util.spec_from_file_location(
        f"cu_{name}_selftest", str(HERE / f"{name}.py")
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def check_native_helpers(temp_dir: str) -> None:
    wl = _load_helper("wayland_linux")
    atspi = _load_helper("atspi_linux")
    saved_no_atspi = os.environ.get("COMPUTER_USE_NO_ATSPI")
    saved_bus = os.environ.get("DBUS_SESSION_BUS_ADDRESS")
    saved_which = wl.which
    try:
        wl.which = lambda name: None
        status = wl.status()
        try:
            wl.validate_keys(["ctrl", "a"])
            keyboard_code = ""
        except wl.WaylandError as exc:
            keyboard_code = exc.code
        record("Wayland helper reports structured keyboard refusal",
               isinstance(status, dict) and "compositor" in status and "tools" in status
               and keyboard_code == "wayland_keyboard_unavailable", keyboard_code)

        wl.which = lambda name: "/usr/bin/ydotool" if name == "ydotool" else None
        wl.validate_keys(["ctrl", "a"])
        try:
            wl.validate_keys(["definitely-not-a-key"])
            bad_code = ""
        except wl.WaylandError as exc:
            bad_code = exc.code
        record("Wayland validates key names before typing",
               bad_code == "unsupported_key", bad_code)

        wl.which = lambda name: "/usr/bin/dotool" if name == "dotool" else None
        dotool_holds = wl.pointer_hold_supported()
        wl.which = lambda name: "/usr/bin/ydotool" if name == "ydotool" else None
        ydotool_holds = wl.pointer_hold_supported()
        record("Wayland hold support is tool-aware",
               dotool_holds and not ydotool_holds,
               f"dotool={dotool_holds} ydotool={ydotool_holds}")

        ok_min, min_msg = wl.window_action("1", "sway", "minimize")
        ok_move, move_msg = wl.window_action("1", "sway", "move")
        record("Wayland window adapters refuse unsupported actions",
               (not ok_min) and "not exposed" in min_msg
               and (not ok_move) and "needs x and y" in move_msg,
               min_msg[:70])

        os.environ.pop("COMPUTER_USE_NO_ATSPI", None)
        ids_ok = (atspi.re_id("e12") and not atspi.re_id("ok")
                  and not atspi.re_id("e") and not atspi.re_id("E3"))
        os.environ["COMPUTER_USE_NO_ATSPI"] = "1"
        disabled = atspi.disabled_by_env()
        os.environ.pop("COMPUTER_USE_NO_ATSPI", None)
        os.environ.pop("DBUS_SESSION_BUS_ADDRESS", None)
        atspi.reset_connection()
        ok_avail, detail = atspi.available()
        obs = atspi.observe("", 0, max_items=5, timeout=0.3)
        record("AT-SPI reports unavailability without raising",
               ids_ok and disabled and ok_avail is False and bool(detail)
               and obs.ok is False and obs.degraded.startswith("atspi_unavailable"),
               f"{detail[:60]} | {obs.degraded[:60]}")
        sample = atspi.Element(
            bus=":1.1", path="/org/a11y/atspi/accessible/1", role="push button",
            name="OK", states=frozenset({"showing", "enabled"}), actions=("Click",),
            bounds=(10, 20, 80, 30), interfaces=frozenset({"Action", "Component"}), index=1,
        )
        line = sample.line()
        record("AT-SPI element line renders id/role/state/actions",
               "[e1]" in line and "push button" in line and "state=showing,enabled" in line
               and "actions=Click" in line and sample.id == "e1"
               and sample.showing and sample.enabled, line[:110])
    finally:
        wl.which = saved_which
        if saved_no_atspi is None:
            os.environ.pop("COMPUTER_USE_NO_ATSPI", None)
        else:
            os.environ["COMPUTER_USE_NO_ATSPI"] = saved_no_atspi
        if saved_bus is None:
            os.environ.pop("DBUS_SESSION_BUS_ADDRESS", None)
        else:
            os.environ["DBUS_SESSION_BUS_ADDRESS"] = saved_bus


def check_structured_refusals(temp_dir: str) -> None:
    audit = os.path.join(temp_dir, "native-audit.log")
    env_keys = ("COMPUTER_USE_NO_ATSPI", "WAYLAND_DISPLAY", "XDG_SESSION_TYPE",
                "COMPUTER_USE_WAYLAND_INPUT", "DISPLAY", "DBUS_SESSION_BUS_ADDRESS")
    saved = {key: os.environ.get(key) for key in env_keys}
    try:
        for key in ("WAYLAND_DISPLAY", "XDG_SESSION_TYPE", "COMPUTER_USE_WAYLAND_INPUT",
                    "DISPLAY", "COMPUTER_USE_NO_ATSPI"):
            os.environ.pop(key, None)
        os.environ.pop("DBUS_SESSION_BUS_ADDRESS", None)
        module = load_server(audit)

        doctor = module._doctor()
        doctor_keys = {"version", "python", "platform", "backend", "input", "x11",
                       "wayland", "atspi", "hold", "read_only", "paused"}
        record("Doctor report covers native backends",
               doctor_keys <= set(doctor) and isinstance(doctor.get("atspi"), dict)
               and isinstance(doctor.get("wayland"), dict),
               ", ".join(sorted(set(doctor))))

        env = {key: value for key, value in os.environ.items()
               if key not in {"COMPUTER_USE_SESSION_TOKEN", "COMPUTER_USE_PARENT_PID"}}
        done = subprocess.run([sys.executable, str(SERVER), "--doctor"],
                              capture_output=True, text=True, timeout=40, env=env)
        try:
            parsed = json.loads(done.stdout)
        except Exception:
            parsed = {}
        record("--doctor prints JSON without a session token",
               done.returncode == 0
               and parsed.get("backend") in {"x11", "xwayland", "wayland-native"}
               and isinstance(parsed.get("atspi"), dict) and "hold" in parsed
               and "jeepney" in parsed.get("atspi", {}),
               (done.stdout or done.stderr)[:80].replace("\n", " "))

        status_text = module.runtime_status()
        try:
            status = json.loads(status_text)
        except Exception:
            status = {}
        health = status.get("health") if isinstance(status.get("health"), dict) else {}
        record("runtime_status includes backend, hold and doctor",
               status.get("session_token") == "active" and "backend" in status
               and isinstance(status.get("hold"), dict)
               and isinstance(status.get("doctor"), dict)
               and "atspi" in health and "wayland" in health,
               status_text[:70].replace("\n", " "))

        os.environ["COMPUTER_USE_NO_ATSPI"] = "1"
        refused = module.click_element("e1")
        tree_text = module.ui_tree()
        os.environ.pop("COMPUTER_USE_NO_ATSPI", None)
        record("Disabled AT-SPI returns REFUSED[atspi_unavailable]",
               refused.startswith("REFUSED[atspi_unavailable]")
               and tree_text.startswith("ui_tree: accessibility unavailable"),
               f"{refused[:64]} | {tree_text[:44]}")

        module._A11Y_CACHE["obs"] = None
        stale = module.invoke_element("e5")
        record("eN target without observation returns REFUSED[stale_target]",
               stale.startswith("REFUSED[stale_target]"), stale[:90])

        if module._wayland is not None:
            saved_which = module._wayland.which
            try:
                module._wayland.which = lambda name: None
                os.environ["WAYLAND_DISPLAY"] = "wayland-test-0"
                os.environ["XDG_SESSION_TYPE"] = "wayland"
                os.environ["COMPUTER_USE_WAYLAND_INPUT"] = "1"
                module._INPUT_BACKEND = None
                no_kb = module.press_keys("ctrl+a", verify=False)
                record("Native Wayland without helpers returns REFUSED[wayland_keyboard_unavailable]",
                       no_kb.startswith("REFUSED[wayland_keyboard_unavailable]"), no_kb[:90])
                module._wayland.which = (
                    lambda name: "/usr/bin/ydotool" if name == "ydotool" else None
                )
                no_hold = module.mouse_button("down", "left")
                try:
                    module._wayland.scroll(1)
                    scroll_code = ""
                except module._wayland.WaylandError as exc:
                    scroll_code = exc.code
                record("Wayland hold/scroll without dotool return structured refusals",
                       no_hold.startswith("REFUSED[wayland_hold_unavailable]")
                       and scroll_code == "wayland_scroll_unavailable",
                       f"{no_hold[:64]} | {scroll_code}")
            finally:
                module._wayland.which = saved_which
                module._INPUT_BACKEND = None
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def check_bounded_holds(temp_dir: str) -> None:
    audit = os.path.join(temp_dir, "hold-audit.log")
    keys = ("COMPUTER_USE_HOLD_SECONDS", "COMPUTER_USE_HOLD_MAX_SECONDS")
    saved = {key: os.environ.get(key) for key in keys}
    os.environ["COMPUTER_USE_HOLD_SECONDS"] = "0.5"
    os.environ["COMPUTER_USE_HOLD_MAX_SECONDS"] = "1.2"
    try:
        module = load_server(audit)
        released: list[str] = []
        events: list[str] = []
        module._key_up_name = lambda name: released.append(name)
        module._log_event = lambda message: events.append(message)
        module._HELD_KEYS.append("shift")
        module._arm_hold()
        first = module._hold_state()
        time.sleep(0.3)
        module._arm_hold()
        time.sleep(0.3)
        module._arm_hold()
        time.sleep(0.3)
        module._arm_hold()
        capped = module._hold_state()
        deadline = time.monotonic() + 2.5
        while time.monotonic() < deadline and (module._HELD_KEYS or module._hold_state()["active"]):
            time.sleep(0.05)
        after = module._hold_state()
        record("Bounded hold auto-releases held input at its deadline",
               first["active"] and 0 < first["expires_in_ms"] <= 500
               and capped["active"] and 0 < capped["expires_in_ms"] <= 420
               and not after["active"] and not module._HELD_KEYS
               and released == ["shift"]
               and any("auto-released" in event for event in events),
               f"first={first['expires_in_ms']}ms capped={capped['expires_in_ms']}ms "
               f"after_active={after['active']} released={released} events={len(events)}")
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


async def check_live() -> None:
    """Exercise the MCP server against a real X11 desktop when DISPLAY is set."""
    if not (os.environ.get("DISPLAY") or "").strip():
        print("  [--] Live desktop checks skipped (DISPLAY is not set).", flush=True)
        return
    from PIL import Image
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    tag = uuid.uuid4().hex[:6]
    work_dir = tempfile.mkdtemp(prefix="cu-live-selftest-")
    cleanup_pids: set[int] = set()
    delayed = None
    msg_title = f"selftest-{tag}-msg"
    xterm_title = f"selftest-{tag}-xterm"
    result_prefix = f"selftest-{tag}-result-"
    change_title = f"selftest-{tag}-change"
    probe_script = os.path.join(work_dir, "probe.sh")
    with open(probe_script, "w", encoding="utf-8") as handle:
        handle.write(
            "#!/bin/sh\n"
            "printf 'SELFTEST_READY\\n'\n"
            "stty -echo\n"
            "IFS= read -r line\n"
            "printf 'TYPED %s\\n' \"$line\"\n"
            f"xmessage -title \"{result_prefix}$line\" -buttons CLOSEIT:0 -center "
            "-fn 10x20 -bg white -fg black \"RESULT $line\" &\n"
            "sleep 60\n"
        )
    os.chmod(probe_script, 0o755)

    def image_size(content) -> tuple[int, int] | None:
        image = next((b for b in content if type(b).__name__ == "ImageContent"), None)
        if image is None:
            return None
        return Image.open(io.BytesIO(base64.b64decode(image.data))).size

    def parse_pid(text: str) -> int:
        match = re.search(r"^pid: (\d+)$", text, re.M)
        return int(match.group(1)) if match else 0

    def parse_rect(text: str) -> tuple[int, int, int, int] | None:
        match = re.search(r"\(\s*(-?\d+)\s*,\s*(-?\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*\)", text)
        if not match:
            return None
        return tuple(int(v) for v in match.groups())  # type: ignore[return-value]

    env = dict(os.environ)
    env["COMPUTER_USE_SESSION_TOKEN"] = "selftest-live"
    env["COMPUTER_USE_PARENT_PID"] = str(os.getpid())
    env.pop("COMPUTER_USE_READ_ONLY", None)
    params = StdioServerParameters(command=sys.executable, args=[str(SERVER)], env=env)

    try:
        async with stdio_client(params) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream) as session:
                await asyncio.wait_for(session.initialize(), timeout=30)

                async def call(tool: str, args: dict | None = None, timeout: float = 40) -> tuple[str, list]:
                    reply = await asyncio.wait_for(session.call_tool(tool, args or {}), timeout=timeout)
                    text = " ".join(getattr(block, "text", "") for block in reply.content
                                    if hasattr(block, "text"))
                    return text, list(reply.content)

                saved_clipboard: str | None = None
                clipboard_dirty = False
                try:
                    # Basic health, screen and image capture.
                    text, _ = await call("runtime_status")
                    try:
                        status = json.loads(text)
                        health = status.get("health", {})
                        record("Live runtime_status answers",
                               status.get("session_token") == "active"
                               and health.get("x11") == "available"
                               and health.get("xtest") is True,
                               f"x11={health.get('x11')} xtest={health.get('xtest')} "
                               f"clipboard={health.get('clipboard')} tesseract={health.get('tesseract')}")
                    except Exception as exc:  # noqa: BLE001
                        record("Live runtime_status answers", False, f"{exc}: {text[:100]}")
                    text, _ = await call("screen_info")
                    record("Live screen_info answers", "primary_screen=" in text, text[:100])
                    _, content = await call("screenshot", {"max_width": 1280})
                    size = image_size(content)
                    record("Live screenshot returns an image",
                           size is not None and size[0] > 0 and size[1] > 0,
                           f"{size[0]}x{size[1]}" if size else "no ImageContent")
                    text, _ = await call("list_windows")
                    record("Live list_windows answers", isinstance(text, str) and len(text) > 0, text[:80])

                    # A real X client: xmessage with large OCR-friendly text and a button.
                    text, _ = await call("launch", {
                        "target": "xmessage",
                        "wait_for": msg_title,
                        "timeout": 12,
                        "arguments": (
                            f"-title {msg_title} -buttons CONTINUE:0,QUIT:1 -center -fn 10x20 "
                            f"-bg white -fg black 'SELFTEST LINUX {tag}'"
                        ),
                    })
                    record("Live launch shows an xmessage window",
                           "new window appeared" in text and msg_title in text, text[:180])

                    text, _ = await call("explore", {"window": msg_title})
                    cleanup_pids.add(parse_pid(text))
                    record("Live explore reports window geometry",
                           f"window: '{msg_title}'" in text
                           and "backend:" in text
                           and ("accessibility tree" in text
                                or "accessibility: unavailable" in text),
                           text.splitlines()[0][:120] if text else "")
                    record("Live explore OCR reads xmessage text",
                           "SELFTEST" in text and "OCR text:" in text,
                           next((line for line in text.splitlines() if "SELFTEST" in line), text[:140]))

                    text, _ = await call("list_windows")
                    msg_line = next((line for line in text.splitlines() if msg_title in line), "")
                    record("Live list_windows marks active window",
                           bool(msg_line) and msg_line.lstrip().startswith("*"), msg_line[:140])

                    text, _ = await call("focus_window", {"title": msg_title})
                    record("Live focus_window focuses xmessage", text.startswith("ok: focused"), text[:120])

                    text, content = await call("screenshot", {"window": msg_title, "max_width": 1000})
                    size = image_size(content)
                    record("Live screenshot(window=...) captures window",
                           size is not None and size[0] > 100 and f"window '{msg_title}'" in text,
                           f"{size} {text[:100]}")

                    text, content = await call("snapshot", {"window": msg_title, "max_width": 1000})
                    size = image_size(content)
                    record("Live snapshot returns window summary and screenshot",
                           size is not None and f"window: '{msg_title}'" in text,
                           f"{size} {text[:120]}")

                    text, _ = await call("find_text", {"text": "SELFTEST", "window": msg_title})
                    record("Live find_text finds xmessage text",
                           text.startswith("found ") and "SELFTEST" in text, text.splitlines()[0][:140])

                    text, _ = await call("screen_info")
                    record("Live screen_info exposes screenshot mapping",
                           "screenshot_mapping={" in text and '"origin_y"' in text, text[-160:])

                    # Window management through EWMH (move/resize/maximize/restore/minimize/activate).
                    text, _ = await call("window_action", {"title": msg_title, "action": "move", "x": 80, "y": 100})
                    rect = parse_rect(text)
                    record("Live window_action move",
                           text.startswith("move: ") and rect is not None
                           and abs(rect[0] - 80) <= 40 and abs(rect[1] - 100) <= 40, text[:140])
                    text, _ = await call("window_action", {
                        "title": msg_title, "action": "resize", "width": 420, "height": 180,
                    })
                    rect = parse_rect(text)
                    record("Live window_action resize",
                           text.startswith("resize: ") and rect is not None
                           and abs(rect[2] - 420) <= 45 and abs(rect[3] - 180) <= 45, text[:140])
                    text, _ = await call("window_action", {
                        "title": msg_title, "action": "move_resize",
                        "x": 120, "y": 120, "width": 400, "height": 160,
                    })
                    rect = parse_rect(text)
                    record("Live window_action move_resize",
                           text.startswith("move_resize: ") and rect is not None
                           and abs(rect[0] - 120) <= 45 and abs(rect[1] - 120) <= 45
                           and abs(rect[2] - 400) <= 45 and abs(rect[3] - 160) <= 45, text[:140])

                    text, _ = await call("window_action", {"title": msg_title, "action": "maximize"})
                    await call("wait_for_idle", {"idle_ms": 400, "timeout": 5})
                    max_rect = parse_rect(text)
                    record("Live window_action maximize",
                           text.startswith("maximize: ") and max_rect is not None
                           and max_rect[2] >= 1200 and max_rect[3] >= 740, text[:140])

                    text, _ = await call("window_action", {"title": msg_title, "action": "restore"})
                    restore_rect = parse_rect(text)
                    record("Live window_action restore unmaximizes",
                           text.startswith("restore: ") and restore_rect is not None
                           and restore_rect[2] <= 520 and restore_rect[3] <= 320, text[:140])

                    text, _ = await call("window_action", {"title": msg_title, "action": "minimize"})
                    await call("wait_for_idle", {"idle_ms": 400, "timeout": 5})
                    listed, _ = await call("list_windows")
                    min_line = next((line for line in listed.splitlines() if msg_title in line), "")
                    record("Live window_action minimize",
                           text.startswith("minimize: ") and "[min]" in min_line,
                           f"{text[:70]} | {min_line[:100]}")

                    text, _ = await call("snapshot", {"window": msg_title})
                    record("Live snapshot reports minimized window", "is minimized" in text, text[-140:])

                    text, _ = await call("window_action", {"title": msg_title, "action": "activate"})
                    await call("wait_for_idle", {"idle_ms": 400, "timeout": 5})
                    listed, _ = await call("list_windows")
                    act_line = next((line for line in listed.splitlines() if msg_title in line), "")
                    record("Live window_action activate restores minimized window",
                           text.startswith("ok: focused") and "[min]" not in act_line,
                           f"{text[:80]} | {act_line[:100]}")

                    text, _ = await call("wait_for_window", {"title": msg_title, "timeout": 3})
                    record("Live wait_for_window finds an existing window",
                           text.startswith("appeared after") and msg_title in text, text[:140])

                    # Xmessage's label is not reliably redrawn after a maximize/restore
                    # cycle, but its buttons remain visible and clickable; the label OCR
                    # is covered on the initial window above and on the result dialog.
                    _, content = await call("screenshot", {"window": msg_title, "max_width": 1000})
                    msg_size = image_size(content)
                    probe_x = msg_size[0] // 2 if msg_size else 20
                    probe_y = msg_size[1] // 2 if msg_size else 20
                    text, _ = await call("probe", {"x": probe_x, "y": probe_y})
                    record("Live probe explains cursor info and reports element state",
                           "probe image" in text and "cursor: not exposed" in text
                           and "element:" in text
                           and ("no accessibility element" in text or "element: e" in text),
                           text.splitlines()[0][:120])

                    text = ""
                    deadline = time.monotonic() + 6
                    while time.monotonic() < deadline:
                        text, _ = await call("click_text", {"text": "CONTINUE", "window": msg_title})
                        if text.startswith("clicked text "):
                            break
                        await asyncio.sleep(0.3)
                    record("Live click_text clicks xmessage button",
                           text.startswith("clicked text ") and "CONTINUE" in text, text[:160])
                    text, _ = await call("wait_for_window", {"title": msg_title, "state": "close", "timeout": 6})
                    record("Live click_text closed xmessage",
                           text.startswith("closed after") or text.startswith("already closed"), text[:140])
                    listed, _ = await call("list_windows")
                    if any(msg_title in line for line in listed.splitlines()):
                        await call("close_window", {"title": msg_title, "wait": 1.5})

                    # A real terminal to test typing, shifted characters, keys, mouse and clipboard paste.
                    xterm_args = (
                        f'-T {xterm_title} -fa "DejaVu Sans Mono" -fs 16 '
                        f"-geometry 80x18+40+60 -e {probe_script}"
                    )
                    text, _ = await call("launch", {
                        "target": "xterm", "wait_for": xterm_title, "timeout": 12, "arguments": xterm_args,
                    })
                    record("Live launch shows an xterm window",
                           "new window appeared" in text and xterm_title in text, text[:180])
                    text, _ = await call("focus_window", {"title": xterm_title})
                    record("Live focus_window focuses xterm", text.startswith("ok: focused"), text[:120])
                    explored, _ = await call("explore", {"window": xterm_title})
                    cleanup_pids.add(parse_pid(explored))

                    found = ""
                    deadline = time.monotonic() + 8
                    while time.monotonic() < deadline:
                        found, _ = await call("find_text", {"text": "SELFTEST", "window": xterm_title})
                        if found.startswith("found "):
                            break
                        await asyncio.sleep(0.4)
                    record("Live xterm renders OCR-readable text", found.startswith("found "),
                           found.splitlines()[0][:140])

                    shot_text, content = await call("screenshot", {"window": xterm_title, "max_width": 1000})
                    xterm_size = image_size(content)
                    record("Live screenshot(window=...) captures xterm",
                           xterm_size is not None and xterm_size[0] > 300 and xterm_size[1] > 120,
                           f"{xterm_size} {shot_text[:90]}")
                    ix = xterm_size[0] // 2 if xterm_size else 100
                    iy = xterm_size[1] // 2 if xterm_size else 100

                    text, _ = await call("click", {"x": ix, "y": iy})
                    record("Live click positions pointer in xterm",
                           text.startswith("left click x1 at image") and "-> screen (" in text,
                           text.splitlines()[0][:140])

                    text, _ = await call("type_text", {"text": "Hello_42!", "press_enter": True})
                    record("Live type_text sends shifted ASCII and Enter",
                           text.startswith("typed 9 character(s) and pressed Enter"),
                           text.splitlines()[0][:140])
                    result_title = f"{result_prefix}Hello_42!"
                    text, _ = await call("wait_for_window", {"title": result_title, "timeout": 8})
                    record("Live typed text reached xterm stdin",
                           text.startswith("appeared after") and result_title in text, text[-260:])

                    text, _ = await call("explore", {"window": result_prefix})
                    cleanup_pids.add(parse_pid(text))
                    text, _ = await call("find_text", {"text": "RESULT", "window": result_prefix})
                    record("Live result xmessage is OCR-readable",
                           text.startswith("found ") and "RESULT" in text, text.splitlines()[0][:140])

                    text, _ = await call("close_window", {"title": result_title})
                    record("Live close_window closes the result dialog",
                           text.startswith("ok: closed:"), text[:140])
                    text, _ = await call("wait_for_window", {"title": result_title, "state": "close", "timeout": 4})
                    record("Live wait_for_window sees a window close",
                           text.startswith("closed after") or text.startswith("already closed"), text[:140])

                    text, _ = await call("find_text", {"text": "TYPED", "window": xterm_title})
                    record("Live xterm shows typed output", text.startswith("found "),
                           text.splitlines()[0][:140])

                    shot_text, content = await call("screenshot", {"window": xterm_title, "max_width": 1000})
                    xterm_size = image_size(content)
                    if xterm_size:
                        ix, iy = xterm_size[0] // 2, xterm_size[1] // 2
                    text, _ = await call("focus_window", {"title": xterm_title})
                    record("Live focus_window returns focus to xterm",
                           text.startswith("ok: focused"), text[:120])

                    text, _ = await call("move", {"x": ix, "y": iy})
                    record("Live move places the pointer",
                           text.startswith("pointer at screen ("), text[:90])
                    text, _ = await call("probe", {"x": ix, "y": iy})
                    record("Live probe over xterm returns hover report",
                           "probe image" in text and "hover:" in text, text.splitlines()[0][:120])

                    text, _ = await call("press_keys", {"keys": "esc"})
                    record("Live press_keys sends a named key", text.startswith("pressed esc"),
                           text.splitlines()[0][:100])
                    text, _ = await call("key_down", {"keys": "shift"})
                    record("Live key_down holds modifier", text.startswith("holding shift"), text[:100])
                    text, _ = await call("key_up", {"keys": "shift"})
                    record("Live key_up releases modifier", text.startswith("released shift"), text[:100])
                    text, _ = await call("hold_key", {"keys": "shift", "seconds": 0.1})
                    record("Live hold_key holds and releases",
                           text.startswith("held shift for 0.1s and released"), text[:100])
                    text, _ = await call("mouse_button", {"action": "down", "button": "left"})
                    down_ok = text.startswith("left mouse button down at (")
                    text, _ = await call("mouse_button", {"action": "up", "button": "left"})
                    record("Live mouse_button presses and releases",
                           down_ok and text.startswith("left mouse button up at ("), text[:100])
                    text, _ = await call("scroll", {"amount": -2, "x": ix, "y": iy})
                    record("Live scroll sends wheel notches", text.startswith("scrolled -2 vertical"),
                           text[:100])
                    text, _ = await call("drag", {
                        "x1": max(5, ix - 30), "y1": iy - 8, "x2": ix + 30, "y2": iy - 8,
                    })
                    record("Live drag moves pointer with button held",
                           text.startswith("dragged (") and "-> (" in text,
                           text.splitlines()[0][:140])

                    text, _ = await call("press_keys", {"keys": "ctrl+c"})
                    record("Live press_keys sends ctrl+c", text.startswith("pressed ctrl+c"),
                           text.splitlines()[0][:100])
                    text, _ = await call("wait_for_window", {
                        "title": xterm_title, "state": "close", "timeout": 6,
                    })
                    record("Live ctrl+c ended the xterm session",
                           text.startswith("closed after") or text.startswith("already closed"),
                           text[-180:])

                    # Clipboard round-trip (Unicode), paste route, and clipboard restoration.
                    previous, _ = await call("clipboard", {"action": "get"})
                    if previous.startswith("clipboard ("):
                        saved_clipboard = previous.split("\n", 1)[1] if "\n" in previous else ""
                    clip_value = f"clipboard-selftest-{tag}-äöü-42"
                    text, _ = await call("clipboard", {"action": "set", "text": clip_value})
                    clipboard_dirty = True
                    got, _ = await call("clipboard", {"action": "get"})
                    record("Live clipboard set/get round-trips Unicode",
                           text.startswith("clipboard set") and clip_value in got,
                           got[:140].replace("\n", " "))
                    text, _ = await call("type_text", {"text": "é", "method": "paste"})
                    after, _ = await call("clipboard", {"action": "get"})
                    record("Live type_text paste route restores clipboard",
                           text.startswith("typed 1 character(s)") and clip_value in after,
                           f"{text.splitlines()[0][:70]} | {after[:80].replace(chr(10), ' ')}")

                    # wait_for_change / wait_for_idle against a delayed new window.
                    delayed = subprocess.Popen(
                        ["/bin/sh", "-c",
                         f"sleep 1; exec xmessage -title {change_title} -buttons GONE:0 -center "
                         "-fn 10x20 -bg white -fg black 'CHANGE_TEST'"],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
                    )
                    text, _ = await call("wait_for_change", {
                        "monitor": 0, "timeout": 8, "threshold": 0.05, "interval": 0.1,
                    })
                    record("Live wait_for_change detects a new window", text.startswith("changed after"),
                           text[:140])
                    text, _ = await call("wait_for_window", {"title": change_title, "timeout": 4})
                    record("Live wait_for_window sees a new window appear",
                           text.startswith("appeared after") and change_title in text, text[:140])
                    explored, _ = await call("explore", {"window": change_title})
                    cleanup_pids.add(parse_pid(explored))
                    text, _ = await call("wait_for_idle", {"idle_ms": 400, "timeout": 5})
                    record("Live wait_for_idle settles", text.startswith("idle after"), text[:120])
                    text, _ = await call("close_window", {"title": change_title})
                    record("Live close_window closes a new window", text.startswith("ok: closed:"), text[:140])
                    text, _ = await call("wait_for_window", {
                        "title": change_title, "state": "close", "timeout": 4,
                    })
                    record("Live wait_for_window sees a window disappear",
                           text.startswith("closed after") or text.startswith("already closed"), text[:140])

                    text, _ = await call("find_text", {"text": "__selftest_absent_text__"})
                    record("Live find_text degrades cleanly",
                           "no text matching" in text or "OCR unavailable" in text, text[:80])

                    # Element-level tools either use AT-SPI or explain/refuse clearly.
                    text, _ = await call("ui_tree", {"title": f"selftest-{tag}"})
                    record("Live ui_tree returns AT-SPI tree or clear unavailable/refusal",
                           text.startswith("ui_tree:")
                           and ("accessibility tree" in text
                                or "accessibility unavailable" in text
                                or "accessibility: unavailable" in text
                                or "atspi_" in text)
                           or text.startswith("REFUSED[atspi_unavailable]"),
                           text[:120])
                    text, _ = await call("find_elements", {"query": "OK"})
                    record("Live find_elements uses AT-SPI or explains unavailable",
                           (text.startswith("find_elements:")
                            and ("find_elements:" in text or "accessibility" in text
                                 or "no accessible" in text or "atspi_" in text))
                           or text.startswith("REFUSED[atspi_unavailable]"),
                           text[:120])
                    invalid_element = await call("click_element", {"target": "e999"})
                    record("Live click_element refuses stale eN targets",
                           invalid_element[0].startswith("REFUSED["), invalid_element[0][:100])
                    doctor_text = subprocess.run(
                        [sys.executable, str(SERVER), "--doctor"],
                        capture_output=True, text=True, timeout=40,
                        env={k: v for k, v in os.environ.items()
                             if k not in {"COMPUTER_USE_SESSION_TOKEN", "COMPUTER_USE_PARENT_PID"}},
                    )
                    try:
                        doctor_json = json.loads(doctor_text.stdout)
                    except Exception:
                        doctor_json = {}
                    record("Live --doctor reports backend and AT-SPI readiness",
                           doctor_text.returncode == 0
                           and doctor_json.get("backend") in {"x11", "xwayland", "wayland-native"}
                           and isinstance(doctor_json.get("atspi"), dict),
                           doctor_text.stdout[:100].replace("\n", " "))

                    # Pause policy.
                    await call("pause", {"action": "on"})
                    blocked, _ = await call("click", {"x": 1, "y": 1})
                    record("Live pause blocks click", blocked.startswith("PAUSED:"), blocked[:60])
                    blocked_type, _ = await call("type_text", {"text": "x"})
                    listed, _ = await call("list_windows")
                    status_text, _ = await call("runtime_status")
                    try:
                        paused = json.loads(status_text).get("paused") is True
                    except Exception:  # noqa: BLE001
                        paused = False
                    record("Live pause blocks type_text and still allows inspection",
                           blocked_type.startswith("PAUSED:") and isinstance(listed, str)
                           and len(listed) > 0 and paused, f"{blocked_type[:50]} paused={paused}")
                    await call("release_all")
                    await call("pause", {"action": "off"})
                finally:
                    try:
                        if saved_clipboard and clipboard_dirty:
                            await asyncio.wait_for(session.call_tool(
                                "clipboard", {"action": "set", "text": saved_clipboard}), timeout=5)
                    except Exception:
                        pass
                    try:
                        leftover, _ = await asyncio.wait_for(session.call_tool(
                            "explore", {"window": result_prefix}), timeout=6)
                        extra = " ".join(
                            getattr(b, "text", "") for b in leftover.content if hasattr(b, "text"))
                        cleanup_pids.add(parse_pid(extra))
                    except Exception:
                        pass
                    for title in (msg_title, xterm_title, result_prefix, change_title):
                        try:
                            await asyncio.wait_for(session.call_tool(
                                "close_window", {"title": title, "wait": 0.2}), timeout=3)
                        except Exception:
                            pass

        # Read-only policy in a second real server process.
        ro_env = dict(env)
        ro_env["COMPUTER_USE_SESSION_TOKEN"] = "selftest-readonly"
        ro_env["COMPUTER_USE_READ_ONLY"] = "1"
        ro_params = StdioServerParameters(command=sys.executable, args=[str(SERVER)], env=ro_env)
        async with stdio_client(ro_params) as (ro_read, ro_write):
            async with ClientSession(ro_read, ro_write) as ro_session:
                await asyncio.wait_for(ro_session.initialize(), timeout=30)

                async def ro_call(tool: str, args: dict | None = None,
                                  timeout: float = 40) -> tuple[str, list]:
                    reply = await asyncio.wait_for(ro_session.call_tool(tool, args or {}), timeout=timeout)
                    text = " ".join(getattr(block, "text", "") for block in reply.content
                                    if hasattr(block, "text"))
                    return text, list(reply.content)

                text, _ = await ro_call("runtime_status")
                try:
                    ro_flag = json.loads(text).get("read_only") is True
                except Exception:  # noqa: BLE001
                    ro_flag = False
                record("Live read-only runtime_status flags read_only", ro_flag, f"read_only={ro_flag}")
                text, content = await ro_call("screenshot", {"max_width": 640})
                record("Live read-only allows screenshot",
                       image_size(content) is not None and "screenshot" in text, text[:90])
                text, _ = await ro_call("list_windows")
                record("Live read-only allows list_windows",
                       isinstance(text, str) and len(text) > 0,
                       text.splitlines()[0][:90] if text else "")
                text, _ = await ro_call("click", {"x": 10, "y": 10})
                record("Live read-only blocks click", text.startswith("BLOCKED:"), text[:80])
                text, _ = await ro_call("type_text", {"text": "x"})
                record("Live read-only blocks type_text", text.startswith("BLOCKED:"), text[:80])
                text, _ = await ro_call("launch", {
                    "target": "xmessage", "wait": 0.2, "arguments": "-title should-not-start",
                })
                record("Live read-only blocks launch", text.startswith("BLOCKED:"), text[:80])
                text, _ = await ro_call("clipboard", {"action": "set", "text": "blocked"})
                record("Live read-only blocks clipboard set", text.startswith("BLOCKED:"), text[:80])
                text, _ = await ro_call("clipboard", {"action": "get"})
                record("Live read-only allows clipboard get", text.startswith("clipboard ("),
                       text[:60].replace("\n", " "))
    finally:
        if delayed is not None and delayed.poll() is None:
            try:
                delayed.terminate()
            except Exception:
                pass
        for pid in cleanup_pids:
            if pid <= 0:
                continue
            try:
                cmdline = Path(f"/proc/{pid}/cmdline").read_bytes()
                if tag.encode() in cmdline:
                    os.kill(pid, signal.SIGTERM)
            except Exception:
                pass
        shutil.rmtree(work_dir, ignore_errors=True)


def main() -> int:
    print("  Running Linux self-test (offline checks" +
          (", live desktop checks)" if os.environ.get("DISPLAY") else ")"), flush=True)
    temp_dir = tempfile.mkdtemp(prefix="cu-linux-selftest-")
    try:
        check_compile()
        check_server_module(temp_dir)
        check_server_processes(temp_dir)
        check_policies(temp_dir)
        check_audit(temp_dir)
        check_knowledge(temp_dir)
        check_update_library(temp_dir)
        check_recover_helper(temp_dir)
        check_launcher(temp_dir)
        check_native_helpers(temp_dir)
        check_structured_refusals(temp_dir)
        check_bounded_holds(temp_dir)
        try:
            asyncio.run(check_live())
        except Exception as exc:  # noqa: BLE001
            record("Live desktop checks", False, f"{type(exc).__name__}: {exc}")
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)
    passed = sum(1 for _, ok, _ in RESULTS if ok)
    total = len(RESULTS)
    failed = [name for name, ok, _ in RESULTS if not ok]
    print("", flush=True)
    print(f"  {passed}/{total} checks passed." + (f" Failed: {', '.join(failed)}" if failed else ""), flush=True)
    return 0 if passed == total and total >= 15 else 1


if __name__ == "__main__":
    raise SystemExit(main())
