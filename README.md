# OpenCode + Computer Use (session-scoped)

This folder is a **launcher**. On Windows, double-click `Computer-Use.cmd`; on
Linux, run `./Computer-Use.sh` (needs a system `python3` to bootstrap). Either
way OpenCode starts with a computer-use ability attached **to that session
only**. Close OpenCode and the ability is gone — nothing is left enabled
globally.

No global `opencode.json` is edited, no MCP server is registered machine-wide, no
PATH entries are added, and the computer-use runtime stays inside this folder.
OpenCode itself still writes its normal logs, auth and session data under your user
profile, exactly as any OpenCode run does.

---

## What you get

Inside the launched session, OpenCode's agent gets a `computer` tool group. The
fast path is **element-level**: see the window as a list of accessible controls,
then act on them by id/name instead of guessing pixels.

| Tool | What it does |
| --- | --- |
| `explore` | **Best first call for an unfamiliar or multi-step window.** Reports each scrollable pane's scrollbar position, viewport size and estimated extent, then lists visible and off-screen controls, inputs, state and readable text. It never scrolls, ranks actions or suggests a step — the model decides. If content is virtualized or missing from the tree, scroll the pane and call `explore` again. The returned `eN` ids work with the element tools. It also shows `knowledge` notes for the app, the app's executable, and a `capability: canvas-style surface` + `weakness:` warning when the document is a painted canvas (Canva, Figma, Photoshop, ...) rather than addressable controls |
| `snapshot` | **Use when you need pixels or spatial layout.** One call returns the active window, its accessible tree with `eN` ids, and a screenshot. `annotate=true` draws numbered boxes on the image (Set-of-Mark), and controls whose stable automation id differs from their visible label show it as `#AutomationId` |
| `ui_tree`, `find_elements` | Text-only tree and cheap name/type/automation-id search; results carry the same `eN` ids and bounds |
| `click_element`, `invoke_element` | Click or invoke a control by id (`e12`), name (`"Save"`) or automation id; `click_element` accepts `modifiers="ctrl+shift"`, and `invoke_element` uses UI Automation without moving the mouse |
| `drag_element` | Drag from one element to another by id/name (file moves, list/tree reordering), with a guaranteed mouse release |
| `set_element_text`, `read_element`, `get_element_state` | Write/read an edit box, label or list row; `get_element_state` returns enabled/visible/focused/checked/selected/expanded plus the current value |
| `scroll_into_view` | Bring a row in a long list/tree/grid into view using UI Automation `ScrollItem` or the container's `ScrollPattern`; `click_element` and `drag_element` also try it once automatically |
| `select_element` | Choose an item in a combo box, list box, tab strip or menu, including popup/drop-down items, by text |
| `read_table` | Extract headers and rows from a list, tree or grid as TSV/CSV/JSON, with `offset`/`max_rows` for large tables |
| `menu` | Navigate a menu path such as `File > Save As`, including WinForms/Electron menu strips |
| `file_dialog` | Fill and confirm a standard Open/Save/Select-Folder dialog by automation id, so it works on localized Windows |
| `find_text`, `click_text` | Local OCR text search/click on a window or region, returning boxes; requires Tesseract and is skipped cleanly when absent |
| `highlight_element` | Flash a colored rectangle around an element for a visual check without clicking it |
| `screenshot` | Capture a monitor, all monitors, a rectangle (`region`), or one window (even if behind another); optional OCR |
| `click`, `move`, `drag`, `scroll` | Pixel fallback for apps with no useful tree; coordinates come from the last screenshot. `scroll(target=..., window=...)` scrolls a specific pane via `ScrollPattern`, and `scroll(horizontal=true)` goes sideways. `click`, `drag`, `type_text` and `press_keys` return a `receipt:` with the visible change, the changed area, window changes, and (for canvas-like clicks) which panel controls appeared/disappeared |
| `probe` | Hover before committing: reports the cursor shape (hand = clickable, I-beam = editable, resize = movable), the element under the pointer and its supported UIA actions, any tooltip, and the pixels that changed on hover. The only affordance signal in canvas apps |
| `knowledge` | Durable per-app notes (`list`/`read`/`append`/`clear`) stored in `.runtime/knowledge`; `explore` shows notes matching the window title or process name, so discoveries survive sessions. Read works in read-only mode; writes do not |
| `type_text` | Types arbitrary Unicode (emoji, accents, tabs, newlines); non-ASCII text is pasted so diacritics are never dropped, and the clipboard is restored |
| `press_keys`, `key_down`, `key_up`, `hold_key`, `mouse_button` | Key combos (`ctrl+c`, `alt+f4`, `enter`, `win`, ...) and modifier/mouse holds for custom sequences, selections and drags |
| `clipboard` | Get / set / paste clipboard text |
| `list_windows`, `focus_window`, `close_window`, `window_action`, `screen_info` | Window inventory, monitor layout, focus, targeted close (safer than a blind `alt+f4`; exact/active title matches win), and minimize/maximize/restore/move/resize |
| `wait_for_window`, `wait_for_element`, `wait_for_idle`, `wait_for_change` | Wait for a window to appear/close, an element to appear/close/become enabled/disabled, the UI tree to stop changing, or pixels in a window to change — no fixed sleeps |
| `wait`, `launch` | Explicit delay when needed; launch apps with arguments and wait for the new window (not an older window with the same title) |
| `pause`, `release_all` | Freeze automation and release every held key/mouse button; `pause` is also available on the **Ctrl+Alt+F12** hotkey |
| `runtime_status` | Native readiness: screen/monitors, active window, screenshot mapping, OCR, launcher lease, read-only state, pause state, desktop lock/UAC, DPI, held input, audit log, backend/input/capture source, bounded-hold state, doctor report and health checks |

The same 46-tool contract is implemented natively on Linux (`scripts/computer_use_mcp_linux.py`):
a pure-D-Bus AT-SPI2 accessibility tree for the element tools, EWMH/Xlib for
X11/XWayland windows and input, and native Wayland helpers (`wtype`, `dotool`/
`ydotool`, `swaymsg`/`hyprctl`, `grim`/`gnome-screenshot`/`spectacle`) when
running without XWayland. See **Linux: `Computer-Use.sh`** below for the exact
matrix and the optional system packages.

Controls are matched by **accessible name, stable automation id, or `eN` id**, so a
field whose visible label differs from its automation id can still be targeted
directly. On Linux matches use accessible name/role (and `eN` id). `explore` is
the cheapest way to orient yourself; it observes, it does not choose. `snapshot(annotate=true)` is useful when the model needs to reason
about spatial layout.

