#!/usr/bin/env python3
"""Live AT-SPI self-test: drive a real GTK3 window through the MCP element tools.

Start the accessibility bus first, e.g. inside an X11 session:

  dbus-run-session -- bash -c '
    /usr/libexec/at-spi-bus-launcher --launch-immediately &
    sleep 1
    gdbus call --session --dest org.a11y.Bus --object-path /org/a11y/bus \
      --method org.freedesktop.DBus.Properties.Set org.a11y.Status IsEnabled "<true>"
    python3 scripts/selftest_atspi_linux.py --require
  '

The script launches its own GTK3 fixture window, talks to the Linux MCP server
over stdio, and verifies explore/ui_tree/find_elements/snapshot/probe plus every
element tool (click, invoke, set text, read, state, select, table, menu, file
dialog, drag, scroll into view, highlight, waits). Without a usable AT-SPI bus
or GTK3/PyGObject it prints a skip line and exits 0 unless --require is passed.
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
SERVER = HERE / "computer_use_mcp_linux.py"
TITLE = "AT-SPI Fixture"
FIXTURE_SOURCE = r'''#!/usr/bin/env python3
import sys
import gi

gi.require_version("Gtk", "3.0")
from gi.repository import Gtk


class Fixture(Gtk.Window):
    def __init__(self):
        super().__init__(title="AT-SPI Fixture")
        self.set_default_size(460, 430)
        self.set_position(Gtk.WindowPosition.CENTER)
        self.clicks = 0
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        box.set_border_width(10)
        self.add(box)

        menubar = Gtk.MenuBar()
        file_item = Gtk.MenuItem(label="File")
        menu = Gtk.Menu()
        apply_item = Gtk.MenuItem(label="Apply menu")
        apply_item.connect("activate", self.on_apply)
        quit_item = Gtk.MenuItem(label="Quit")
        quit_item.connect("activate", lambda *_: Gtk.main_quit())
        menu.append(apply_item)
        menu.append(quit_item)
        file_item.set_submenu(menu)
        menubar.append(file_item)
        box.add(menubar)

        self.label = Gtk.Label(label="Status: idle")
        self.label.get_accessible().set_name("Status label")
        box.add(self.label)

        self.entry = Gtk.Entry()
        self.entry.get_accessible().set_name("Name entry")
        box.add(self.entry)

        self.secret = Gtk.Entry()
        self.secret.set_visibility(False)
        self.secret.get_accessible().set_name("Secret entry")
        box.add(self.secret)

        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.combo = Gtk.ComboBoxText()
        for item in ("Alpha", "Beta", "Gamma"):
            self.combo.append_text(item)
        self.combo.set_active(0)
        self.combo.get_accessible().set_name("Mode combo")
        row.add(self.combo)
        self.check = Gtk.CheckButton(label="Enable notifications")
        row.add(self.check)
        box.add(row)

        self.store = Gtk.ListStore(str, str)
        for pair in (("Alpha", "1"), ("Beta", "2"), ("Gamma", "3")):
            self.store.append(list(pair))
        self.tree = Gtk.TreeView(model=self.store)
        for index, title in enumerate(("Name", "Value")):
            column = Gtk.TreeViewColumn(title, Gtk.CellRendererText(), text=index)
            self.tree.append_column(column)
        self.tree.get_accessible().set_name("Data table")
        box.add(self.tree)

        buttons = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.apply = Gtk.Button(label="Apply")
        self.apply.get_accessible().set_name("Apply")
        self.apply.connect("clicked", self.on_apply)
        buttons.add(self.apply)

        self.reveal = Gtk.Button(label="Reveal")
        self.reveal.connect("clicked", self.on_reveal)
        buttons.add(self.reveal)

        self.hidden = Gtk.Button(label="Hidden action")
        self.hidden.set_no_show_all(True)
        self.hidden.connect("clicked", lambda *_: self.label.set_text("Status: hidden clicked"))
        buttons.add(self.hidden)

        self.save = Gtk.Button(label="Save As...")
        self.save.connect("clicked", self.on_save)
        buttons.add(self.save)

        self.quit_btn = Gtk.Button(label="Quit")
        self.quit_btn.connect("clicked", lambda *_: Gtk.main_quit())
        buttons.add(self.quit_btn)
        box.add(buttons)

    def on_apply(self, *_):
        self.clicks += 1
        name = self.entry.get_text()
        self.label.set_text("Status: applied " + name)
        print("APPLIED", self.clicks, repr(name), "combo=" + self.combo.get_active_text(),
              "notify=" + str(self.check.get_active()), flush=True)

    def on_reveal(self, *_):
        self.hidden.show()
        print("REVEALED", flush=True)

    def on_save(self, *_):
        dialog = Gtk.FileChooserDialog(
            title="Save Test File", transient_for=self, action=Gtk.FileChooserAction.SAVE
        )
        dialog.add_buttons("_Cancel", Gtk.ResponseType.CANCEL, "_Save", Gtk.ResponseType.ACCEPT)
        dialog.set_do_overwrite_confirmation(False)
        dialog.set_current_name("untitled.txt")

        def on_response(dlg, response):
            if response == Gtk.ResponseType.ACCEPT:
                print("SAVED", dlg.get_filename(), flush=True)
            else:
                print("SAVE_CANCELLED", flush=True)
            dlg.destroy()

        dialog.connect("response", on_response)
        dialog.show_all()


if __name__ == "__main__":
    win = Fixture()
    win.connect("destroy", Gtk.main_quit)
    win.show_all()
    print("XID", hex(win.get_window().get_xid()), flush=True)
    Gtk.main()
'''

RESULTS: list[tuple[str, bool, str]] = []


def record(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((name, ok, detail))
    mark = "ok" if ok else "!!"
    print(f"  [{mark}] {name}" + (f" - {detail}" if detail else ""), flush=True)


def _gtk_python() -> str | None:
    for name in ("python3", "/usr/bin/python3"):
        path = shutil.which(name) or (name if os.path.exists(name) else None)
        if not path:
            continue
        try:
            done = subprocess.run(
                [path, "-c",
                 "import gi; gi.require_version('Gtk','3.0'); from gi.repository import Gtk"],
                capture_output=True, text=True, timeout=30,
            )
        except Exception:
            continue
        if done.returncode == 0:
            return path
    return None


def _atspi_available() -> tuple[bool, str]:
    try:
        done = subprocess.run(
            [sys.executable, "-c",
             "import sys; sys.path.insert(0, %r); import atspi_linux as a; "
             "print(repr(a.available()))" % str(HERE)],
            capture_output=True, text=True, timeout=20,
        )
        return "True" in (done.stdout or ""), (done.stdout or done.stderr).strip()[:120]
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {exc}"


def _try_start_bus() -> None:
    """Best effort: launch the AT-SPI bus and enable it for this D-Bus session."""
    launcher = next(
        (path for path in ("/usr/libexec/at-spi-bus-launcher",
                           "/usr/lib/at-spi2-core/at-spi-bus-launcher")
         if os.path.exists(path)),
        None,
    )
    if launcher:
        try:
            subprocess.Popen([launcher, "--launch-immediately"],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True)
        except Exception:
            pass
    if shutil.which("gdbus"):
        try:
            subprocess.run(
                ["gdbus", "call", "--session", "--dest", "org.a11y.Bus",
                 "--object-path", "/org/a11y/bus", "--method",
                 "org.freedesktop.DBus.Properties.Set", "org.a11y.Status",
                 "IsEnabled", "<true>"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10,
            )
        except Exception:
            pass
    time.sleep(1.2)


async def run_live(fixture_python: str, work_dir: str) -> None:
    from PIL import Image
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    fixture_path = os.path.join(work_dir, "atspi_fixture.py")
    with open(fixture_path, "w", encoding="utf-8") as handle:
        handle.write(FIXTURE_SOURCE)
    env = dict(os.environ)
    env["COMPUTER_USE_SESSION_TOKEN"] = "selftest-atspi"
    env["COMPUTER_USE_PARENT_PID"] = str(os.getpid())
    env.pop("COMPUTER_USE_READ_ONLY", None)
    env.pop("COMPUTER_USE_NO_ATSPI", None)
    params = StdioServerParameters(command=sys.executable, args=[str(SERVER)], env=env)

    fixture = subprocess.Popen(
        [fixture_python, fixture_path],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        start_new_session=True,
    )
    lines: list[str] = []
    stderr_lines: list[str] = []

    def _pump(stream, sink: list[str]) -> None:
        try:
            for line in iter(stream.readline, ""):
                sink.append(line.rstrip("\n"))
        except Exception:
            pass

    threading.Thread(target=_pump, args=(fixture.stdout, lines), daemon=True).start()
    threading.Thread(target=_pump, args=(fixture.stderr, stderr_lines), daemon=True).start()
    deadline = time.monotonic() + 12
    while time.monotonic() < deadline and not any(line.startswith("XID") for line in lines):
        if fixture.poll() is not None:
            break
        await asyncio.sleep(0.1)

    async def wait_until(predicate, timeout: float = 6.0) -> bool:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if predicate():
                return True
            await asyncio.sleep(0.2)
        return predicate()

    try:
        async with stdio_client(params) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream) as session:
                await asyncio.wait_for(session.initialize(), timeout=30)

                async def call(tool: str, args: dict | None = None, timeout: float = 60) -> tuple[str, list]:
                    reply = await asyncio.wait_for(session.call_tool(tool, args or {}), timeout=timeout)
                    text = " ".join(getattr(block, "text", "") for block in reply.content
                                    if hasattr(block, "text"))
                    return text, list(reply.content)

                def image_size(content) -> tuple[int, int] | None:
                    image = next((b for b in content if type(b).__name__ == "ImageContent"), None)
                    if image is None:
                        return None
                    return Image.open(io.BytesIO(base64.b64decode(image.data))).size

                def as_json(text: str):
                    try:
                        return json.loads(text)
                    except Exception:
                        return {}

                # Doctor + window presence.
                status_text, _ = await call("runtime_status")
                status = as_json(status_text)
                doctor = status.get("doctor", {}) if isinstance(status, dict) else {}
                record("AT-SPI: runtime_status doctor reports accessible bus",
                       doctor.get("atspi", {}).get("available") is True
                       and status.get("session_token") == "active",
                       json.dumps(doctor.get("atspi", {}))[:110])

                text, _ = await call("wait_for_window", {"title": TITLE, "timeout": 15})
                record("AT-SPI: GTK fixture window is listed",
                       text.startswith("appeared after") and TITLE in text, text[:110])

                # explore / ui_tree / find_elements
                text, _ = await call("explore", {"window": TITLE, "max_items": 400})
                record("AT-SPI: explore includes the accessibility tree",
                       "accessibility tree (AT-SPI" in text and "Name entry" in text
                       and "backend:" in text and "Apply" in text,
                       next((line for line in text.splitlines() if "accessibility tree" in line), text[:90]))

                text, _ = await call("ui_tree", {"title": TITLE, "max_items": 400})
                record("AT-SPI: ui_tree lists eN controls",
                       text.startswith("ui_tree") and "[e" in text
                       and "push button" in text and "'Apply'" in text,
                       next((line for line in text.splitlines() if "[e" in line), text[:90]))

                text, _ = await call("find_elements", {"query": "Apply", "window": TITLE})
                record("AT-SPI: find_elements finds Apply",
                       text.startswith("find_elements:") and "'Apply'" in text
                       and "push button" in text, text[:110])

                # read_element / set_element_text
                text, _ = await call("read_element", {"target": "Name entry", "window": TITLE})
                info = as_json(text)
                record("AT-SPI: read_element reports Name entry",
                       info.get("name") == "Name entry" and "text" in str(info.get("role", "")).lower(),
                       text[:110].replace("\n", " "))

                text, _ = await call("set_element_text", {
                    "target": "Name entry", "text": "Ada Lovelace", "window": TITLE})
                record("AT-SPI: set_element_text writes Name entry",
                       text.startswith("set text on") and "Ada Lovelace" in text, text[:110])

                text, _ = await call("read_element", {"target": "Name entry", "window": TITLE})
                record("AT-SPI: read_element returns the new value",
                       as_json(text).get("value") == "Ada Lovelace", text[:110].replace("\n", " "))

                # password field protection
                text, _ = await call("read_element", {"target": "Secret entry", "window": TITLE})
                info = as_json(text)
                record("AT-SPI: password field value is redacted",
                       info.get("value_redacted") is True and info.get("value") is None,
                       text[:110].replace("\n", " "))
                text, _ = await call("set_element_text", {
                    "target": "Secret entry", "text": "hunter2", "window": TITLE})
                record("AT-SPI: set_element_text refuses password fields",
                       "password field" in text.lower() and "hunter2" not in text,
                       text[:100])

                # get_element_state / invoke_element / click_element
                text, _ = await call("get_element_state", {
                    "target": "Enable notifications", "window": TITLE})
                state = as_json(text)
                record("AT-SPI: get_element_state reads unchecked check box",
                       state.get("checkable") is True and state.get("checked") is False
                       and state.get("enabled") is True, text[:110].replace("\n", " "))

                text, _ = await call("invoke_element", {
                    "target": "Enable notifications", "window": TITLE})
                invoke_ok = text.startswith("performed")
                text2, _ = await call("get_element_state", {
                    "target": "Enable notifications", "window": TITLE})
                record("AT-SPI: invoke_element toggles the check box",
                       invoke_ok and as_json(text2).get("checked") is True,
                       f"{text[:70]} | {text2[:70].replace(chr(10), ' ')}")

                text, _ = await call("invoke_element", {"target": "Apply", "window": TITLE})
                applied = await wait_until(
                    lambda: any(line.startswith("APPLIED 1") for line in lines), 5.0)
                label_text, _ = await call("read_element", {"target": "Status label", "window": TITLE})
                record("AT-SPI: invoke_element activates Apply and updates the label",
                       text.startswith("performed") and applied
                       and "applied Ada Lovelace" in label_text,
                       f"{text[:60]} | {lines[-1] if lines else ''}")

                text, _ = await call("click_element", {"target": "Apply", "window": TITLE})
                clicked = await wait_until(
                    lambda: any(line.startswith("APPLIED 2") for line in lines), 5.0)
                record("AT-SPI: click_element clicks Apply bounds",
                       text.startswith("left clicked") or "clicked" in text.splitlines()[0]
                       and "at screen" in text, f"{text[:90]} | {lines[-1] if lines else ''}")
                record("AT-SPI: click_element delivered the click",
                       clicked, lines[-1] if lines else "(no APPLIED 2 line)")

                # select_element on the combo box
                text, _ = await call("select_element", {
                    "target": "Mode combo", "item_text": "Beta", "window": TITLE})
                select_ok = text.startswith("selected")
                combo_text, _ = await call("read_element", {"target": "Mode combo", "window": TITLE})
                record("AT-SPI: select_element chooses Beta in the combo box",
                       select_ok and ("Beta" in combo_text or "Beta" in text),
                       f"{text[:80]} | {combo_text[:80].replace(chr(10), ' ')}")

                # read_table
                text, _ = await call("read_table", {
                    "target": "Data table", "window": TITLE, "format": "tsv"})
                record("AT-SPI: read_table extracts tree table rows as TSV",
                       "row(s) x 2 column(s)" in text and "Alpha\t1" in text
                       and "Gamma\t3" in text, text.replace("\n", " | ")[:110])
                text, _ = await call("read_table", {
                    "target": "Data table", "window": TITLE, "format": "json"})
                table = as_json(text)
                record("AT-SPI: read_table JSON has three rows",
                       isinstance(table.get("data"), list) and len(table["data"]) == 3,
                       text[:90].replace("\n", " "))

                # snapshot + probe
                text, content = await call("snapshot", {"window": TITLE, "max_width": 900})
                size = image_size(content)
                record("AT-SPI: snapshot returns image + tree summary",
                       size is not None and "accessibility tree (AT-SPI" in text
                       and "annotated" in text,
                       f"{size} {text.splitlines()[-1][:80]}" if size else text[:90])

                bounds_text, _ = await call("read_element", {"target": "Apply", "window": TITLE})
                bounds = as_json(bounds_text).get("bounds")
                snapshot_rect = re.search(
                    r"at screen \((\d+),(\d+)\) - use this image's coordinates", text)
                ok_probe = False
                probe_detail = "no bounds/origin"
                if bounds and snapshot_rect and size:
                    left, top = int(snapshot_rect.group(1)), int(snapshot_rect.group(2))
                    screen_w = int(re.search(r"for (\d+)x(\d+) at screen", text).group(1))
                    scale_x = size[0] / float(screen_w) if screen_w else 1.0
                    cx = int(round((int(bounds[0]) + int(bounds[2]) // 2 - left) * scale_x))
                    cy = int(round((int(bounds[1]) + int(bounds[3]) // 2 - top) * scale_x))
                    probe_text, _ = await call("probe", {"x": cx, "y": cy})
                    ok_probe = "element: e" in probe_text and "push button" in probe_text
                    probe_detail = probe_text.replace("\n", " | ")[:140]
                record("AT-SPI: probe reports the element under the pointer",
                       ok_probe, probe_detail)

                # scroll_into_view / highlight_element
                text, _ = await call("scroll_into_view", {"target": "Apply", "window": TITLE})
                record("AT-SPI: scroll_into_view reports visible elements",
                       "already visible" in text, text[:100])
                text, _ = await call("highlight_element", {"target": "Apply", "window": TITLE})
                record("AT-SPI: highlight_element reports a box or fallback",
                       text.startswith("highlighted") or "overlay unavailable" in text,
                       text[:110])

                # drag_element
                text, _ = await call("drag_element", {
                    "source": "Status label", "destination": "Quit", "window": TITLE,
                    "duration": 0.2})
                record("AT-SPI: drag_element drags between two elements",
                       text.startswith("dragged") and "Status label" in text
                       and "'Quit'" in text, text.splitlines()[0][:120])

                # wait_for_element / waits
                text, _ = await call("wait_for_element", {
                    "target": "Quit", "window": TITLE, "state": "appear", "timeout": 3})
                record("AT-SPI: wait_for_element finds an existing element",
                       text.startswith("appeared after"), text[:100])
                text, _ = await call("wait_for_element", {
                    "target": "__absent_control__", "window": TITLE, "state": "close",
                    "timeout": 1})
                record("AT-SPI: wait_for_element close accepts never-present element",
                       text.startswith("already closed"), text[:110])
                text, _ = await call("wait_for_idle", {
                    "window": TITLE, "idle_ms": 300, "timeout": 6, "include_tree": True})
                record("AT-SPI: wait_for_idle watches the accessibility tree",
                       text.startswith("idle after") and "accessibility tree stable" in text,
                       text[:110])

                # dynamic element: reveal a hidden button, wait for it, click it
                text, _ = await call("click_element", {"target": "Reveal", "window": TITLE})
                text, _ = await call("wait_for_element", {
                    "target": "Hidden action", "window": TITLE, "state": "appear", "timeout": 4})
                record("AT-SPI: wait_for_element sees a newly shown control",
                       text.startswith("appeared after") and "Hidden action" in text, text[:110])
                text, _ = await call("invoke_element", {
                    "target": "Hidden action", "window": TITLE})
                label_text, _ = await call("read_element", {"target": "Status label", "window": TITLE})
                record("AT-SPI: newly shown control is actionable",
                       text.startswith("performed") and "hidden clicked" in label_text,
                       f"{text[:60]} | {label_text[:70].replace(chr(10), ' ')}")

                # stale target refusal
                text, _ = await call("click_element", {"target": "e99999", "window": TITLE})
                record("AT-SPI: unknown eN returns REFUSED[stale_target]",
                       text.startswith("REFUSED[stale_target]"), text[:100])

                # menu
                text, _ = await call("menu", {"path": "File > Apply menu", "window": TITLE})
                menu_applied = await wait_until(
                    lambda: any(line.startswith("APPLIED 3") for line in lines), 4.0)
                record("AT-SPI: menu activates File > Apply menu",
                       text.startswith("menu:") and "Apply menu" in text and menu_applied,
                       f"{text[:80]} | {lines[-1] if lines else ''}")

                # file_dialog: open Save As dialog, fill without confirming, cancel
                await call("invoke_element", {"target": "Save As...", "window": TITLE})
                dialog_text, _ = await call("wait_for_window", {
                    "title": "Save Test File", "timeout": 8})
                dialog_ok = dialog_text.startswith("appeared after")
                fill_text = ""
                if dialog_ok:
                    fill_text, _ = await call("file_dialog", {
                        "path": os.path.join(work_dir, "selftest-file.txt"),
                        "action": "save", "window": "Save Test File", "confirm": False})
                    await call("invoke_element", {"target": "Cancel", "window": "Save Test File"})
                    await call("wait_for_window", {
                        "title": "Save Test File", "state": "close", "timeout": 5})
                record("AT-SPI: file_dialog fills the save dialog name field",
                       dialog_ok and fill_text.startswith("filled")
                       and "selftest-file.txt" in fill_text
                       and "not confirmed" in fill_text,
                       f"{dialog_text[:50]} | {fill_text[:90]}")

                # bounded hold reporting over live tools
                text, _ = await call("key_down", {"keys": "shift"})
                status_text, _ = await call("runtime_status")
                hold_active = bool(as_json(status_text).get("hold", {}).get("active"))
                released, _ = await call("release_all")
                status_text, _ = await call("runtime_status")
                hold_after = bool(as_json(status_text).get("hold", {}).get("active"))
                record("AT-SPI: bounded hold is reported and released",
                       text.startswith("holding") and hold_active
                       and released.startswith("released") and not hold_after,
                       f"{text[:40]} | active={hold_active} -> {hold_after}")

                # close via AT-SPI-aware close_window (X11 EWMH for the GTK window)
                text, _ = await call("close_window", {"title": TITLE, "wait": 3})
                record("AT-SPI: close_window closes the GTK fixture",
                       text.startswith("ok: closed:") or text.startswith("ok: closed"),
                       text[:100])
    finally:
        try:
            if fixture.poll() is None:
                os.killpg(os.getpgid(fixture.pid), signal.SIGTERM)
                fixture.wait(timeout=3)
        except Exception:
            try:
                fixture.kill()
            except Exception:
                pass
        if stderr_lines and any("Traceback" in line for line in stderr_lines):
            print("  fixture stderr:", " | ".join(stderr_lines[-5:])[:400], flush=True)


def main() -> int:
    require = "--require" in sys.argv[1:]
    print("  Running Linux AT-SPI live self-test (GTK3 fixture)", flush=True)
    if not (os.environ.get("DISPLAY") or "").strip():
        print("  [--] AT-SPI live checks skipped (DISPLAY is not set).", flush=True)
        return 1 if require else 0
    if not os.environ.get("DBUS_SESSION_BUS_ADDRESS"):
        print("  [--] AT-SPI live checks skipped (no D-Bus session bus; run under dbus-run-session).",
              flush=True)
        return 1 if require else 0
    fixture_python = _gtk_python()
    if not fixture_python:
        print("  [--] AT-SPI live checks skipped (python3 + PyGObject GTK3 is not installed).",
              flush=True)
        return 1 if require else 0
    ok, detail = _atspi_available()
    if not ok:
        _try_start_bus()
        ok, detail = _atspi_available()
    if not ok:
        print(f"  [--] AT-SPI live checks skipped (accessibility bus unavailable: {detail}).",
              flush=True)
        return 1 if require else 0
    work_dir = tempfile.mkdtemp(prefix="cu-atspi-selftest-")
    try:
        asyncio.run(asyncio.wait_for(run_live(fixture_python, work_dir), timeout=240))
    except Exception as exc:  # noqa: BLE001
        record("AT-SPI live checks completed", False, f"{type(exc).__name__}: {exc}")
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)
    passed = sum(1 for _, ok_item, _ in RESULTS if ok_item)
    total = len(RESULTS)
    failed = [name for name, ok_item, _ in RESULTS if not ok_item]
    print("", flush=True)
    print(f"  {passed}/{total} AT-SPI checks passed."
          + (f" Failed: {', '.join(failed)}" if failed else ""), flush=True)
    return 0 if total > 0 and passed == total else 1


if __name__ == "__main__":
    raise SystemExit(main())
