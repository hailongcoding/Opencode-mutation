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


async def check_live() -> None:
    if not (os.environ.get("DISPLAY") or "").strip():
        print("  [--] Live desktop checks skipped (DISPLAY is not set).", flush=True)
        return
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    env = dict(os.environ)
    env["COMPUTER_USE_SESSION_TOKEN"] = "selftest-live"
    env["COMPUTER_USE_PARENT_PID"] = str(os.getpid())
    env.pop("COMPUTER_USE_READ_ONLY", None)
    params = StdioServerParameters(command=sys.executable, args=[str(SERVER)], env=env)
    async with stdio_client(params) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as session:
            await asyncio.wait_for(session.initialize(), timeout=30)

            async def call(tool: str, args: dict | None = None, timeout: float = 40) -> tuple[str, list]:
                reply = await asyncio.wait_for(session.call_tool(tool, args or {}), timeout=timeout)
                text = " ".join(getattr(block, "text", "") for block in reply.content
                                if hasattr(block, "text"))
                return text, list(reply.content)

            text, _ = await call("runtime_status")
            try:
                status = json.loads(text)
                record("Live runtime_status answers", status.get("session_token") == "active",
                       f"x11={status.get('health', {}).get('x11')} xtest={status.get('health', {}).get('xtest')}")
            except Exception as exc:  # noqa: BLE001
                record("Live runtime_status answers", False, f"{exc}: {text[:100]}")
            text, _ = await call("screen_info")
            record("Live screen_info answers", "primary_screen=" in text, text[:100])
            _, content = await call("screenshot", {"max_width": 1280})
            image = next((block for block in content if type(block).__name__ == "ImageContent"), None)
            if image is None:
                record("Live screenshot returns an image", False, "no ImageContent")
            else:
                from PIL import Image

                size = Image.open(io.BytesIO(base64.b64decode(image.data))).size
                record("Live screenshot returns an image", size[0] > 0 and size[1] > 0, f"{size[0]}x{size[1]}")
            text, _ = await call("list_windows")
            record("Live list_windows answers", isinstance(text, str) and len(text) > 0, text[:80])
            await call("pause", {"action": "on"})
            blocked, _ = await call("click", {"x": 1, "y": 1})
            record("Live pause blocks click", blocked.startswith("PAUSED:"), blocked[:60])
            await call("release_all")
            await call("pause", {"action": "off"})
            text, _ = await call("find_text", {"text": "__selftest_absent_text__"})
            record("Live find_text degrades cleanly",
                   "no text matching" in text or "OCR unavailable" in text, text[:80])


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