Multi-monitor is handled natively: `screen_info` shows the physical layout
(`x,y,width,height`; primary first), `screenshot(monitor=0|1|...|-1)` picks a
display, and clicks are translated back to the correct screen, including negative
origins. `window_action` accepts negative `x/y`, so it can move a window onto a
display left of or above the primary. `snapshot(window="Title")` and
`screenshot(window="Title")` target one window. Verified with a 1280x720 primary
and a 3840x2160 secondary at `(-1341,-2160)`.

**OpenCode is the only model in the loop.** There is no second GUI agent, no
delegated "do this whole task" model and no extra API key. Every tool is
deterministic native automation; OpenCode decides and calls them. Optional local
OCR (Tesseract) is text recognition, not another model.

The trade-off is deliberate: a second autonomous GUI agent adds another model,
a grounding endpoint and key management, and duplicates the planning OpenCode
already does. Here OpenCode sees the tree/screenshot, chooses the next native
action and verifies the result — one model, one policy, one audit trail.

### Agent behavior: best route for the task

The launcher injects `scripts\computer-use.instructions.md` into every session
through OpenCode's `instructions` config, using an absolute path so it loads no
matter which project folder you launched from. The guide tells the model to:

- choose the route that is most effective, efficient, appropriate, and safe;
- use the native `computer` tools for visible GUI work, where they act on real
  controls and show the user what happened;
- use normal coding, file, shell, or web tools for code, files, data, research,
  and bulk or API-driven work;
- not force the MCP on non-GUI tasks, and not reflexively write COM/RPA scripts
  for GUI tasks;
- explore an unfamiliar app with a short bounded reconnaissance — `explore` for
  the current state map and scrollbar extents, snapshot/search for pixels and
  detail, tabs, overflow menus, keyboard focus — then form a hypothesis, act,
  and verify;
- continue quizzes, forms, wizards, and other multi-step flows to completion
  instead of stopping at the first obstacle;
- build a one-off presentation in the app UI (the guide includes a PowerPoint
  walkthrough), while allowing a library/API for bulk generation when it is
  clearly better;
- ask before destructive actions the user did not request, and verify every
  meaningful result.

The guide is intentionally not “MCP at all costs.” It says to use the native
tools when they are the best route, and normal tools when they are better.

This is guidance, not enforcement: the MCP server still owns the hard limits
(46 tools, read-only mode, launcher lease, audit log). To check that the guide
and MCP entry are injected without launching OpenCode:

```powershell
.\Computer-Use.cmd -PrintConfig -NoUpdate
```

The session token is redacted in that output.

### How this compares with other computer-use servers

The design borrows the parts that made other projects reliable:

- **Accessibility-tree-first, like Windows-MCP and deploymenttheory/windows-mcp-server.** Stable `eN` ids and `Invoke`/`ValuePattern` actions avoid pixel guessing; `snapshot` combines the tree and a screenshot so the model gets both in one round trip.
- **Explicit element targeting** (`click_element`, `set_element_text`, `read_element`) in the spirit of Playwright MCP's ref-based tools.
- **Wait-for-window/control** instead of fixed sleeps, plus **key/mouse holds** and window actions, matching the action vocabulary of Anthropic's computer-use reference implementation and desktop agents such as UI-TARS.
- **Region and per-window capture** (including windows behind another), so verification does not require rearranging the desktop.

Deliberately *not* included: shell/registry/process-admin tools (dangerous and
outside a computer-use grant), browser-internal APIs (this is app-agnostic), video
recording, and always-on background input. UIA `invoke` already acts without
moving the pointer where the target app supports it.

---

## Run it

```powershell
# double-click, or from a terminal:
.\Computer-Use.cmd

# OpenCode opens in the folder you launched from by default:
cd C:\Users\Admin\projects\demo
& "C:\path\to\Computer-Use.cmd"

# or pick a different project folder / pass normal opencode flags through:
.\Computer-Use.cmd -Directory C:\Users\Admin\projects\demo
.\Computer-Use.cmd --prompt "Open Notepad and type hello"

# switch the OpenCode version explicitly and remember it:
.\Computer-Use.cmd -OpenCodeVersion 2.3.2
```

The first interactive launch asks which OpenCode version to use (see
**OpenCode versions and Computer Use** below), so you do not need to track
upstream releases yourself.

### Linux: `Computer-Use.sh`

`Computer-Use.sh` is the Linux launcher (`scripts/launcher_linux.py`). It
mirrors `Computer-Use.cmd` / `scripts/Start-ComputerUse.ps1` and keeps the same
runtime layout and guarantees:

- Finds or downloads the official Linux binaries (recommended OpenCode 2.5.1
  and uv 0.11.28, x64 or arm64, glibc or musl) into `.runtime/tools`, verifies
  published SHA-256 checksums, and extracts them with Python's `tarfile`. The
  first interactive launch lets you choose the recommended version, a tested
  older version, a detected `opencode` on `PATH`, or a typed version; the
  choice is remembered in `.runtime/tools/opencode-choice.json`. The saved
  choice wins over `PATH`/downloads; `PATH` is only a fallback when the chosen
  download is unavailable.
- Uses uv to create a private uv-managed Python 3.12 in `.runtime/tools/python`
  and an isolated `.runtime/venv` with `mcp>=1.10,<2`, `pillow`, `python-xlib`,
  `mss` and `jeepney>=0.8` (a pure-Python D-Bus client for AT-SPI2). Nothing is
  installed system-wide and no root or sudo is needed.
- Injects the same session-only `computer` MCP server
  (`scripts/computer_use_mcp_linux.py`), agent guide, session token and
  launcher-PID lease through `OPENCODE_CONFIG_CONTENT`, then runs
  `opencode --standalone [Directory] ...` from the project folder.
- Supports the same modes as the Windows launcher:
  `--read-only`, `--no-update`, `--reinstall`, `--selftest`, `--prepare-vendor`,
  `--print-config`, `--status`, `--opencode-version VERSION`,
  `--directory PATH` / `--directory=PATH`,
  `--doctor` (prints the server's native capability JSON) (and the
  Windows-style `-ReadOnly`, `-NoUpdate`, `-Reinstall`, `-SelfTest`,
  `-PrintConfig`, `-Status`, `-OpenCodeVersion VERSION`, `-PrepareVendor`,
  `-Directory PATH`, `-Doctor` aliases).
- Pair mode (`./Computer-Use.sh pair ...`) attaches the Linux MCP server to
  OpenCode's background service at runtime for the launch folder only, exactly
  like `Computer-Use.cmd pair` (including `COMPUTER_USE_PAIR_HOLD_SECONDS`).
- On Linux the bootstrap needs `bash` and a system `python3` (3.9+; only used
  to run the stdlib-only launcher and build the isolated runtime). `curl` is
  optional; Python's `urllib` is the fallback. `git` is used for checkout
  auto-updates and `tar` is not required (`tarfile` extracts the archives).
