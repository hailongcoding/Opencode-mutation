"""Self-test: proves the computer-use MCP server works, without starting OpenCode.

Checks, in order:
  * the server's --self-check preflight passes
  * every tool is registered and the server instructions point at explore
  * runtime_status / screen_info answer
  * screenshots come back as images
  * the clipboard round-trips (accented text, emoji, newlines) and is restored
  * accessibility snapshot returns a tree plus an image, including annotated boxes
  * type_text really delivers Unicode into a scratch editor window (SendInput bug)
  * element invoke + window minimize/restore work on that scratch window
  * element actions run against a throwaway WinForms window with stable English
    UIA names/automation ids (no localized system dialogs): search, state,
    selection (combo/list/tab/tree), tables/grids (TSV/JSON/paging), menus
    (including nested and context menus), Open/Save/Folder dialogs, targeted and
    horizontal scroll, scroll-into-view, drag, modifier click, annotation pixels,
    live highlight, waits, pixel mapping/drag, key holds and clipboard paste
    (OCR is skipped when Tesseract is absent)
  * pause blocks every mutating tool, release_all restores input, and the audit
    log is written, redacted and rotated (rotation tested in isolation)
  * press_keys, focus_window and close_window work, leaving no test window behind
  * a read-only server process allows inspection and blocks every action
  * a detached launcher lease stops the server before it can touch the desktop
"""

import asyncio
import base64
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

from PIL import Image, ImageGrab

# The self-test prints sample text with accents/emoji; a cp1252 console would
# otherwise explode mid-test and report a false failure.
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SERVER = os.path.join(HERE, "computer_use_mcp.py")
AUDIT_LOG = os.path.join(ROOT, ".runtime", "logs", "actions.log")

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

# The computer-use grant must not become a shell/git/process-admin grant. The
# launcher's auto-update is not callable from the model; keep it that way.
FORBIDDEN_TOOLS = {
    "git", "shell", "exec", "run_command", "powershell", "cmd", "terminal",
    "process", "registry", "service",
}

PROBE = "selftest 123 — café déjà vu"
results: list[tuple[str, bool, str]] = []


def record(name: str, ok: bool, detail: str = "") -> None:
    results.append((name, ok, detail))
    print(f"  [{'ok' if ok else '!!'}] {name}{(' - ' + detail) if detail else ''}")


async def call(session, tool, **args):
    reply = await session.call_tool(tool, args)
    text = " ".join(
        getattr(block, "text", "") for block in reply.content if hasattr(block, "text")
    )
    return text, reply


def image_size(reply) -> tuple[int, int] | None:
    for block in reply.content:
        if type(block).__name__ == "ImageContent":
            return Image.open(io.BytesIO(base64.b64decode(block.data))).size
    return None


def reply_image(reply):
    """Decode the first image in an MCP reply (or None)."""
    for block in reply.content:
        if type(block).__name__ == "ImageContent":
            image = Image.open(io.BytesIO(base64.b64decode(block.data)))
            return image.convert("RGB")
    return None


def red_pixels(image) -> int:
    """Count strongly red pixels without the deprecated getdata() warning."""
    try:
        data = image.get_flattened_data()
    except AttributeError:
        data = image.getdata()
    return sum(1 for pixel in data if pixel[0] > 200 and pixel[1] < 100 and pixel[2] < 100)


def window_rect(listing: str, title: str) -> tuple[int, int, int, int] | None:
    """Parse one list_windows line into (left, top, width, height)."""
    for line in listing.splitlines():
        if title.lower() in line.lower():
            match = re.search(r"\[(-?\d+),\s*(-?\d+),\s*(\d+),\s*(\d+)\]", line)
            if match:
                return tuple(int(value) for value in match.groups())
    return None


def image_point(tree_text: str, reply, label: str) -> tuple[int, int] | None:
    """Center of a named control in the screenshot returned by snapshot/explore."""
    box = re.search(
        rf"\[(-?\d+),(-?\d+),(\d+),(\d+)\] {re.escape(label)}", tree_text
    )
    header = re.search(r"rect=\((-?\d+), (-?\d+), (\d+), (\d+)\)", tree_text)
    size = image_size(reply)
    if not (box and header and size):
        return None
    left, top, width, height = (int(value) for value in box.groups())
    win_left, win_top, win_width, win_height = (
        int(value) for value in header.groups()
    )
    if win_width <= 0 or win_height <= 0:
        return None
    return (
        int((left - win_left + width / 2) * size[0] / win_width),
        int((top - win_top + height / 2) * size[1] / win_height),
    )


# Every tool that changes the desktop. The read-only and paused policies must
# refuse all of them; this table keeps those two checks exhaustive instead of
# sampling a few actions.
MUTATING_CALLS = {
    "click": {"x": 1, "y": 1},
    "move": {"x": 1, "y": 1},
    "probe": {"x": 1, "y": 1},
    "drag": {"x1": 1, "y1": 1, "x2": 2, "y2": 2},
    "drag_element": {"source": "a", "destination": "b"},
    "scroll": {"amount": 1},
    "type_text": {"text": "x"},
    "press_keys": {"keys": "enter"},
    "key_down": {"keys": "shift"},
    "key_up": {"keys": "shift"},
    "hold_key": {"keys": "shift", "seconds": 0.1},
    "mouse_button": {"action": "down"},
    "knowledge": {"action": "append", "app": "selftest", "note": "x"},
    "focus_window": {"title": "__missing_window__"},
    "close_window": {"title": "__missing_window__"},
    "launch": {"target": "cmd.exe"},
    "click_element": {"target": "x"},
    "invoke_element": {"target": "x"},
    "set_element_text": {"target": "x", "text": "y"},
    "window_action": {"title": "__missing_window__"},
    "scroll_into_view": {"target": "x"},
    "select_element": {"target": "x", "item_text": "y"},
    "menu": {"path": "File > X"},
    "file_dialog": {"path": "x"},
    "click_text": {"text": "x"},
    "clipboard": {"action": "set", "text": "x"},
}

# Import the server module in a throwaway process, point its audit log at a
# temp file, and prove a >5 MB log rotates to .1 before the new record is
# written. This never touches the real .runtime\logs\actions.log.
AUDIT_ROTATION_PROBE = r"""
import importlib.util, os, sys
spec = importlib.util.spec_from_file_location("cu_audit_probe", sys.argv[1])
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
path = sys.argv[2]
module._AUDIT_PATH = path
os.makedirs(os.path.dirname(path), exist_ok=True)
with open(path, "wb") as handle:
    handle.write(b"x" * (5 * 1024 * 1024 + 10))
module._audit("rotation_probe", {}, "ok", 1)
backup = path + ".1"
size = os.path.getsize(path)
backup_size = os.path.getsize(backup) if os.path.exists(backup) else -1
ok = size < 4096 and backup_size == 5 * 1024 * 1024 + 10
print("ROTATED" if ok else f"FAILED new={size} backup={backup_size}")
"""

# Start the server module with a live helper pid as the launcher lease, then
# kill the helper and prove the next tool call reports DETACHED instead of
# touching the desktop.
LEASE_DETACH_PROBE = r"""
import importlib.util, os, signal, sys, tempfile, time
helper = int(sys.argv[2])
os.environ["COMPUTER_USE_PARENT_PID"] = str(helper)
spec = importlib.util.spec_from_file_location("cu_lease_probe", sys.argv[1])
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
module._AUDIT_PATH = os.path.join(tempfile.gettempdir(), "opencode-lease-probe.log")
before = module.runtime_status()
print("ALIVE" if not before.startswith("DETACHED") else "FAILED alive: " + before[:80])
try:
    os.kill(helper, signal.SIGTERM)
except OSError as exc:
    print("FAILED kill:", exc)
    raise SystemExit(0)
for _ in range(100):
    if not module._process_alive(helper):
        break
    time.sleep(0.02)
after = module.runtime_status()
print("DETACHED" if after.startswith("DETACHED") else "FAILED detached: " + after[:100])
"""