- Recovery is provided by `scripts/launcher_recover_linux.py` (self-contained
  like `Recover-Launcher.ps1`) with backups under
  `.runtime/backup/local-modifications/<timestamp>/`.

```bash
# run from a terminal inside a graphical X11 or Wayland session
./Computer-Use.sh

# open a specific project folder, or pass normal opencode flags through
./Computer-Use.sh --directory ~/projects/demo
./Computer-Use.sh --prompt "Open Firefox and type hello"

# skip the GitHub check, inspect status, or run the offline checks
./Computer-Use.sh --no-update
./Computer-Use.sh --status
./Computer-Use.sh --selftest

# switch the OpenCode version explicitly and remember it
./Computer-Use.sh --opencode-version 2.3.2

# print native backend readiness as JSON (no token needed)
./Computer-Use.sh --no-update --doctor
```

Linux requirements and limits:

- **Native accessibility tree (AT-SPI2).** The Linux server is a real
  element-level backend, not just pixels: it speaks AT-SPI2 over D-Bus through
  the pure-Python `jeepney` client (no PyGObject/GTK install required) and
  drives GTK/Qt/Electron/Firefox/Chromium windows with the same element tools
  as Windows - `explore`, `snapshot`, `ui_tree`, `find_elements`,
  `click_element`, `invoke_element`, `set_element_text`, `read_element`,
  `get_element_state`, `select_element`, `drag_element`, `scroll_into_view`,
  `read_table`, `menu`, `file_dialog`, `wait_for_element`, `highlight_element`.
  `eN` ids come from the latest observation; stale ids, vanished controls and
  an unreachable accessibility bus return structured refusals
  (`REFUSED[stale_target]`, `REFUSED[atspi_unavailable]`) instead of guessing.
  Password fields are never read or written by element tools. Sessions that
  cannot use AT-SPI (e.g. a headless shell, `COMPUTER_USE_NO_ATSPI=1`) degrade
  cleanly: `explore`/`snapshot` fall back to window details, `knowledge`,
  screenshots and optional OCR, and pixel tools stay available.
- **Backends, chosen automatically and reported in `explore`,
  `runtime_status` and `--doctor`:** `x11` (XTEST `python-xlib` + EWMH, plus
  `mss`/Xlib capture), `xwayland` (same input/capture against XWayland
  windows), or `wayland-native` (compositor helpers below). Force the native
  paths with `COMPUTER_USE_WAYLAND_INPUT=1` / `COMPUTER_USE_WAYLAND_CAPTURE=1`.
- **Native Wayland helpers (optional, never installed by the launcher):**
  `wtype` for typing/text, `dotool` or `ydotool` for keys, pointer movement
  and mouse buttons, `swaymsg` or `hyprctl` for window list/focus/actions,
  and `grim`, `gnome-screenshot` or `spectacle` for capture (native output
  cropping is applied to the requested region). Missing helpers produce
  structured `REFUSED[wayland_*]` results with the install hint instead of
  silent no-ops. On native Wayland the Ctrl+Alt+F12 pause hotkey is not armed
  (there is no X11 root window to grab); the `pause` tool works.
- **Bounded holds on every backend.** `hold_key`, `key_down`,
  `mouse_button(down)` and `drag` arm a watchdog: if a hold is never released
  it auto-releases at `COMPUTER_USE_HOLD_SECONDS` (default 20 s), capped by
  `COMPUTER_USE_HOLD_MAX_SECONDS` (default 60 s), logs
  `hold deadline reached; auto-released ...` and is visible as `hold` in
  `runtime_status`. Re-arming extends the deadline up to the cap. Native
  Wayland pointer holds and long `hold_key` need `dotool`; `ydotool` alone is
  refused with `REFUSED[wayland_hold_unavailable]`.
- **Desktop tools (optional, never installed by the launcher):** `tesseract`
  for local OCR (`find_text`, `click_text`, `screenshot(ocr=true)`), and one of
  `wl-clipboard` (`wl-copy`/`wl-paste`), `xclip` or `xsel` for clipboard
  read/write and non-ASCII paste. Missing tools produce clear degradation
  messages instead of failures.
- **X11 security:** XTEST input injection generally requires being able to
  connect to the X display (local session owner). Flatpak/Snap sandboxes and
  some display managers may restrict access; run the launcher from the same
  graphical session that owns the display. GNOME/KDE global hotkeys may need
  the desktop to allow the root-window grab used for **Ctrl+Alt+F12**; the
  `pause` tool always works. X11/XWayland cannot isolate apps from each other
  (see `SECURITY.md`).
- **Python:** `python3` must exist on the machine to start the shell
  bootstrap. The runtime itself is private and pinned (Python 3.12 via uv);
  package names on Debian/Ubuntu are usually `python3`, and optional desktop
  helpers are `tesseract-ocr`, `xclip`/`xsel`, `wl-clipboard`, `wtype`,
  `dotool`, `grim`, `at-spi2-core`, but the launcher installs the Python
  packages itself into `.runtime/venv`.
- **Preserved vendor binaries:** `./Computer-Use.sh --prepare-vendor` copies the
  pinned Linux `opencode` and `uv` binaries into `vendor/opencode/opencode` and
  `vendor/uv/uv` (the Windows `.exe` names are separate; do not copy vendor
  between OSes). A vendor copy always wins and skips the OpenCode chooser.
- **Diagnostics:** `./Computer-Use.sh --doctor` and `runtime_status` report
  the selected backend, input method, capture source, X11/XTEST, Wayland
  display and tools, AT-SPI bus availability, clipboard, OCR and hold settings.
  Use them first when a call behaves unexpectedly.

### Startup countdown

The banner starts with the launcher version and channel, for example
`Launcher: v1.0.1 (git checkout)` or `Launcher: v1.0.1 (release)`. A release or
ZIP folder reads its installed baseline; a git checkout reads `VERSION`, so a
dev checkout shows the version it is actually running.

Once the runtime is ready and just before OpenCode starts, the launcher prints a
short banner explaining what is about to be attached: full desktop control, or
read-only inspection. It then counts down from **four seconds**; press any key
to start OpenCode immediately. The banner names the project folder, the
**Ctrl+Alt+F12** pause hotkey and the audit log, so the last thing on screen
before the session opens is the scope of the grant. Redirected or
non-interactive input skips the countdown, so scripted launches never block.

### Launcher updates

The launcher checks GitHub at startup. How it updates depends on how this folder
was installed.

**Git checkout (has `.git`).** If the checkout is **clean and strictly behind**,
it fast-forwards with `git pull --ff-only`. Local commits, uncommitted edits and
untracked files are never overwritten; the check is skipped with a warning
instead. `.runtime\`, `vendor\` and ignored files are untouched, so the private
Python, venv, logs and cached tools survive updates.

**ZIP or release download (no `.git`).** The folder ships a `manifest.json` with
SHA-256 fingerprints of every tracked file. At launch the updater downloads the
latest release zip, verifies it against `SHA256SUMS` and the manifest inside the
zip, then compares three hashes per file: the installed baseline, your local
copy, and the new upstream copy.

- Files you never edited are replaced with the new version.
- Files you edited locally are kept, even if upstream did not change them.
- If you and upstream both changed the same file, your file stays and the
  upstream copy is written beside it as `<name>.new`.
- New upstream files are added. If you already had a file at a path upstream
  now tracks, your copy is backed up under `.runtime\backup\<version>\` before
  the upstream file is written.
- Files upstream removed are deleted only when you never edited them.
- `.runtime\`, `vendor\`, logs and files you added are never touched.

The first launch records the installed fingerprints at
`.runtime\update\installed.json`. A ZIP downloaded before this feature has no
`manifest.json`: it runs normally but skips the check with a message until you
download one release manually to establish the baseline.

When an update is available, a bordered **update log** pane opens in the console
and streams the download, checksum verification and per-file summary. On success
the pane reports **“Update complete - ready for launch”**, then the launcher
clears the screen, reprints the normal header and continues. If the update
fails, the pane stays on screen with the error and the local version still
launches; the next launch retries, and files already at the new version are
skipped. No pane is shown when the folder is already current, offline, or has no
published release.

Launcher changes (`Computer-Use.cmd`, `Start-ComputerUse.ps1`,
`Computer-Use.sh`, `launcher_linux.py`) apply on the **next** run; MCP server
changes apply immediately because the server starts after the update.

**Local source modifications.** Edited tracked files are always kept by the
update rules above, and every launch prints a warning naming the modified or
missing tracked files. Before opening a session the launcher checks the tracked
PowerShell scripts for parse errors and runs the MCP server's `--self-check`.
If startup fails while local edits are present, the launcher downloads the
latest GitHub release (checking `SHA256SUMS` and the release manifest, with
`.runtime\update\last.zip` as an offline fallback), restores the tracked tree to
that working release, and saves your edited files under
`.runtime\backup\local-modifications\<timestamp>\`. That backup is a plain copy
of your files, **not** a separate version of the launcher. The warning and
recovery also cover a syntax-broken `Start-ComputerUse.ps1` or `update_lib.ps1`
through `Computer-Use.cmd` and `scripts\Recover-Launcher.ps1`.

```powershell
.\Computer-Use.cmd -Status        # installed version, locally modified files, newer release?
.\Computer-Use.cmd -NoUpdate      # skip the GitHub check for this run
.\Computer-Use.cmd --no-update    # same, for scripted callers
```

`-Status` prints the installed version, the tracked files whose hash differs
from the baseline, any missing tracked files, and whether a newer release exists.
It never writes anything and never triggers recovery.

The pinned OpenCode/uv/Python versions are **not** changed by auto-update; only
this launcher repository's own files move forward.

Auto-update is **launcher-only**. It is not an MCP tool, the model cannot invoke
it, and it never commits, pushes, resets, cleans or force-updates anything. It
only fast-forwards a clean checkout, or applies release files through the
manifest rules above. Use `-NoUpdate` to disable the check entirely.

Maintainers publish a release with:

```powershell
.\scripts\New-Release.ps1 -Version 1.1.0 -Commit -Publish -Notes "What changed"
```

That writes `VERSION` and `manifest.json`, builds
`dist\computer-use-<version>.zip` plus `SHA256SUMS`, commits and tags
`v<version>`, pushes, and uploads both assets with `gh`. Without `-Commit` it
only builds the files and prints the manual commands.

### Pair a phone, tablet or remote device

`opencode pair` needs OpenCode's shared background service, so pair mode cannot
use the normal private `--standalone` launch:

```powershell
.\Computer-Use.cmd pair                 # local / LAN links
.\Computer-Use.cmd pair --remote        # public OpenTunnel link (asks first)
.\Computer-Use.cmd pair --remote --yes  # accept the exposure without prompting
.\Computer-Use.cmd pair --remote --read-only   # observe only, never control
.\Computer-Use.cmd pair --remote -Directory C:\Users\Admin\projects\demo
```

In pair mode the launcher:

1. runs `opencode pair` with your flags (no `--standalone`, which pair rejects);
2. adds the `computer` MCP server to that background service at runtime, scoped
   to the launch folder;
3. waits for the MCP server to report `connected`, then keeps the window open;
4. on Enter/exit removes the runtime entry again, and stops the background
   service **only** if this launcher started it.

Keep the launcher window open while the paired device is in use. The one-time
pairing links expire after five minutes, but the tools stay attached while that
window is open. In the paired app, choose the **same folder** as the project; the
runtime entry is location-scoped, so other projects do not receive desktop tools.
For scripted use, set `COMPUTER_USE_PAIR_HOLD_SECONDS=<n>` to detach and clean up
automatically after `n` seconds.

Press Enter (or Ctrl+C) to detach; the launcher removes the runtime entry in a
`finally` block. If the process is killed hard, the entry can remain, but the MCP
lease makes it inert. Run `opencode service restart` to clear a stale entry.

The paired browser/app is only a client. OpenCode, the MCP server and every tool
call stay on this PC, scoped to the folder the launcher attaches. The phone or
remote device needs no Python, no runtime and no computer-use install.

`--remote` exposes the server to the internet (an OpenTunnel URL). Anyone with a
valid one-time link can control this PC through OpenCode, so treat pairing links
like passwords. The MCP process also carries a launcher-PID lease: if the window
is force-closed, it exits and refuses further tool calls instead of staying live.

### Read-only mode

Use this when you want someone (or a remote session) to look at the desktop but
never touch it:

```powershell
.\Computer-Use.cmd -ReadOnly
.\Computer-Use.cmd pair --remote --read-only
$env:COMPUTER_USE_READ_ONLY = "1"; .\Computer-Use.cmd pair
```

The MCP server enforces the policy itself, not just the prompt. It allows
`explore`, `snapshot`, `ui_tree`, `find_elements`, `screenshot`, `read_element`,
`get_element_state`, `read_table`, `find_text`, `list_windows`, `wait_for_window`,
`wait_for_element`, `wait_for_idle`, `wait_for_change`, `wait`, `highlight_element`,
`screen_info`, `runtime_status`, `pause`, `release_all`, and
`clipboard(action="get")`. It blocks every mutating call: mouse/keyboard input,
element clicks/invokes/text writes, drags, scrolling, `scroll_into_view`,
`select_element`, `menu`, `file_dialog`, `click_text`, window focus/move/close,
clipboard writes/paste, and `launch`. The block returns a clear
`BLOCKED: ... read-only` message.

Read-only is an action policy, not a privacy filter: the inspection tools still
expose screen contents and the clipboard to the model you are using. It is also
not a Windows security boundary — the server runs as your user. Treat it as a
strong guardrail against accidental edits, not a sandbox.

**Nothing needs to be installed first** — no Node, no npm, no Bun, and no system
Python. On first run the launcher uses the portable OpenCode + `uv` already in
`vendor\` (or downloads them, ~150 MB, checksum-verified), downloads a **private
uv-managed Python 3.12** into `.runtime\tools\python` (~21 MB), builds
`.runtime\venv`, and installs:

- `mcp` (server SDK), `pyautogui`, `pillow`, `pywinauto` — the native GUI and UI
  Automation stack.

**No system-wide VC++ redistributable is required either.** `pywin32`'s
`win32ui.pyd` depends on `mfc140u.dll` and the Visual C++ runtime, which a fresh
Windows installation often lacks (the import check then fails with
`DLL load failed while importing win32ui`). When the launcher sees a DLL load
failure, it downloads Microsoft's official `vc_redist.x64.exe` once, verifies
its Microsoft signature, extracts the x64 MFC/CRT DLLs into
`.runtime\tools\vcredist\x64`, and copies them next to the private Python inside
`.runtime\`. Nothing is installed system-wide, no admin rights are needed, and
the DLLs stay with this folder. Only this per-folder provisioning step is extra
(~25 MB, one time); if Windows already has the VC++ runtime, it is skipped.

No model API key is installed or required. The first run therefore needs internet
for Python and packages, and OpenCode needs internet for models anyway. Later runs
reuse the runtime and start quickly.

If you copy the **whole folder including `.runtime`, with `tools\python` and
`tools\uv-cache` present** (a normal first run by this launcher creates them), the
first launch at the new path detects that the venv cannot run there and rebuilds it
from those bundled pieces instead of downloading Python and packages again. Virtual
environments are path-specific; `.runtime\tools\python` plus
`.runtime\tools\uv-cache` are what make a copied folder cheap to rebuild. Useful
switches:

| Switch | Effect |
| --- | --- |
| `-Reinstall` | Wipe and rebuild `.runtime\venv` |
| `-SelfTest` | Check the whole native surface without launching OpenCode: 46 tools, screenshots, clipboard (saved/restored), Unicode typing, annotated snapshots, scrollbar-aware `explore` mapping on a scrollable WinForms harness (no localized system dialogs), affordance `probe`, action receipts (visible change, canvas panel delta, no-op warning), canvas-style detection, per-app knowledge, element actions, tables/grids, combo selection, menus, file dialog, targeted scrolling, wait states, pause/release, launch/wait, and read-only enforcement |
| `-NoUpdate` | Skip the GitHub auto-update check for this run |
| `-PrintConfig` | Print the session-only OpenCode config as JSON and exit; the token is redacted, so you can verify the MCP entry and injected agent guide |
| `-OpenCodeVersion <version>` | Install and remember a specific OpenCode version immediately (also `--opencode-version <version>`); other versions are allowed but marked untested |
| `-PrepareVendor` | Copy portable OpenCode + uv into `vendor\` (toolchain only; Python and packages are still downloaded on first run) |

An older install that still carries the previous agent packages can reclaim the
space with `-Reinstall`; the rebuilt venv contains only the native stack.

## Portable bundle (no npm/Node)

```powershell
.\Computer-Use.cmd -PrepareVendor   # portable opencode.exe + uv.exe into vendor\
```

`vendor\` removes the npm/Node requirement entirely: the folder carries the
official OpenCode binary and `uv`, so `Computer-Use.cmd` runs on a PC without
Node, npm, or a system-wide OpenCode.

`vendor\opencode\opencode.exe` is the **official compiled binary**, not a source
checkout. Bun is embedded in it, which is why no Bun/Node/npm install is needed.
A source checkout would require Bun to build and would make the fresh-PC problem
worse; the binary is the self-contained equivalent.

Python is the remaining first-run download: the launcher prefers a **uv-managed
Python 3.12 inside `.runtime\tools\python`**, using a system Python only as a
fallback. It then installs packages from PyPI.

A `.runtime\venv` by itself is path-specific. When the folder is copied, the
launcher detects a venv that cannot start and rebuilds it. If
`.runtime\tools\python` and the uv cache came along, the rebuild reuses them;
otherwise it downloads Python and packages again.

Do not commit `.runtime`, `vendor\opencode` or `vendor\uv`; they are ignored.

Approximate sizes: `vendor\` ~320 MB, `.runtime\venv` ~65 MB with only the native
stack.

`vendor\opencode\opencode.exe` is ~250 MB, so a plain GitHub repo will reject it
(100 MB file limit). Use Git LFS, or ship the prepared folder as a zip / release
asset instead of committing `vendor\`.

Tool lookup order: `vendor\` → saved choice in
`.runtime\tools\opencode-choice.json` (a selected version or a detected `PATH`
binary) → cached/downloaded selected version (the recommended pin when no choice
is saved) → older `.runtime\tools\` cache if the download fails → `PATH` as the
last-resort fallback. The saved choice and recommended download therefore win
over a global `opencode` on `PATH`, while an offline machine can still reuse an
existing install. For uv, an existing `PATH` install is still reused when not
cached.

## OpenCode versions and Computer Use

You do not need to follow upstream OpenCode releases to keep Computer Use
working. On the first interactive launch the launcher lists what it knows to be
compatible and remembers your answer in `.runtime\tools\opencode-choice.json`
(launcher auto-updates never touch it):

1. **Recommended** - OpenCode 2.5.1: tested with Computer Use and shows the
   free-tier limit reset time (2.6.0+ removed it from the UI).
2. **Tested older** - OpenCode 2.3.2: the previous tested pin with the 46-tool
   Computer Use surface.
3. **Use OpenCode on PATH** - shown only when an `opencode` binary is detected
   on `PATH`; the menu shows its version and path.
4. **Enter a specific version** - accepts `2.6.2` or `v2.6.2`; malformed or
   unavailable versions show an error and ask again, and versions outside the
   tested list are installed with an untested warning.

The choice (version/source) and a bounded history of changes and declines are
kept across launcher updates. If a later launcher changes its recommended
OpenCode version, the next interactive launch asks once:

```text
Switch to v2.5.1? [y/N]
```

Declining is remembered for that recommendation (visible in `-Status` /
`--status` history), so you are not asked repeatedly; a future recommendation
can ask again. To switch immediately without waiting for a prompt, run
`.\Computer-Use.cmd -OpenCodeVersion 2.3.2` (Windows) or
`./Computer-Use.sh --opencode-version 2.3.2` (Linux); the `v` prefix is optional.
Scripted/non-interactive runs (`-SelfTest`, `-Status`, `-PrintConfig`,
`-PrepareVendor`, `--doctor`, redirected stdin, or
`COMPUTER_USE_NO_OPENCODE_PROMPT=1`) skip all prompts and do not write a
preference on first run.

A `vendor\opencode\opencode.exe` / `vendor/opencode/opencode` copy is
user-managed and always wins; the chooser is skipped while it exists. Delete it
(or do not run `-PrepareVendor` / `--prepare-vendor`, which always copies the
recommended pinned build) to choose another version.

## Version pinning and updates

The default recommended toolchain is a tested set: **OpenCode 2.5.1**,
**uv 0.11.28**, and **Python 3.12**. OpenCode 2.5.1 stays the recommendation
because later releases (2.6.0+) removed the free-tier limit reset time from the
UI, and this binary was verified with the 46-tool MCP server. Auto-update only
updates this launcher repository's own scripts; it never silently swaps the
OpenCode binary, uv or Python. If a launcher update changes the recommended
OpenCode version, the next interactive launch asks whether to switch and
remembers the answer. uv and Python stay fixed.

OpenCode still needs internet for models. The launcher's own files are checked
against GitHub at startup: a git checkout is fast-forwarded only when it is
clean and behind, and a ZIP/release folder updates through `manifest.json` while
keeping your edits (see **Launcher updates**). You can also update deliberately
with `git pull` from <https://github.com/hailongcoding/Opencode-mutation>.

If you need a different OpenCode, choose it in the prompt or pass
`-OpenCodeVersion` / `--opencode-version`; the tested versions are shown by
`-Status` / `--status`, and other versions are allowed with an untested
warning. To change the launcher's default itself, treat it as a development
change: update `$script:OpenCodeVersion`, `$script:OpenCodeKnownGood` and
`$script:OpenCodeRecommendedNote` in `scripts\Start-ComputerUse.ps1` and
`OPENCODE_VERSION`, `OPENCODE_KNOWN_GOOD` and `OPENCODE_RECOMMENDED_NOTE` in
`scripts/launcher_linux.py`, delete the corresponding files under `vendor\`,
then run `-PrepareVendor`, `-SelfTest`, the Linux self-tests, and verify the
`computer` tools in a real session. Keep the previous folder so you can roll
back. Do not run `opencode upgrade` against this portable copy; it assumes an
installer-managed installation and bypasses the launcher's choices.

---

## Optional local OCR

Install [Tesseract OCR](https://github.com/UB-Mannheim/tesseract/wiki) to get text
from `screenshot(ocr=true)`, `find_text` and `click_text`. Set `TESSERACT_CMD` if
it is not in `C:\Program Files\Tesseract-OCR`. `find_text`/`click_text` return the
matched text with screen boxes; `click_text` clicks the box center. OCR is local
text recognition, not an AI model, and is not required for any other tool. When
Tesseract is absent those calls return a clear "not installed" message instead of
failing.

## Pause, audit log and health

- **Ctrl+Alt+F12** toggles pause at any time. `pause(action="on"|"off"|"toggle")`
  does the same programmatically. While paused, every mouse/keyboard/window/
  launch action returns `PAUSED`, and held keys or mouse buttons are released;
  inspection, waits, `runtime_status` and clipboard reads still work.
- `release_all` releases every key or mouse button the server is holding, even
  after an interrupted `hold_key` or drag.
- Every tool call is appended as one JSON line to
  `.runtime\logs\actions.log` with timestamp, tool, arguments, outcome, duration
  and read-only state. Typed text is recorded as `<N chars>`, not its contents;
  other string arguments are truncated. The file rotates to `actions.log.1` at
  5 MB.
- `runtime_status` also reports health: launcher lease, desktop lock/UAC state,
  foreground window class and elevation, DPI awareness, held input, pause state,
  OCR path and the audit log path. Use it first when a call behaves unexpectedly.

---

## How the session scoping works

1. `Computer-Use.cmd` runs `scripts\Start-ComputerUse.ps1`.
2. The launcher creates a random **session token**, builds a small OpenCode config
   **in memory**, and exports it as `OPENCODE_CONFIG_CONTENT` for the child process.
3. It then runs `opencode --standalone` — a private server, so the injected config
   applies to that process only and cannot leak into your other OpenCode sessions.
4. The MCP server (`scripts\computer_use_mcp.py`) refuses to start unless that
   token is present.
5. When OpenCode exits, the environment variables die with the process. The
   computer-use side writes only inside this folder: `.runtime\` (venv, logs, tool
   cache) and, if prepared, `vendor\`. OpenCode still writes its own logs, auth and
   session data under your user profile — normal OpenCode behavior, not a global
   MCP grant.

**Pair mode is the one exception.** `opencode pair` rejects `--standalone` and
requires the shared background service. There the launcher does not inject
`OPENCODE_CONFIG_CONTENT`; it lets `opencode pair` ensure the service, then adds
`computer` through the runtime MCP API for the launch folder only. On exit it
deletes that entry and stops the service only if this launcher started it. The
MCP server also receives `COMPUTER_USE_PARENT_PID`; if the launcher disappears,
its lease fails and the server refuses tool calls (and exits on its own).

So: no global grant, no always-on listener while the launcher is closed, and no
background process after detach.

---

## Safety notes

- Automation moves your real mouse and keyboard. `pyautogui` failsafe is on: slam
  the pointer into a screen corner to abort. **Ctrl+Alt+F12** pauses automation
  and releases held input; `release_all` does the same for held keys/buttons.
- Every call is audited in `.runtime\logs\actions.log` (typed text redacted). The
  log is a useful record of what a session did, but it still reveals app names,
  window titles and coordinates; review it before sharing.
- Auto-update only fast-forwards a clean checkout. It never discards local
  commits or uncommitted files; use `-NoUpdate` when you want to stay exactly on
  the current revision. Local source edits are preserved and warned about; if
  they break startup, the latest GitHub release is restored and your edited
  files are kept under `.runtime\backup\local-modifications\<timestamp>\`.
- `-ReadOnly` / `--read-only` blocks actions inside the server, but inspection
  still exposes the screen and clipboard. It is a guardrail, not a sandbox.
- `invoke_element` acts through UI Automation without moving the pointer, but it is
  still a real action. Read the target name before clicking something destructive.
- On Linux, AT-SPI password fields are never read or written by element tools
  (`read_element` returns `value_redacted: true`, `set_element_text` refuses).
  Holds are bounded and auto-released by a watchdog (see the Linux hold settings),
  and missing Wayland helpers fail with `REFUSED[wayland_*]` instead of guessing.
  Details and the full threat model are in [`SECURITY.md`](SECURITY.md).
- Prefer `snapshot`/`click_element`/`set_element_text` over blind pixel clicks.
  When an app exposes no accessibility tree, fall back to a screenshot.
- The server can run arbitrary GUI actions as your user; treat every session like
  handing someone your desktop. Auto-update itself is not an MCP tool and adds no
  repo/shell capability, but the general `launch`/`type_text` tools still run as
  your user, so the session is not a sandbox.
- `ui_tree`, `screenshot` and clipboard reads expose whatever is on screen or in
  your clipboard to the model you are chatting with.
- Use it on a machine you control, and watch the first few runs.

---

## Troubleshooting

| Symptom | Fix |
| --- | --- |
| First run cannot download OpenCode/uv | Corporate proxy or restricted network. Run `-PrepareVendor` on a connected machine and copy the folder, or drop `opencode.exe`/`uv.exe` into `vendor\opencode\` and `vendor\uv\` |
| `checksum mismatch` | A proxy or antivirus modified the download. Retry the launcher; if it repeats, check the proxy/antivirus |
| `ImportError: DLL load failed while importing win32ui` (missing `mfc140u.dll` / VC++ runtime) | The launcher fixes this automatically: it extracts the official Microsoft VC++ x64 MFC/CRT DLLs into `.runtime\tools\vcredist\x64` and copies them next to the private Python — no admin rights, no system-wide install. Make sure the first run can reach `aka.ms` (for `vc_redist.x64.exe`) and that antivirus has not blocked `.runtime\`; the error printout now includes the final `ImportError` line if it still fails |
| OpenCode starts but shows `0 MCP` | Give it a few seconds; if it stays 0, check `.runtime\logs\sessions.log` and the OpenCode log (`~/.local/share/opencode/log/opencode.log`) |
| No `computer` tools in the session | Exit OpenCode fully, relaunch via `Computer-Use.cmd` (not `opencode` directly) |
| Paired app shows no `computer` tools | In the paired app, open the **same folder** the launcher printed. Runtime MCP entries are location-scoped, so another project has no tools |
| `pair` says a `computer` server already exists | Close the other Computer-Use window, or run `opencode service restart` to clear a stale runtime entry, then retry |
| Pair mode window was force-closed | The MCP lease makes the old server inert. Relaunch `pair`; if the service still lists a stale entry, run `opencode service restart` |
| `Refusing to start: no active launcher session` | Start through `Computer-Use.cmd`; that message means the server was run outside the launcher |
| `BLOCKED: this Computer-Use session is read-only` | Relaunch without `-ReadOnly` / `--read-only` (and clear `COMPUTER_USE_READ_ONLY`) if the session is supposed to act |
| Every action returns `PAUSED` | Press **Ctrl+Alt+F12** or call `pause(action="off")`; `runtime_status` shows `paused` |
| Auto-update says it was skipped | A git checkout has local commits, uncommitted edits or untracked files, git is missing, or GitHub is unreachable. Commit/stash your work, or use `-NoUpdate`; local work is never overwritten |
| Warning: "Local source modifications detected" | Tracked files differ from the installed baseline or shipped manifest. Updates keep them; if they break startup the launcher restores the latest release and saves your copies under `.runtime\backup\local-modifications\<timestamp>\`. Use `-Status` to list them or restore/remove the edits yourself |
| Launcher or MCP server fails to start after local edits | `Computer-Use.cmd` checks `Start-ComputerUse.ps1`/`update_lib.ps1` syntax; the launcher self-checks `.ps1` files and `computer_use_mcp.py`. With local edits present it restores the latest verified GitHub release (or `.runtime\update\last.zip` offline) and backs up the edited files first |
| ZIP folder says "no manifest baseline" | The download predates release tracking. Download one current release manually; later launches update automatically |
| `-Status` lists files you did not edit | Line endings or encoding changed. Text files are compared with CRLF/CR normalized, but other edits (trailing whitespace, BOM changes) still count as local |
| Want a different OpenCode version | Pass `-OpenCodeVersion 2.3.2` (Windows) or `--opencode-version 2.3.2` (Linux); `-Status`/`--status` shows the saved choice, tested versions and history. `COMPUTER_USE_NO_OPENCODE_PROMPT=1` suppresses prompts for scripts |
| First run did not ask which OpenCode version to use | Non-interactive stdin skips the chooser, an existing `vendor\opencode` / `vendor/opencode` copy always wins over the chooser, and `COMPUTER_USE_NO_OPENCODE_PROMPT` disables it. Run in a terminal or pass the version flag |
| OpenCode recommendation prompt does not appear again | A declined recommendation is remembered for that version; a later recommendation can ask again. Use the version flag to switch at any time |
| `file_dialog` fills the box but the dialog stays open | Pass `window=<exact title>`; the tool prefers the default button (automation id 1) over the split-button drop-down, and reports the method it used |
| `read_table` returns no rows | Pass `target=<list/grid element>` explicitly and raise `max_rows`; virtualized rows may need `scroll(target=..., amount=...)` first |
| `scroll_into_view` cannot find a far row | Scroll the container with `scroll(target=..., amount=...)` until the row is exposed, then call `scroll_into_view`; some apps only materialize visible rows |
| `explore` finds no below-fold actions | The pane may expose no `ScrollPattern`, or it is canvas/Electron content; some virtualized content only materializes after scrolling. Scroll the pane and call `explore` again, or use `screenshot` + `scroll(x=..., y=...)` |
| A browser or editor window cannot be found by title | SPA titles (Canva, Google Docs) change while you work. Read `hwnd` from `list_windows`/`explore` and pass `window="hwnd:1234"` to `explore`, `snapshot`, `screenshot`, element tools, `focus_window` and `wait_for_window` |
| Canva/Figma design objects are missing from the tree | The design surface is one canvas, so objects have no accessible names. `explore` reports `capability: canvas-style surface` with a `weakness:` line and a reason; tell the user, name the reason, and ask whether to continue anyway or use an export/API/manual route. Use `probe(x, y)` for ambiguous spots, element tools for panels and toolbars, and pixel clicks from a fresh screenshot for the canvas; a receipt saying "no visible change" means the click missed. Re-screenshot after every zoom or selection change |
| Clicks land slightly off | Screenshots are scaled; always click using coordinates from the most recent `screenshot`, and capture the monitor that holds the target window |
| `snapshot`/`ui_tree` shows no controls | That app exposes no useful UI Automation tree (some games, some Tk/Electron builds). Use `screenshot` + `click`/`type_text` instead |
| `snapshot`/`ui_tree` is slow or hangs | One control's accessibility provider is stalling. Retry with a smaller `max_items`, target the exact window, or use `screenshot` for that app |
| `unknown element id` or an action hits the wrong control | Ids belong to the latest `explore`/`snapshot`/`ui_tree`/`find_elements`. Take a fresh one after the UI changes (or use `click_element` with a name) |
| `click_element` does nothing on a button | Try `invoke_element` (UI Automation pattern) or focus the window first; some custom-drawn controls are not clickable targets |
| A pixel action's receipt says "no visible change" | The click missed, the control is inert, or the app runs elevated. Confirm the window is still where the screenshot said (`list_windows`), use `probe` to see what is actually under the point, and take a fresh screenshot before retrying once. Three no-change receipts mean stop and ask |
| `type_text` returns "typed ..." but nothing appears | The focused control is not a text field, or the target app runs **elevated** (Windows blocks input from a normal process to an admin window). Click the field first; run the launcher elevated if you really need it |
| `focus_window` says Windows kept another window in front | Retries and the AttachThreadInput workaround are already applied; if it still fails, click the window once by hand. Windows also forbids a background app from stealing focus from a foreground one |
| Clipboard says "another app is holding it" | A clipboard manager is mid-write; the tool retries, then falls back to PowerShell. Try again |
| A window is missing from `list_windows` | It is filtered only when it has no title or zero area. Look for the `[off-screen]` marker — `focus_window` moves such a window back onto the primary display |
| Linux: element tools return `REFUSED[atspi_unavailable]` | No accessibility bus is reachable for this session. Check `./Computer-Use.sh --doctor` (`atspi.available`); run from the graphical session (AT-SPI bus enabled by the desktop), install `at-spi2-core`, or unset `COMPUTER_USE_NO_ATSPI`. Until then use `screenshot`/`click`/`type_text`/`press_keys` |
| Linux: `REFUSED[stale_target]` | The `eN` id came from an older observation or the control vanished. Call `explore`/`ui_tree`/`snapshot` again and retry with the fresh id or the accessible name |
| Linux: `REFUSED[wayland_keyboard_unavailable]` / `wayland_hold_unavailable` | Running without XWayland and the helper is missing. Install `wtype` (typing), `dotool`/`ydotool` (keys, pointer; `dotool` for holds) or run under X11/XWayland; `--doctor` lists what was detected |
| Linux: `hold` shows active or input seems stuck | Holds auto-release at their deadline (`COMPUTER_USE_HOLD_SECONDS`, default 20 s; cap `COMPUTER_USE_HOLD_MAX_SECONDS`, default 60 s) and log `auto-released`. Call `release_all` for an immediate release |
| Linux: screenshots fail or are blank on native Wayland | Set `COMPUTER_USE_WAYLAND_CAPTURE=1` and install `grim`, `gnome-screenshot` or `spectacle`; `--doctor` shows the chosen `capture_source` |
| Need a clean slate | Delete `.runtime\` and run again (keeps `vendor\`) |

Logs from the MCP server sessions land in `.runtime\logs\sessions.log`; the
per-call audit trail is `.runtime\logs\actions.log` (rotated to `actions.log.1`).

## Files

```text
Computer-Use.cmd              <- double-click this (session-only launcher)
VERSION                       <- installed launcher version
manifest.json                 <- shipped SHA-256 fingerprints used by ZIP updates
scripts\Start-ComputerUse.ps1 <- bootstrap: auto-update, portable tools, runtime, token, launch
scripts\update_lib.ps1        <- hashing, manifest, local-change backup, diff and apply helpers
scripts\Recover-Launcher.ps1  <- self-contained recovery when local edits break startup/parsing
scripts\New-Release.ps1       <- maintainer release builder (zip + SHA256SUMS)
scripts\computer_use_mcp.py   <- the computer-use MCP server (46 tools)
scripts\computer-use.instructions.md <- agent guide injected into every session
scripts\selftest.py           <- -SelfTest implementation
scripts\scratch_editor.py     <- throwaway Tk window the self-test types into
scripts\scratch_uia.ps1       <- throwaway WinForms window with stable UIA controls
scripts\update_selftest.ps1   <- offline tests: auto-update, release updater, local edit recovery, countdown, agent guide
vendor\opencode\opencode.exe  <- portable OpenCode (compiled binary, embedded Bun)
vendor\uv\uv.exe              <- portable uv (fetches Python/packages unless bundled)
.runtime\tools                <- private Python, downloaded tool/uv cache, vcredist\x64 (private VC++ DLLs)
.runtime\venv                 <- isolated venv (native MCP dependencies)
.runtime\logs                 <- session log + per-call audit log
.runtime\update               <- installed baseline, update state, last downloaded zip
.runtime\backup               <- pre-update copies; local-modifications\<timestamp>\ holds edits saved before recovery
```

Linux additions:

```text
Computer-Use.sh                    <- Linux launcher bootstrap (bash)
LICENSE                            <- MIT license
SECURITY.md                        <- threat model and reporting policy
scripts/launcher_linux.py          <- Linux launcher (stdlib-only Python; mirrors Start-ComputerUse.ps1)
scripts\update_lib_linux.py        <- Linux updater/manifest helpers (mirrors update_lib.ps1)
scripts\launcher_recover_linux.py  <- Linux self-contained recovery (mirrors Recover-Launcher.ps1)
scripts\computer_use_mcp_linux.py  <- Linux computer-use MCP server, 46 tools (AT-SPI2 + Wayland + X11)
scripts\atspi_linux.py             <- pure-D-Bus AT-SPI2 accessibility client (jeepney)
scripts\wayland_linux.py           <- native Wayland compositor helpers (wtype/dotool/ydotool/swaymsg/hyprctl/grim)
scripts\selftest_linux.py          <- --selftest implementation for Linux (offline + live X11)
scripts\selftest_atspi_linux.py    <- live AT-SPI2 GTK3 fixture self-test (dbus-run-session)
vendor\opencode\opencode           <- portable Linux OpenCode binary (when prepared on Linux)
vendor\uv\uv                       <- portable Linux uv binary (when prepared on Linux)
```

The vendored OpenCode binary is MIT-licensed and unmodified; version pins are the
`$script:OpenCodeVersion` / `$script:UvVersion` constants in
`Start-ComputerUse.ps1` (mirrored in `scripts\launcher_linux.py`). This
launcher's own code is MIT-licensed (see `LICENSE`) and its security boundaries
are described in `SECURITY.md`.

## Uninstall

Delete this folder. Nothing else was modified.