async def wait_state(path: str, expected: str, timeout: float = 6.0) -> str:
    """Poll a file the scratch app writes, so UI actions have real ground truth."""
    deadline = time.monotonic() + timeout
    text = ""
    while time.monotonic() < deadline:
        try:
            with open(path, encoding="utf-8") as handle:
                text = handle.read()
        except OSError:
            text = ""
        if expected in text:
            return text
        await asyncio.sleep(0.2)
    return text


def audit_since(offset: int) -> str:
    """Only inspect records appended by this run, not the user's older history."""
    try:
        with open(AUDIT_LOG, encoding="utf-8", errors="replace") as handle:
            handle.seek(offset)
            return handle.read()
    except OSError:
        return ""


async def main() -> int:
    knowledge_dir = tempfile.mkdtemp(prefix="opencode-knowledge-")
    env = {
        **os.environ,
        "COMPUTER_USE_SESSION_TOKEN": "selftest",
        "COMPUTER_USE_KNOWLEDGE_DIR": knowledge_dir,
    }
    env["COMPUTER_USE_READ_ONLY"] = "0"
    preflight_env = {
        **env,
        "COMPUTER_USE_PARENT_PID": str(os.getpid()),
    }
    try:
        preflight = subprocess.run(
            [sys.executable, SERVER, "--self-check"],
            env=preflight_env, cwd=ROOT,
            stdin=subprocess.DEVNULL, capture_output=True,
            text=True, encoding="utf-8", errors="replace", timeout=30,
        )
        preflight_ok = (
            preflight.returncode == 0
            and "self-check ok" in (preflight.stderr or "")
        )
        preflight_detail = (preflight.stderr or "").strip().splitlines()[-1:] or [""]
        record("server startup self-check", preflight_ok, preflight_detail[0][:100])
    except Exception as error:
        record("server startup self-check", False, str(error)[:100])
    params = StdioServerParameters(
        command=sys.executable, args=[SERVER], env=env, cwd=ROOT
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            initialized = await session.initialize()
            try:
                audit_offset = os.path.getsize(AUDIT_LOG)
            except OSError:
                audit_offset = 0
            tools = [tool.name for tool in (await session.list_tools()).tools]
            missing = sorted(EXPECTED_TOOLS - set(tools))
            record(
                "tools registered",
                not missing and len(tools) == EXPECTED_TOOL_COUNT,
                f"{len(tools)} tools"
                + (f"; missing: {', '.join(missing)}" if missing else "")
                + (
                    f"; expected {EXPECTED_TOOL_COUNT}"
                    if len(tools) != EXPECTED_TOOL_COUNT
                    else ""
                ),
            )
            exposed = sorted(FORBIDDEN_TOOLS & set(tools))
            record(
                "no shell/git tools exposed",
                not exposed,
                "none" if not exposed else f"forbidden: {', '.join(exposed)}",
            )

            server_instructions = initialized.instructions or ""
            record(
                "server instructions mention explore",
                "`explore(window=...)`" in server_instructions
                and "without moving the scroll position" in server_instructions
                and "observation, not a recommendation" in server_instructions
                and "end back to the start" not in server_instructions,
                server_instructions.splitlines()[0][:90]
                if server_instructions
                else "no instructions",
            )
            record(
                "server instructions mention probe/receipts/canvas",
                "`probe(x, y)`" in server_instructions
                and "receipt:" in server_instructions
                and "canvas-style surface" in server_instructions
                and 'knowledge(action="append"' in server_instructions,
                "probe, receipt, canvas weakness and knowledge documented",
            )

            status, _ = await call(session, "runtime_status")
            record("runtime_status", '"session_token": "active"' in status)
            record(
                "runtime_status knowledge dir + active app",
                knowledge_dir.replace("\\", "\\\\") in status
                and '"active_app"' in status,
                "knowledge dir redirected to the temp folder",
            )
            record(
                "audit log",
                '"tool": "runtime_status"' in audit_since(audit_offset),
                AUDIT_LOG,
            )
            record(
                "health check",
                '"input_desktop": "available"' in status
                and '"dpi":' in status
                and '"audit_log":' in status,
                "desktop/DPI/audit fields present",
            )

            info, _ = await call(session, "screen_info")
            record("screen_info", "monitors(" in info, info[:90])

            wait_started = time.monotonic()
            waited, _ = await call(session, "wait", seconds=0.2)
            wait_elapsed = time.monotonic() - wait_started
            record(
                "wait",
                waited.startswith("waited 0.2s") and wait_elapsed >= 0.2,
                f"{waited[:50]} ({wait_elapsed:.2f}s)",
            )

            shot = await session.call_tool("screenshot", {"monitor": 0, "max_width": 640})
            kinds = [type(block).__name__ for block in shot.content]
            record("screenshot", "ImageContent" in kinds, str(kinds))

            monitor_one = None
            match = re.search(r"1=\((-?\d+),\s*(-?\d+),\s*(\d+),\s*(\d+)\)", info)
            if match:
                monitor_one = tuple(int(value) for value in match.groups())

            if monitor_one:
                mx, my, _mw, _mh = monitor_one
                shot1 = await session.call_tool(
                    "screenshot", {"monitor": 1, "max_width": 640}
                )
                text1 = " ".join(
                    getattr(block, "text", "")
                    for block in shot1.content
                    if hasattr(block, "text")
                )
                record(
                    "monitor 1 screenshot",
                    image_size(shot1) is not None and "monitor 1" in text1,
                    (text1.splitlines()[0][:90] if text1 else "no text"),
                )
                region = [mx + 50, my + 50, mx + 370, my + 250]
            else:
                record("monitor 1 screenshot", True, "only one monitor; skipped")
                region = [100, 100, 420, 300]

            # Region edges are absolute screen coordinates (not width/height).
            # A nonzero/negative origin catches the old right/bottom mix-up.
            region_shot = await session.call_tool(
                "screenshot", {"region": region, "max_width": 640}
            )
            expected = (region[2] - region[0], region[3] - region[1])
            actual = image_size(region_shot)
            record(
                "region screenshot",
                actual == expected,
                f"{actual} expected {expected}",
            )

            # --- clipboard: unicode + emoji + newline round-trip ---------------
            # Save the user's clipboard first and restore it immediately after the
            # check: the self-test must not destroy whatever they had copied.
            original_clipboard, _ = await call(session, "clipboard", action="get")
            original_text = ""
            if original_clipboard.startswith("clipboard (") and "\n" in original_clipboard:
                original_text = original_clipboard.split("\n", 1)[1]
            payload = "line one — café 🐉\nline two"
            await call(session, "clipboard", action="set", text=payload)
            got, _ = await call(session, "clipboard", action="get")
            record(
                "clipboard round-trip",
                payload in got,
                repr(got[:60]),
            )
            await call(session, "clipboard", action="set", text=original_text)
            restored, _ = await call(session, "clipboard", action="get")
            record(
                "clipboard restored",
                original_text in restored or not original_text,
                f"{len(original_text)} chars",
            )

            # --- typing: the SendInput struct-size regression -------------------
            # Type into a scratch Tk window owned by this test, never into whatever
            # "Notepad" happens to be open: no user document, no save dialog, and
            # the widget mirrors itself to a file so the check has real ground
            # truth instead of an undo/clipboard round-trip.
            scratch = os.path.join(
                tempfile.gettempdir(),
                f"opencode-selftest-{uuid.uuid4().hex[:8]}.txt",
            )
            editor_title = f"Computer-use selftest {uuid.uuid4().hex[:6]}"
            editor = os.path.join(HERE, "scratch_editor.py")
            proc = subprocess.Popen([sys.executable, editor, scratch, editor_title])
            try:
                for _ in range(24):
                    if os.path.exists(scratch) or proc.poll() is not None:
                        break
                    await asyncio.sleep(0.25)

                target_ready = False
                focus_note = ""
                for _ in range(6):
                    focus_note, _ = await call(session, "focus_window", title=editor_title)
                    current, _ = await call(session, "screen_info")
                    if editor_title.lower() in current.lower():
                        target_ready = True
                        break
                    await asyncio.sleep(0.6)

                if not target_ready:
                    record(
                        "type_text reaches another app",
                        False,
                        f"could not focus the scratch editor: {focus_note[:60]}",
                    )
                else:
                    snap_text, snap_reply = await call(
                        session,
                        "snapshot",
                        window=editor_title,
                        max_items=60,
                        screenshot=True,
                    )
                    snap_kinds = [type(block).__name__ for block in snap_reply.content]
                    record(
                        "snapshot (tree + image)",
                        editor_title.lower() in snap_text.lower()
                        and "ImageContent" in snap_kinds,
                        snap_text.splitlines()[0][:80] if snap_text else "no text",
                    )

                    if monitor_one:
                        mx, my, _mw, _mh = monitor_one
                        moved2, _ = await call(
                            session,
                            "window_action",
                            title=editor_title,
                            action="move_resize",
                            x=mx + 120,
                            y=my + 120,
                            width=620,
                            height=240,
                        )
                        record(
                            "window_action on monitor 1",
                            moved2.startswith("move_resize:")
                            and f"({mx + 120},{my + 120}," in moved2,
                            moved2[:100],
                        )
                        await call(session, "focus_window", title=editor_title)
                        shot2 = await session.call_tool(
                            "screenshot", {"window": editor_title, "max_width": 640}
                        )
                        text2 = " ".join(
                            getattr(block, "text", "")
                            for block in shot2.content
                            if hasattr(block, "text")
                        )
                        record(
                            "monitor 1 window screenshot",
                            image_size(shot2) is not None and "at screen (" in text2,
                            text2.splitlines()[0][:90] if text2 else "no text",
                        )
                        clicked2, _ = await call(
                            session, "click", x=100, y=120, modifiers="ctrl"
                        )
                        record(
                            "modifier click",
                            "ctrl+left click" in clicked2,
                            clicked2[:90],
                        )

                    typed_reply, _ = await call(session, "type_text", text=PROBE)
                    deadline = time.monotonic() + 6.0
                    received = ""
                    while time.monotonic() < deadline:
                        try:
                            with open(scratch, encoding="utf-8") as handle:
                                received = handle.read()
                        except OSError:
                            received = ""
                        if PROBE in received:
                            break
                        await asyncio.sleep(0.2)
                    record(
                        "type_text reaches another app",
                        PROBE in received,
                        repr(received[:60]),
                    )
                    record(
                        "type_text receipt",
                        "receipt:" in typed_reply
                        and "changed" in typed_reply.split("receipt:", 1)[-1],
                        typed_reply.split("receipt:", 1)[-1].strip()[:80]
                        if "receipt:" in typed_reply
                        else "no receipt",
                    )
                    record(
                        "audit redacts typed text",
                        PROBE not in audit_since(audit_offset)
                        and '"tool": "type_text"' in audit_since(audit_offset),
                        "typed payload absent from actions.log",
                    )

                    invoked, _ = await call(
                        session, "invoke_element", target="Minimize", window=editor_title
                    )
                    windows, _ = await call(session, "list_windows")
                    minimized_line = next(
                        (
                            line
                            for line in windows.splitlines()
                            if editor_title.lower() in line.lower()
                        ),
                        "",
                    )
                    record(
                        "invoke_element",
                        invoked.startswith("invoked") and "[min]" in minimized_line,
                        invoked[:80],
                    )

                    restored, _ = await call(
                        session, "window_action", title=editor_title, action="restore"
                    )
                    record("window_action", restored.startswith("restore:"), restored[:80])

                    moved, _ = await call(
                        session,
                        "window_action",
                        title=editor_title,
                        action="move",
                        x=100,
                        y=100,
                    )
                    resized, _ = await call(
                        session,
                        "window_action",
                        title=editor_title,
                        action="resize",
                        width=520,
                        height=280,
                    )
                    record(
                        "window_action move/resize",
                        moved.startswith("move:") and resized.startswith("resize:"),
                        f"{moved[:35]} / {resized[:35]}",
                    )

                closed, _ = await call(session, "close_window", title=editor_title)
                try:
                    proc.wait(timeout=5)
                    exited = True
                except subprocess.TimeoutExpired:
                    exited = False
                record(
                    "close_window",
                    closed.startswith("ok: ") and exited,
                    closed[:80],
                )

                windows, _ = await call(session, "list_windows")
                record(
                    "list_windows",
                    editor_title.lower() not in windows.lower(),
                    next(iter(windows.splitlines()), ""),
                )
            finally:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                try:
                    os.remove(scratch)
                except OSError:
                    pass

            # --- element actions on a throwaway WinForms window -----------------
            # English control names + AutomationIds make this independent of the
            # Windows display language (the old Run-dialog test was not).
            uia_state = os.path.join(
                tempfile.gettempdir(), f"opencode-uia-{uuid.uuid4().hex[:8]}.txt"
            )
            uia_title = f"Computer-use UIA {uuid.uuid4().hex[:6]}"
            uia_script = os.path.join(HERE, "scratch_uia.ps1")
            uia_proc = subprocess.Popen(
                [
                    "powershell.exe", "-NoProfile", "-STA",
                    "-ExecutionPolicy", "Bypass", "-File",
                    uia_script, uia_title, uia_state,
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            try:
                uia_waited, _ = await call(
                    session, "wait_for_window", title=uia_title, timeout=20
                )
                uia_open = uia_waited.startswith("appeared after")
                record("wait_for_window (scratch UIA)", uia_open, uia_waited[:90])

                if uia_open:
                    snap_text, snap_reply = await call(
                        session, "snapshot", window=uia_title, max_items=120,
                        screenshot=True, annotate=True,
                    )
                    snap_kinds = [type(block).__name__ for block in snap_reply.content]
                    record(
                        "snapshot (annotated tree + image)",
                        "Test Button" in snap_text and "ImageContent" in snap_kinds,
                        snap_text.splitlines()[0][:90] if snap_text else "no text",
                    )

                    annotated = reply_image(snap_reply)
                    annotation_detail = "no image"
                    annotation_ok = False
                    if annotated is not None:
                        header = re.search(
                            r"rect=\((-?\d+), (-?\d+), (\d+), (\d+)\)", snap_text
                        )
                        button_box = re.search(
                            r"\[(-?\d+),(-?\d+),(\d+),(\d+)\] Test Button", snap_text
                        )
                        if header and button_box:
                            win_l, win_t, win_w, win_h = map(int, header.groups())
                            b_l, b_t, b_w, _b_h = map(int, button_box.groups())
                            x0 = max(0, int((b_l - win_l) * annotated.size[0] / win_w))
                            x1 = min(
                                annotated.size[0] - 1,
                                int((b_l - win_l + b_w) * annotated.size[0] / win_w),
                            )
                            y0 = max(0, int((b_t - win_t) * annotated.size[1] / win_h))
                            red = 0
                            for yy in range(y0, min(annotated.size[1], y0 + 3)):
                                for xx in range(x0, x1 + 1):
                                    if annotated.getpixel((xx, yy)) == (255, 45, 45):
                                        red += 1
                            annotation_ok = red >= 50
                            annotation_detail = f"{red} red pixels on Test Button top edge"
                        else:
                            annotation_detail = "could not parse window/button rect"
                    record("snapshot annotation pixels", annotation_ok, annotation_detail)

                    tree_text, _ = await call(
                        session, "ui_tree", title=uia_title, max_items=80
                    )
                    record(
                        "ui_tree",
                        "window:" in tree_text
                        and "Test Button" in tree_text
                        and re.search(r"\be\d+\b", tree_text) is not None,
                        tree_text.splitlines()[0][:90] if tree_text else "no text",
                    )

                    explored, _ = await call(
                        session, "explore", window=uia_title, max_items=600
                    )
                    visible_part, _, below_part = explored.partition(
                        "actions (off-screen / below fold):"
                    )
                    record(
                        "explore (state map)",
                        "ExplorePanel" in explored
                        and "Question: Which planet" in explored
                        and "scrollables:" in explored
                        and "actions (visible):" in explored
                        and "actions (off-screen / below fold):" in explored,
                        explored.splitlines()[0][:100] if explored else "no text",
                    )
                    record(
                        "explore (below-fold controls)",
                        "Next Step" in below_part
                        and "Submit Answer" in below_part
                        and "Next Step" not in visible_part,
                        next(
                            (line for line in below_part.splitlines() if "Next Step" in line),
                            "missing",
                        )[:100],
                    )
                    record(
                        "explore (no fixed scan)",
                        "end-to-start" not in explored
                        and "scan:" not in explored
                        and "max_screens" not in explored,
                        next(
                            (line for line in explored.splitlines() if "scan:" in line),
                            "no scan section",
                        )[:100],
                    )
                    record(
                        "explore (state tags, no ranking)",
                        "disabled" in below_part
                        and "[primary" not in explored
                        and "suggested:" not in explored,
                        next(
                            (line for line in below_part.splitlines() if "Submit Answer" in line),
                            "missing",
                        )[:100],
                    )
                    record(
                        "explore (inputs + text)",
                        re.search(r"RadioButton 'Saturn'.*checked", explored) is not None
                        and "Which planet" in explored,
                        next(
                            (line for line in explored.splitlines() if "Saturn" in line),
                            "missing",
                        )[:100],
                    )
                    hwnd_match = re.search(r"hwnd=(\d+)", explored)
                    record(
                        "explore reports hwnd",
                        hwnd_match is not None,
                        hwnd_match.group(0) if hwnd_match else "missing",
                    )
                    if hwnd_match:
                        by_hwnd, _ = await call(
                            session,
                            "find_elements",
                            query="TestField",
                            window=f"hwnd:{hwnd_match.group(1)}",
                        )
                        record(
                            "window hwnd targeting",
                            "TestField" in by_hwnd,
                            by_hwnd.replace("\n", " ")[:100],
                        )

                    # --- durable per-app knowledge -----------------------------
                    saved_note, _ = await call(
                        session, "knowledge", action="append", app="powershell",
                        note="selftest note: scratch UIA window runs in powershell",
                    )
                    read_note, _ = await call(
                        session, "knowledge", action="read", app="powershell"
                    )
                    noted_explore, _ = await call(
                        session, "explore", window=uia_title, max_items=300
                    )
                    record(
                        "knowledge (append + read + explore)",
                        saved_note.startswith("knowledge 'powershell': saved note")
                        and "selftest note" in read_note
                        and "knowledge 'powershell'" in noted_explore
                        and "selftest note" in noted_explore,
                        next(
                            (
                                line
                                for line in noted_explore.splitlines()
                                if "selftest note" in line
                            ),
                            saved_note[:100],
                        )[:110],
                    )
                    still_zero, _ = await call(
                        session, "scroll", amount=0, target="ExplorePanel",
                        window=uia_title,
                    )
                    record(
                        "explore leaves scroll untouched",
                        "(0% -> 0%)" in still_zero,
                        still_zero[:100],
                    )
                    await call(
                        session, "scroll", amount=-50, target="ExplorePanel",
                        window=uia_title,
                    )
                    scrolled_explored, _ = await call(
                        session, "explore", window=uia_title, max_items=600
                    )
                    record(
                        "explore after manual scroll",
                        "Lazy Extra" in scrolled_explored,
                        next(
                            (
                                line
                                for line in scrolled_explored.splitlines()
                                if "Lazy Extra" in line
                            ),
                            "missing",
                        )[:100],
                    )
                    await call(
                        session, "scroll", amount=50, target="ExplorePanel",
                        window=uia_title,
                    )
                    restored_explored, _ = await call(
                        session, "explore", window=uia_title, max_items=600
                    )
                    record(
                        "explore after scroll back",
                        "Lazy Extra" not in restored_explored,
                        next(
                            (
                                line
                                for line in restored_explored.splitlines()
                                if "Lazy Extra" in line
                            ),
                            "not present",
                        )[:100],
                    )
                    explore_id = re.search(
                        r"(e\d+)\s+Button\s+'Check Answer'", restored_explored
                    )
                    if explore_id:
                        clicked_explore, _ = await call(
                            session, "click_element", target=explore_id.group(1),
                            window=uia_title,
                        )
                        explore_state = await wait_state(uia_state, "explore-check", 5)
                        record(
                            "explore id is actionable",
                            clicked_explore.startswith("clicked")
                            and "explore-check" in explore_state,
                            clicked_explore[:100],
                        )
                    else:
                        record(
                            "explore id is actionable", False,
                            "no Check Answer id in the report",
                        )

                    disabled_find, _ = await call(
                        session, "find_elements", query="DisabledButton",
                        window=uia_title,
                    )
                    disabled_state, _ = await call(
                        session, "get_element_state", target="DisabledButton",
                        window=uia_title,
                    )
                    record(
                        "disabled element state",
                        "[disabled]" in disabled_find
                        and '"enabled": false' in disabled_state,
                        disabled_find.splitlines()[-1][:90] if disabled_find else "no text",
                    )

                    matches, _ = await call(
                        session, "find_elements", query="Test Button", window=uia_title
                    )
                    record(
                        "find_elements (scratch UIA)",
                        "match(es)" in matches and "Test Button" in matches,
                        matches.splitlines()[-1][:90] if matches else "no text",
                    )

                    enabled, _ = await call(
                        session, "wait_for_element", target="Test Button",
                        window=uia_title, timeout=4, state="enabled",
                    )
                    record(
                        "wait_for_element (enabled)",
                        enabled.startswith("enabled after"),
                        enabled[:90],
                    )

                    typed, _ = await call(
                        session, "set_element_text", target="TestField",
                        text="hello-uia", window=uia_title,
                    )
                    record(
                        "set_element_text (verified)",
                        typed.startswith("set") and "(verified)" in typed,
                        typed[:90],
                    )
                    read, _ = await call(
                        session, "read_element", target="TestField", window=uia_title
                    )
                    record("read_element", "hello-uia" in read, read[:90])

                    element_state, _ = await call(
                        session, "get_element_state", target="TestField",
                        window=uia_title,
                    )
                    record(
                        "get_element_state",
                        '"value": "hello-uia"' in element_state
                        and '"enabled": true' in element_state,
                        element_state.replace("\n", " ")[:110],
                    )

                    await call(
                        session, "click_element", target="TestField", window=uia_title
                    )
                    await call(session, "press_keys", keys="ctrl+a")
                    key_down_reply, _ = await call(session, "key_down", keys="shift")
                    await call(session, "press_keys", keys="a")
                    key_up_reply, _ = await call(session, "key_up", keys="shift")
                    upper_value, _ = await call(
                        session, "read_element", target="TestField", window=uia_title
                    )
                    record(
                        "key_down / key_up (shift)",
                        key_down_reply.startswith("holding")
                        and key_up_reply.startswith("released")
                        and upper_value.strip().endswith("'A'"),
                        f"{key_down_reply[:22]} / {key_up_reply[:20]} / {upper_value[:40]}",
                    )

                    await call(session, "key_down", keys="shift")
                    await call(session, "mouse_button", action="down", button="left")
                    released_all, _ = await call(session, "release_all")
                    await call(session, "press_keys", keys="b")
                    lower_value, _ = await call(
                        session, "read_element", target="TestField", window=uia_title
                    )
                    record(
                        "release_all (keys + mouse)",
                        released_all.startswith(
                            "released 1 key(s) and 1 mouse button(s)"
                        ),
                        released_all,
                    )
                    record(
                        "release_all restores input state",
                        lower_value.strip().endswith("'Ab'"),
                        lower_value[:60],
                    )

                    await call(session, "press_keys", keys="ctrl+a")
                    held, _ = await call(
                        session, "hold_key", keys="shift", seconds=0.2
                    )
                    await call(session, "press_keys", keys="c")
                    held_value, _ = await call(
                        session, "read_element", target="TestField", window=uia_title
                    )
                    record(
                        "hold_key (shift, released)",
                        held.startswith("held shift for 0.2s and released")
                        and held_value.strip().endswith("'c'"),
                        f"{held[:40]} / {held_value[:40]}",
                    )

                    paste_payload = f"paste-{uuid.uuid4().hex[:6]}"
                    await call(
                        session, "click_element", target="TestField", window=uia_title
                    )
                    await call(session, "press_keys", keys="ctrl+a")
                    pasted, _ = await call(
                        session, "clipboard", action="paste", text=paste_payload
                    )
                    await asyncio.sleep(0.3)
                    pasted_value, _ = await call(
                        session, "read_element", target="TestField", window=uia_title
                    )
                    record(
                        "clipboard paste (Ctrl+V)",
                        "pasted with Ctrl+V" in pasted
                        and paste_payload in pasted_value,
                        pasted_value[:70],
                    )
                    await call(session, "clipboard", action="set", text=original_text)

                    clicked, _ = await call(
                        session, "click_element", target="TestButton", window=uia_title
                    )
                    button_state = await wait_state(uia_state, "button-clicked", 5)
                    record(
                        "click_element (scratch UIA)",
                        clicked.startswith("clicked")
                        and "button-clicked" in button_state,
                        clicked[:90],
                    )

                    invoked, _ = await call(
                        session, "invoke_element", target="TestCheck", window=uia_title
                    )
                    check_state = await wait_state(uia_state, "check:True", 5)
                    toggled, _ = await call(
                        session, "get_element_state", target="TestCheck",
                        window=uia_title,
                    )
                    record(
                        "invoke_element (checkbox)",
                        invoked.startswith("invoked")
                        and ("check:True" in check_state or '"checked": true' in toggled),
                        invoked[:80],
                    )

                    selected, _ = await call(
                        session, "select_element", target="TestCombo",
                        item_text="Beta", window=uia_title,
                    )
                    combo_state = await wait_state(uia_state, "combo:Beta", 5)
                    record(
                        "select_element (combo)",
                        selected.startswith("selected")
                        and "combo:Beta" in combo_state,
                        selected[:100],
                    )

                    tab_selected, _ = await call(
                        session, "select_element", target="TestTabs",
                        item_text="Tab Two", window=uia_title,
                    )
                    tab_state = await wait_state(uia_state, "tab:Tab Two", 5)
                    tab_element, _ = await call(
                        session, "get_element_state", target="Tab Two",
                        window=uia_title,
                    )
                    record(
                        "select_element (tab strip)",
                        tab_selected.startswith("selected")
                        and "tab:Tab Two" in tab_state,
                        tab_selected[:100],
                    )
                    record(
                        "get_element_state selected",
                        '"selected": true' in tab_element,
                        tab_element.replace("\n", " ")[:100],
                    )

                    tree_selected, _ = await call(
                        session, "select_element", target="TestTree",
                        item_text="Child One", window=uia_title,
                    )
                    tree_state = await wait_state(uia_state, "tree:Child One", 5)
                    root_state, _ = await call(
                        session, "get_element_state", target="Root", window=uia_title
                    )
                    record(
                        "select_element (tree, expand + select)",
                        tree_selected.startswith("selected")
                        and "tree:Child One" in tree_state,
                        tree_selected[:100],
                    )
                    record(
                        "get_element_state expanded",
                        '"expanded": "expanded"' in root_state,
                        root_state.replace("\n", " ")[:100],
                    )

                    list_selected, _ = await call(
                        session, "select_element", target="TestList",
                        item_text="Row Three", window=uia_title,
                    )
                    row_state, _ = await call(
                        session, "get_element_state", target="Row Three",
                        window=uia_title,
                    )
                    record(
                        "select_element (list)",
                        list_selected.startswith("selected")
                        and '"selected": true' in row_state,
                        list_selected[:100],
                    )

                    table, _ = await call(
                        session, "read_table", target="TestList", window=uia_title,
                        max_rows=12,
                    )
                    record(
                        "read_table (list)",
                        "Row One" in table and "Row Three" in table,
                        table.splitlines()[0][:90] if table else "no text",
                    )

                    grid, _ = await call(
                        session, "read_table", target="TestGrid", window=uia_title
                    )
                    record(
                        "read_table (grid)",
                        "Alpha" in grid and "Gamma" in grid,
                        grid.splitlines()[0][:90] if grid else "no text",
                    )

                    table_json, _ = await call(
                        session, "read_table", target="TestGrid", window=uia_title,
                        format="json",
                    )
                    try:
                        parsed_table = json.loads(table_json)
                    except ValueError:
                        parsed_table = {}
                    parsed_rows = parsed_table.get("rows", [])
                    record(
                        "read_table (JSON)",
                        len(parsed_rows) == 3
                        and parsed_rows[0][:1] == ["Alpha"]
                        and parsed_rows[1][:1] == ["Beta"],
                        f"{len(parsed_rows)} row(s)",
                    )

                    page, _ = await call(
                        session, "read_table", target="TestGrid", window=uia_title,
                        offset=1, max_rows=1,
                    )
                    record(
                        "read_table (pagination)",
                        "showing 2-2" in page
                        and "Beta" in page
                        and "Alpha" not in page,
                        page.splitlines()[0][:100] if page else "no text",
                    )

                    # Virtualized lists only expose visible rows, so scroll the
                    # container first; scroll_into_view then verifies/repairs the
                    # target's position inside the window.
                    scrolled_list, _ = await call(
                        session, "scroll", amount=-30, target="TestList",
                        window=uia_title,
                    )
                    record(
                        "scroll (targeted list)",
                        "via ScrollPattern" in scrolled_list,
                        scrolled_list[:100],
                    )
                    await call(
                        session, "scroll", amount=50, target="TestList",
                        window=uia_title,
                    )
                    await asyncio.sleep(0.4)
                    scrolled, _ = await call(
                        session, "scroll_into_view", target="Item 60", window=uia_title
                    )
                    record(
                        "scroll_into_view",
                        scrolled.startswith("scrolled") and "visible=True" in scrolled,
                        scrolled[:100],
                    )

                    hscrolled, _ = await call(
                        session, "scroll", amount=20, horizontal=True,
                        target="TestHScroll", window=uia_title,
                    )
                    record(
                        "scroll (horizontal ScrollPattern)",
                        "horizontal" in hscrolled and "via ScrollPattern" in hscrolled,
                        hscrolled[:110],
                    )

                    dragged, _ = await call(
                        session, "drag_element", source="Row One",
                        destination="Row Three", window=uia_title,
                    )
                    record(
                        "drag_element (scratch UIA)",
                        dragged.startswith("dragged")
                        and "Row One" in dragged and "Row Three" in dragged,
                        dragged[:100],
                    )

                    mod_clicked, _ = await call(
                        session, "click_element", target="Row Two",
                        window=uia_title, modifiers="ctrl",
                    )
                    record(
                        "click_element (modifier)",
                        mod_clicked.startswith("ctrl+clicked"),
                        mod_clicked[:90],
                    )

                    menu_reply, _ = await call(
                        session, "menu", path="File > Test Action", window=uia_title
                    )
                    menu_state = await wait_state(uia_state, "menu-clicked", 5)
                    record(
                        "menu (File > Test Action)",
                        menu_reply.startswith("menu:") and "menu-clicked" in menu_state,
                        menu_reply[:100],
                    )

                    deep_menu, _ = await call(
                        session, "menu", path="File > Test Submenu > Deep Action",
                        window=uia_title,
                    )
                    deep_state = await wait_state(uia_state, "deep-menu-clicked", 5)
                    record(
                        "menu (nested submenu)",
                        deep_menu.startswith("menu:")
                        and "deep-menu-clicked" in deep_state,
                        deep_menu[:100],
                    )

                    right_clicked, _ = await call(
                        session, "click_element", target="TestList",
                        window=uia_title, button="right",
                    )
                    context_menu, _ = await call(
                        session, "menu", path="Context One", window=uia_title
                    )
                    context_state = await wait_state(uia_state, "context-one", 5)
                    record(
                        "menu (context menu)",
                        right_clicked.startswith("clicked")
                        and context_menu.startswith("menu:")
                        and "context-one" in context_state,
                        context_menu[:100],
                    )

                    highlighted, _ = await call(
                        session, "highlight_element", target="TestButton",
                        window=uia_title, ms=3000,
                    )
                    highlight_red = 0
                    if highlighted.startswith("highlighted"):
                        deadline = time.monotonic() + 3.0
                        while time.monotonic() < deadline:
                            try:
                                grab = ImageGrab.grab(bbox=(340, 160, 500, 220))
                                highlight_red = red_pixels(grab)
                            except Exception:
                                highlight_red = 0
                            if highlight_red > 50:
                                break
                            await asyncio.sleep(0.1)
                    record(
                        "highlight_element (live overlay)",
                        highlighted.startswith("highlighted") and highlight_red > 50,
                        f"{highlight_red} red pixels; {highlighted[:60]}",
                    )

                    idle, _ = await call(
                        session, "wait_for_idle", window=uia_title,
                        idle_ms=500, timeout=6, include_tree=False,
                    )
                    record("wait_for_idle", idle.startswith("idle after"), idle[:90])

                    changed, _ = await call(
                        session, "wait_for_change", window=uia_title,
                        timeout=6, threshold=0.01,
                    )
                    record("wait_for_change", changed.startswith("changed after"), changed[:100])

                    await call(
                        session, "click_element", target="StopTicker", window=uia_title
                    )
                    ticker_state = await wait_state(uia_state, "ticker-stopped", 5)
                    idle_tree, _ = await call(
                        session, "wait_for_idle", window=uia_title,
                        idle_ms=600, timeout=8, include_tree=True,
                    )
                    record(
                        "wait_for_idle (tree mode)",
                        "ticker-stopped" in ticker_state
                        and idle_tree.startswith("idle after")
                        and "control(s)" in idle_tree,
                        idle_tree[:110],
                    )

                    await call(
                        session, "click_element", target="HideMe", window=uia_title
                    )
                    hidden_state = await wait_state(uia_state, "hidden", 5)
                    gone, _ = await call(
                        session, "wait_for_element", target="Hide Me",
                        window=uia_title, timeout=3, state="close",
                    )
                    record(
                        "wait_for_element (close)",
                        "hidden" in hidden_state
                        and (
                            gone.startswith("disappeared")
                            or gone.startswith("already absent")
                        ),
                        gone[:100],
                    )
                    never, _ = await call(
                        session, "wait_for_element", target="Never Exists",
                        window=uia_title, timeout=1.2, state="close",
                        must_exist=True,
                    )
                    record(
                        "wait_for_element (never appeared)",
                        never.startswith("timed out") and "never present" in never,
                        never[:100],
                    )

                    await call(
                        session, "click_element", target="OpenDialog", window=uia_title
                    )
                    dialog_waited, _ = await call(
                        session, "wait_for_window", title="Computer-use file dialog",
                        timeout=8,
                    )
                    dialog_open = dialog_waited.startswith("appeared after")
                    record("file dialog opened", dialog_open, dialog_waited[:90])
                    if dialog_open:
                        # Compare against the canonical long path: TEMP may be an 8.3
                        # short path while the common dialog returns the expanded one.
                        target_file = os.path.join(
                            os.path.realpath(tempfile.gettempdir()),
                            f"opencode-file-{uuid.uuid4().hex[:8]}.txt",
                        )
                        filled, _ = await call(
                            session, "file_dialog", path=target_file,
                            action="open", window="Computer-use file dialog",
                        )
                        file_state = await wait_state(uia_state, "file:", 5)
                        record(
                            "file_dialog",
                            filled.startswith("open:")
                            and "file:" in file_state
                            and target_file.lower() in file_state.lower(),
                            filled[:110],
                        )
                        try:
                            os.remove(target_file)
                        except OSError:
                            pass

                    await call(
                        session, "click_element", target="SaveDialog", window=uia_title
                    )
                    save_waited, _ = await call(
                        session, "wait_for_window", title="Computer-use save dialog",
                        timeout=8,
                    )
                    save_open = save_waited.startswith("appeared after")
                    record("save dialog opened", save_open, save_waited[:90])
                    if save_open:
                        save_target = os.path.join(
                            os.path.realpath(tempfile.gettempdir()),
                            f"opencode-save-{uuid.uuid4().hex[:8]}.txt",
                        )
                        save_filled, _ = await call(
                            session, "file_dialog", path=save_target,
                            action="save", window="Computer-use save dialog",
                        )
                        save_state = await wait_state(uia_state, "save:", 5)
                        record(
                            "file_dialog (save)",
                            save_filled.startswith("save:")
                            and "save:" in save_state
                            and save_target.lower() in save_state.lower(),
                            save_filled[:110],
                        )
                        try:
                            os.remove(save_target)
                        except OSError:
                            pass

                    await call(
                        session, "click_element", target="FolderDialog", window=uia_title
                    )
                    folder_waited, _ = await call(
                        session, "wait_for_window", title="Browse For Folder",
                        timeout=8,
                    )
                    folder_open = folder_waited.startswith("appeared after")
                    record("folder dialog opened", folder_open, folder_waited[:90])
                    if folder_open:
                        profile = os.path.expanduser("~")
                        folder_filled, _ = await call(
                            session, "file_dialog", path=profile,
                            action="select_folder", window="Browse For Folder",
                        )
                        folder_state = await wait_state(uia_state, "folder:", 5)
                        record(
                            "file_dialog (select_folder tree fallback)",
                            folder_filled.startswith("select_folder:")
                            and "tree path" in folder_filled
                            and "folder:" in folder_state
                            and profile.lower() in folder_state.lower(),
                            folder_filled[:120],
                        )

                    # --- pixel-space tools -------------------------------------
                    # The harness is moved to a known position so screenshot
                    # coordinates have an exact expected screen mapping.
                    await call(
                        session, "window_action", title=uia_title,
                        action="move", x=80, y=80,
                    )
                    await asyncio.sleep(0.4)
                    pix_text, pix_reply = await call(
                        session, "snapshot", window=uia_title, max_items=140,
                        screenshot=True, annotate=False,
                    )
                    shot_info = re.search(
                        r"Screenshot: (\d+)x(\d+) for (\d+)x(\d+) at screen "
                        r"\((-?\d+),(-?\d+)\)",
                        pix_text,
                    )
                    if shot_info:
                        img_w, img_h, scr_w, scr_h, origin_x, origin_y = map(
                            int, shot_info.groups()
                        )
                        moved_px, _ = await call(session, "move", x=100, y=100)
                        expected_x = origin_x + round(100 * scr_w / img_w)
                        expected_y = origin_y + round(100 * scr_h / img_h)
                        pointer = re.search(
                            r"pointer at screen \((-?\d+),(-?\d+)\)", moved_px
                        )
                        mapped = False
                        if pointer:
                            px, py = map(int, pointer.groups())
                            mapped = (
                                abs(px - expected_x) <= 2
                                and abs(py - expected_y) <= 2
                            )
                        record(
                            "move (screenshot mapping)",
                            mapped,
                            f"{moved_px} expected ({expected_x},{expected_y})",
                        )
                    else:
                        record(
                            "move (screenshot mapping)", False,
                            "no screenshot header",
                        )

                    # --- affordance probe + action receipts --------------------
                    button_point = image_point(pix_text, pix_reply, "Test Button")
                    if button_point:
                        probed, _ = await call(
                            session, "probe", x=button_point[0], y=button_point[1]
                        )
                        record(
                            "probe (cursor + element + hint)",
                            "cursor:" in probed
                            and "element: Button 'Test Button'" in probed
                            and "hint:" in probed,
                            probed.replace("\n", " | ")[:130],
                        )
                    else:
                        record(
                            "probe (cursor + element + hint)", False,
                            "Test Button point not found",
                        )

                    radio_point = image_point(pix_text, pix_reply, "Jupiter")
                    if radio_point:
                        radio_click, _ = await call(
                            session, "click", x=radio_point[0], y=radio_point[1]
                        )
                        radio_receipt = radio_click.split("receipt:", 1)[-1].strip()
                        record(
                            "click receipt (visible change)",
                            "receipt:" in radio_click
                            and "changed" in radio_receipt
                            and "no visible change" not in radio_receipt,
                            radio_receipt[:110] if radio_receipt else "no receipt",
                        )
                    else:
                        record(
                            "click receipt (visible change)", False,
                            "Jupiter point not found",
                        )

                    image_bounds = image_size(pix_reply)
                    if image_bounds:
                        # A click on the empty form background is a canvas-like
                        # target: no UIA action, so the receipt also reads the
                        # panel tree for a selection readout. Pick a point in
                        # the empty strip below the tabs (proportional, so a DPI
                        # change keeps it off the controls).
                        empty_x = int(image_bounds[0] * 0.61)
                        empty_y = int(image_bounds[1] * 0.94)
                        await call(session, "explore", window=uia_title, max_items=600)
                        background_replies = []
                        for _attempt in range(3):
                            background_reply, _ = await call(
                                session, "click", x=empty_x, y=empty_y
                            )
                            background_replies.append(background_reply)
                        first_receipt = background_replies[0].split("receipt:", 1)[-1]
                        last_receipt = background_replies[-1]
                        record(
                            "click receipt (canvas panel delta)",
                            "panel/control" in first_receipt
                            and "no visible change" in first_receipt,
                            first_receipt.strip()[:110]
                            if first_receipt.strip()
                            else "no receipt",
                        )
                        record(
                            "receipt warning after 3 no-op actions",
                            "WARNING" in last_receipt
                            and "verified actions changed nothing" in last_receipt,
                            last_receipt.splitlines()[-1][:110],
                        )
                    else:
                        record(
                            "click receipt (canvas panel delta)", False,
                            "no screenshot image",
                        )
                        record(
                            "receipt warning after 3 no-op actions", False,
                            "no screenshot image",
                        )

                    before, _ = await call(session, "list_windows")
                    before_rect = window_rect(before, uia_title)
                    await call(
                        session, "drag", x1=400, y1=8, x2=440, y2=38,
                        duration=0.4,
                    )
                    await asyncio.sleep(0.6)
                    after, _ = await call(session, "list_windows")
                    after_rect = window_rect(after, uia_title)
                    record(
                        "drag (pixel, window move)",
                        before_rect is not None
                        and after_rect is not None
                        and after_rect[0] >= before_rect[0] + 20
                        and after_rect[1] >= before_rect[1] + 15,
                        f"{before_rect} -> {after_rect}",
                    )
                    await call(
                        session, "window_action", title=uia_title,
                        action="move", x=80, y=80,
                    )
                    await asyncio.sleep(0.4)
                    await call(
                        session, "snapshot", window=uia_title, max_items=20,
                        screenshot=True, annotate=False,
                    )
                    await call(session, "move", x=400, y=8)
                    down_btn, _ = await call(
                        session, "mouse_button", action="down", button="left"
                    )
                    await call(session, "move", x=430, y=20, duration=0.3)
                    up_btn, _ = await call(
                        session, "mouse_button", action="up", button="left"
                    )
                    await asyncio.sleep(0.6)
                    after2, _ = await call(session, "list_windows")
                    after2_rect = window_rect(after2, uia_title)
                    record(
                        "mouse_button drag",
                        down_btn.startswith("left mouse button down")
                        and up_btn.startswith("left mouse button up")
                        and after2_rect is not None
                        and after2_rect[0] >= 100
                        and after2_rect[1] >= 90,
                        f"{after2_rect}",
                    )
                    await call(
                        session, "window_action", title=uia_title,
                        action="move", x=80, y=80,
                    )

                    paused, _ = await call(session, "pause", action="on")
                    paused_explore, _ = await call(
                        session, "explore", window=uia_title
                    )
                    record(
                        "pause allows explore",
                        not paused_explore.startswith("PAUSED")
                        and "actions (visible):" in paused_explore,
                        paused_explore.splitlines()[0][:100]
                        if paused_explore
                        else "no text",
                    )
                    paused_failures = []
                    for tool, args in MUTATING_CALLS.items():
                        reply, _ = await call(session, tool, **args)
                        if not reply.startswith("PAUSED"):
                            paused_failures.append(f"{tool}={reply[:40]}")
                    resumed, _ = await call(session, "pause", action="off")
                    record(
                        "pause blocks all mutating tools",
                        paused.startswith("automation paused")
                        and not paused_failures
                        and resumed.startswith("automation running"),
                        f"{len(MUTATING_CALLS)} tools; "
                        + (
                            "all blocked"
                            if not paused_failures
                            else ", ".join(paused_failures)
                        ),
                    )
                    released, _ = await call(session, "release_all")
                    record("release_all", released.startswith("released"), released[:90])

                    if '"tesseract": "not installed' in status:
                        record(
                            "find_text / click_text (OCR)", True,
                            "Tesseract not installed; skipped",
                        )
                    else:
                        ocr_found, _ = await call(
                            session, "find_text", text="Test Button", window=uia_title
                        )
                        ocr_clicked, _ = await call(
                            session, "click_text", text="Test Button", window=uia_title
                        )
                        record(
                            "find_text / click_text (OCR)",
                            "OCR match" in ocr_found
                            and ocr_clicked.startswith("clicked OCR text"),
                            f"{ocr_found.splitlines()[0][:50]} / {ocr_clicked[:50]}",
                        )
            finally:
                await call(
                    session, "close_window", title="Computer-use file dialog", wait=0.5
                )
                await call(session, "close_window", title=uia_title, wait=2)
                if uia_proc.poll() is None:
                    uia_proc.terminate()
                    try:
                        uia_proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        uia_proc.kill()
                try:
                    os.remove(uia_state)
                except OSError:
                    pass

            # --- launch with arguments + wait_for_window ------------------------
            # Starting a console app used to inherit the MCP server's stdio pipes
            # and stall; this exercises the detached launch path end to end.
            scratch2 = os.path.join(
                tempfile.gettempdir(), f"opencode-launch-{uuid.uuid4().hex[:8]}.txt"
            )
            title2 = f"Computer-use launch {uuid.uuid4().hex[:6]}"
            try:
                launched, _ = await call(
                    session,
                    "launch",
                    target=sys.executable,
                    arguments=f'"{editor}" "{scratch2}" "{title2}"',
                    wait=0.3,
                    wait_for=title2,
                    timeout=10,
                )
                appeared = launched.startswith("launched ") and "window appeared:" in launched
                record("launch (args + wait_for)", appeared, launched[:90])
                if appeared:
                    closed2, _ = await call(
                        session, "close_window", title=title2, wait=4
                    )
                    record(
                        "launch window closes",
                        closed2.startswith("ok: "),
                        closed2[:80],
                    )
            finally:
                await call(session, "close_window", title=title2)
                try:
                    os.remove(scratch2)
                except OSError:
                    pass

            # --- canvas-style apps declare their weakness ----------------------
            # The same fixture with a design-app title must be identified as a
            # canvas surface, and explore must state the limitation instead of
            # pretending the painted document is addressable.
            canvas_state = os.path.join(
                tempfile.gettempdir(), f"opencode-canvas-{uuid.uuid4().hex[:8]}.txt"
            )
            canvas_title = f"Canva design {uuid.uuid4().hex[:6]}"
            canvas_proc = subprocess.Popen(
                [
                    "powershell.exe", "-NoProfile", "-STA",
                    "-ExecutionPolicy", "Bypass", "-File",
                    uia_script, canvas_title, canvas_state,
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            try:
                canvas_waited, _ = await call(
                    session, "wait_for_window", title=canvas_title, timeout=20
                )
                if canvas_waited.startswith("appeared after"):
                    canvas_text, _ = await call(
                        session, "explore", window=canvas_title, max_items=250
                    )
                    record(
                        "explore detects canvas-style surface",
                        "capability: canvas-style surface" in canvas_text
                        and "known design app: canva" in canvas_text
                        and "weakness:" in canvas_text
                        and "ask whether to continue" in canvas_text,
                        next(
                            (
                                line
                                for line in canvas_text.splitlines()
                                if line.startswith("capability:")
                            ),
                            "missing",
                        )[:110],
                    )
                else:
                    record(
                        "explore detects canvas-style surface", False,
                        canvas_waited[:90],
                    )
            finally:
                await call(session, "close_window", title=canvas_title, wait=2)
                if canvas_proc.poll() is None:
                    canvas_proc.terminate()
                    try:
                        canvas_proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        canvas_proc.kill()
                try:
                    os.remove(canvas_state)
                except OSError:
                    pass

    # --- read-only policy: a second server process, same runtime -----------
    ro_env = {
        **os.environ,
        "COMPUTER_USE_SESSION_TOKEN": "selftest-ro",
        "COMPUTER_USE_READ_ONLY": "1",
        "COMPUTER_USE_KNOWLEDGE_DIR": knowledge_dir,
    }
    ro_params = StdioServerParameters(
        command=sys.executable, args=[SERVER], env=ro_env, cwd=ROOT
    )
    async with stdio_client(ro_params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            status, _ = await call(session, "runtime_status")
            record("read-only status", '"read_only": true' in status)

            allowed, _ = await call(
                session, "find_elements", query="anything", window="__missing_window__"
            )
            record(
                "read-only inspection allowed",
                not allowed.startswith("BLOCKED")
                and allowed.startswith("find_elements:"),
                allowed[:90],
            )

            ro_explore, _ = await call(
                session, "explore", window="__missing_window__"
            )
            record(
                "read-only explore allowed",
                not ro_explore.startswith("BLOCKED")
                and ro_explore.startswith("explore:"),
                ro_explore[:90],
            )

            clipboard_get, _ = await call(session, "clipboard", action="get")
            record(
                "read-only clipboard get",
                clipboard_get.startswith("clipboard ("),
                clipboard_get.splitlines()[0][:90] if clipboard_get else "no text",
            )

            ro_knowledge, _ = await call(session, "knowledge", action="list")
            record(
                "read-only knowledge read",
                ro_knowledge.startswith("knowledge"),
                ro_knowledge.splitlines()[0][:90] if ro_knowledge else "no text",
            )

            ro_failures = []
            for tool, args in MUTATING_CALLS.items():
                reply, _ = await call(session, tool, **args)
                if not reply.startswith("BLOCKED"):
                    ro_failures.append(f"{tool}={reply[:40]}")
            record(
                "read-only blocks all mutating tools",
                not ro_failures,
                f"{len(MUTATING_CALLS)} tools; "
                + ("all blocked" if not ro_failures else ", ".join(ro_failures)),
            )

    # --- isolated internals: audit rotation and launcher lease ------------
    clean_env = {
        key: value
        for key, value in os.environ.items()
        if key != "COMPUTER_USE_PARENT_PID"
    }
    audit_dir = tempfile.mkdtemp(prefix="opencode-audit-")
    audit_path = os.path.join(audit_dir, "actions.log")
    try:
        audit_run = subprocess.run(
            [sys.executable, "-c", AUDIT_ROTATION_PROBE, SERVER, audit_path],
            capture_output=True, text=True, timeout=90, env=clean_env,
        )
        audit_out = (audit_run.stdout + audit_run.stderr).strip()
        record(
            "audit log rotation (isolated)",
            "ROTATED" in audit_out,
            audit_out.splitlines()[-1][:100] if audit_out else "no output",
        )
    except Exception as exc:  # noqa: BLE001
        record(
            "audit log rotation (isolated)", False,
            f"{type(exc).__name__}: {exc}",
        )
    finally:
        shutil.rmtree(audit_dir, ignore_errors=True)

    helper = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        lease_run = subprocess.run(
            [sys.executable, "-c", LEASE_DETACH_PROBE, SERVER, str(helper.pid)],
            capture_output=True, text=True, timeout=90, env=clean_env,
        )
        lease_out = (lease_run.stdout + lease_run.stderr).strip()
        record(
            "launcher lease detach (isolated)",
            "ALIVE" in lease_out and "DETACHED" in lease_out,
            " / ".join(lease_out.splitlines()[-2:])[:120]
            if lease_out
            else "no output",
        )
    except Exception as exc:  # noqa: BLE001
        record(
            "launcher lease detach (isolated)", False,
            f"{type(exc).__name__}: {exc}",
        )
    finally:
        if helper.poll() is None:
            helper.kill()
        try:
            helper.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass

    shutil.rmtree(knowledge_dir, ignore_errors=True)

    failed = [name for name, ok, _ in results if not ok]
    if failed:
        print(f"\nSELFTEST: FAILED ({', '.join(failed)}) - {len(results)} checks")
        return 1
    print(f"\nSELFTEST: OK - {len(results)} checks")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
