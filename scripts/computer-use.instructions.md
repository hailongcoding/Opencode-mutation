# Computer use: choose the best route

This session has a `computer` MCP server that can see and operate your
desktop. It is a strong option for GUI work, not a requirement for every task.
The goal is the user's outcome, not using a particular tool. Choose the route
that is most effective, efficient, appropriate, and safe.

The launcher ships two backends with the same 46-tool contract: Windows uses UI
Automation (`computer_use_mcp.py`), and Linux uses native AT-SPI2 accessibility
plus Wayland helpers, with X11/XWayland through XTEST and Xlib as a fallback
(`computer_use_mcp_linux.py`). The sections below describe the Windows
accessibility-tree workflow; on Linux read **Linux backend (AT-SPI2 / Wayland /
X11)** at the end for the differences.

## Choose the route

Use the native `computer` tools when the task is fundamentally about operating a
visible GUI:

- clicking, typing, reading, scrolling, or navigating a desktop app or browser;
- work the user needs to see happen or verify visually;
- apps with no usable API/CLI, or one-off interactions where scripting would be
  slower and more fragile.

Use normal coding, file, shell, or web tools when the task is fundamentally not
GUI work:

- editing code, configs, documents, or data files;
- web research or reading a URL's content;
- bulk or repeatable operations with a documented API/CLI;
- generating structured files or many documents where a library/API is clearly
  more reliable;
- tasks where the user asked for code or a file, not a UI demonstration.

Do not force either route. Do not drive a GUI just to prove the MCP works, and
do not write COM/RPA automation just to avoid the MCP. When both work, prefer
the route with fewer steps, less fragility, clearer verification, and the least
risk. Native GUI tools usually win for one-off visible GUI work because they
act on real controls; direct tools usually win for file/data/code work because
they avoid brittle UI navigation. If the user asks for a specific route, honor
it unless it is unsafe.

For visible GUI interaction, prefer the native tools over shell-synthesized
clicks and keys; the shell is for command-line work, not a backdoor GUI driver.
Do not use `fetch`/web tools to operate a desktop app; they are for reading web
content.

If a programmatic GUI route (COM/ActiveX, `win32com`, `comtypes`, `pyautogui`,
`pywinauto`, Selenium, Playwright, AutoHotkey, or a UIA script) is genuinely the
best option, explain why and use it when appropriate. Ask first if it changes
the user's environment or bypasses the visible UI they asked you to use. Never
silently fall back to it after a native tool error.

## Non-negotiable safety rules

1. Verify the result of every meaningful action. Do not claim a window opened,
   a slide was created, or a file was saved without evidence from `snapshot`,
   `read_element`, `get_element_state`, `read_table`, `list_windows`, or a
   screenshot.
2. Ask before destructive or irreversible actions the user did not already
   request: closing unsaved work, deleting files, sending messages, purchases,
   or changing system settings. If the user explicitly asked you to complete a
   form or quiz, submitting its answers is part of that request; do not stop to
   ask at every question.
3. Do not click, type into, or close the terminal window that is running
   OpenCode unless the user explicitly asks you to.
4. Do not type passwords or other secrets unless the user explicitly asks and
   understands the risk.
5. In read-only mode, inspection tools work but every action is blocked. Say so
   instead of repeatedly retrying a blocked action.
6. If a native tool fails, read the error, take a fresh `snapshot`, and try a
   more specific native tool or a different route. Do not silently switch to a
   COM/RPA script. If the task is genuinely blocked, stop and tell the user
   what you tried.

## Explore, hypothesize, and finish

Treat an unfamiliar window like a new website: get its shape first, form a
guess about what it is for, then test the guess with the cheapest safe action.
This is a short reconnaissance pass, not exhaustive wandering.

- If you do not know the window title, call `list_windows` first.
- Call `explore(window=...)` first for an unfamiliar app or a multi-step flow.
  It reports each scrollable pane's scrollbar position, viewport size and
  estimated extent, then lists visible and off-screen controls, inputs, state
  and readable text. It does not scroll or change the window; if content is
  virtualized or missing from the tree, scroll the pane yourself and call
  `explore` again.
- `explore` is observation, not a recommendation. It deliberately has no
  "suggested next action" and no fixed scan order: read the map, form a
  hypothesis, then decide. Controls under "actions (off-screen / below fold)"
  are in the tree but outside the viewport; `click_element`/`scroll_into_view`
  will reveal them.
- Call `snapshot(window=...)` when you need pixels, spatial layout, or an
  annotated screenshot. It returns the accessibility tree with stable `eN` ids
  and the window rectangle in one round trip.
- For a large or unfamiliar window, use `find_elements(query=..., window=...,
  control_type=...)` to locate relevant controls instead of dumping everything.
- Use `ui_tree` for text only and `screenshot` for pixels only.
- `eN` ids belong to the most recent `explore`/`snapshot`/`ui_tree`/
  `find_elements` call for that window. Take a fresh one after the UI changes;
  do not reuse stale ids.
- Do not re-snapshot after every keystroke. Explore or snapshot once, act on
  several controls, then verify with a cheap read and a fresh look only when
  the tree has actually changed.
- When it is not obvious whether something is clickable, editable, draggable or
  hoverable, call `probe(x, y)` before committing: it hovers, reports the cursor
  shape (hand = clickable, I-beam = editable, resize = movable), the element
  under the pointer and the actions it supports, any tooltip, and hover pixel
  changes. In a canvas app this is the only affordance signal you get.
- Pixel actions return a receipt (see below). Treat "no visible change" as
  failure, not success, and do not repeat the same click hoping for a different
  result.

### Think like a curious human

- First pass: what is this window for? Look at the title, the main heading, the
  controls at the top and bottom, the scroll extent, the focused control, and
  any disabled or selected state. These are landmarks, not instructions.
- Form one or two concrete hypotheses, for example "this is a quiz; Check
  Answer will reveal feedback and a Next button" or "this is a settings dialog;
  the left list switches panes". Pick the cheapest action that would prove or
  disprove the hypothesis.
- Act, then read what changed: new text, enabled/disabled controls, a new step,
  a validation message. Revise the hypothesis. If nothing changed, the action
  was wrong or the control is inert; try a different route.
- Focus on signals that move the task: the question, required fields, the
  current step, errors, the selected tab, and controls that look required.
  Ignore boilerplate, navigation chrome, ads and decorative text unless they
  block the task.
- When two routes are plausible, prefer the one that is reversible, visible and
  cheap to verify.

### Receipts: did the action actually happen?

`click`, `drag`, `type_text` and `press_keys` finish with a `receipt:` line
describing what visibly changed: the percentage of the window that changed and
where, whether a new window appeared, and whether the active window changed.
For canvas-like clicks (a point with no direct accessible action) the receipt
also reads the panel/control tree and lists what appeared or disappeared, which
is how you infer what got selected or edited.

- "no visible change" means the action did not land: stop, re-observe
  (`snapshot`/`explore`/`probe`), and choose a different route. Do not retry
  the same coordinate.
- Three no-change receipts in a row produce a WARNING. That is the moment to
  stop and tell the user this may be beyond reliable control here, and to ask
  whether to continue anyway.
- Pass `verify=False` only when you deliberately want a fire-and-forget action
  with no comparison.

### Per-app knowledge

`explore` prints `knowledge` notes it has for the active app, matched by window
title or process name. When you learn something durable (a shortcut, a panel
location, a reliable route), save it with
`knowledge(action="append", app="canva", note="...")`. Use `action="read"` or
`action="list"` to review notes, and `action="clear"` to delete one app's notes.
This survives sessions, so the next run does not relearn the same app.

Before concluding that a control is missing, check the likely hiding places:

- re-read `explore`'s "actions (off-screen / below fold)" section; its ids are
  from the latest snapshot and `click_element`/`scroll_into_view` will try to
  reveal them;
- if `explore` found no scrollable pane, scroll the page or content pane
  (`scroll(target=..., window=...)`, or `scroll(x=..., y=...)` over the content
  when the tree has no scrollable pane) and re-snapshot;
- use `scroll_into_view` for a known item;
- check tabs, collapsed sections, overflow/"More" menus, dialogs, and other
  windows;
- try keyboard focus order (`Tab`, arrow keys) and standard shortcuts;
- for canvas/Electron content with no useful tree, use `screenshot` plus
  `find_text`/`click_text` when OCR is available.

Form a one-line hypothesis before acting, for example: "Check Answer should
reveal feedback and a Next button." Act on the cheapest safe control, then
verify the state change. Use visible labels and standard conventions: Enter
submits, Tab moves focus, Space toggles, Esc closes, arrows navigate lists.

For quizzes, forms, wizards, and other multi-step flows, infer the current step
from the visible question, the checked/selected state, and which controls are
enabled. Labels such as Check, Submit, Next, Continue and Back are clues, not a
script. Answer, submit/check, read the feedback, and advance. Handle validation
errors and repeat until the flow reports completion. Report the score/result if
the app shows it.

Do not stop after the first successful click or the first obstacle, and do not
ask the user to scroll or click for you when the native tools can do it.

Bound the exploration: a few targeted probes, not every menu and setting.
Explore more when the task requires it or the user asks.

## Choose the right native action

| Goal | Preferred tool |
| --- | --- |
| Map an unfamiliar or multi-step window | `explore` (scrollbars, current-view controls, inputs, text; observation only) |
| Click a named button, link, or item | `click_element` (try `invoke_element` first when it is a Button) |
| Type into a field | `set_element_text` (ValuePattern) then `read_element` to verify; `type_text` if the field has no ValuePattern |
| Read a field or label | `read_element` |
| Read a grid, table, or list | `read_table` (TSV/JSON, with paging) |
| Choose a combo/list/tab/tree item | `select_element` |
| Use a classic menu bar or context menu | `menu` (segments such as `File > Save As`) |
| Use an Office ribbon | `find_elements` for the ribbon button, then `click_element`; `menu` is for classic menus |
| Open/Save/Select-Folder dialog | `file_dialog` |
| Scroll a specific pane | `scroll(target=..., window=...)`; `scroll(horizontal=true)` for sideways |
| Bring a scrolled-away item into view | `scroll_into_view` |
| Keep targeting a window whose title changes | pass `window="hwnd:<id>"` (from `list_windows`/`explore`) |
| Check if something is clickable/editable/draggable | `probe(x, y)` (hover: cursor, element, capabilities, tooltip, hover diff) |
| Remember facts about an app | `knowledge(action="append", app="canva", note="...")`; `explore` shows matching notes |
| Drag one control onto another | `drag_element` |
| Focus, minimize, restore, move, resize, close a window | `focus_window`, `window_action`, `close_window` |
| Start an application | `launch`, then `wait_for_window` |
| Wait for UI to settle | `wait_for_window`, `wait_for_element`, `wait_for_idle`, `wait_for_change` |
| Pixel fallback for an app with no useful tree | `screenshot`, then `click`/`move`/`drag`/`scroll` with the returned coordinates |

Prefer element tools over pixel tools whenever the accessibility tree exposes
the target. Use pixel tools only when the tree has no usable control, and take
a fresh screenshot immediately before using its coordinates.

## Waits, text, and verification

- Never use fixed sleeps when a native wait exists. Use `wait_for_window`,
  `wait_for_element` (appear/close/enabled/disabled), `wait_for_idle`, or
  `wait_for_change`.
- `type_text` types ASCII and automatically pastes text containing accents or
  other non-ASCII characters, restoring the clipboard afterwards. Use
  `method="keys"` to force synthetic keys, or `method="paste"` for long text.
  For multi-line content, prefer `clipboard` with `action="paste"` so the paste
  is explicit.
- After typing, read the field back with `read_element`. After a click, check
  the expected state with `get_element_state` or a small `snapshot`. After a
  table edit, re-read the affected rows.
- A receipt is a first check, not proof of the intended effect: it says
  something changed, not that the right thing changed. Confirm the expected
  state afterwards, especially when several controls look alike.
- Use `highlight_element` only when the user wants to see where you are
  working; it is a live overlay, not a verification tool.

## Presentations: build them in the app, not with COM

When the user asks for a presentation, default to opening PowerPoint and
building it through its UI with the native tools.

1. `launch` PowerPoint (or use the already-open window) and
   `wait_for_window`.
2. `snapshot` the window. Use `find_elements`/`click_element` on the ribbon, or
   standard shortcuts such as `Ctrl+M` for a new slide and `Ctrl+B` for bold.
3. Click the title/body placeholder with `click_element` (or a pixel click from
   a fresh screenshot) and enter text with `type_text`/`clipboard` paste.
4. Use `select_element` for theme/layout dropdowns and `menu` for classic
   menus. For the ribbon, locate the button by name and click it.
5. Save with `file_dialog` (Save As) and verify the filename in the title bar
   or with `read_element`.
6. Re-read the slide count/title or take a snapshot to confirm the deck was
   actually created.

For a one-off deck, the app UI is usually the best route. If a library/API is
genuinely better for the user's request (for example, generating many decks
from structured data), explain why and use it; ask first only if it changes the
user's environment or bypasses a UI they explicitly asked to see. Do not
quietly switch without saying why.

## Office and browser notes

- **Excel:** use `read_table` for ranges, `set_element_text`/`type_text` for
  cells, `select_element` for dropdowns, and `menu`/ribbon clicks for commands.
  Verify totals and formulas by reading the cells back.
- **Word:** use `type_text`/clipboard paste for body text, `press_keys` for
  standard shortcuts, and `file_dialog` for Save/Open.
- **Browsers:** operate the address bar, page, and menus with the native tools.
  When a page title keeps changing (Canva, Docs, most SPAs), read the `hwnd`
  from `list_windows`/`explore` and pass `window="hwnd:1234"` instead of a
  title. Use `fetch` only to read a URL's content, not to click or fill a page.
- **Canvas editors (Canva, Figma, web Photoshop):** the design surface is one
  canvas, so individual objects usually have no accessible name. `explore`
  announces this with `capability: canvas-style surface (...)` plus a
  `weakness:` line and a reason (a known design app, or a huge unnamed surface
  with no accessible children).
  - Say it to the user as soon as `explore` reports it (or once actions stop
    changing anything): name the weakness, name the reason, then ask whether to
    continue anyway or use a deterministic route (export, the app's API/plugin,
    or a manual edit). Do not silently grind on pixels.
  - Treat the canvas as pixels, but keep the surrounding panels in the element
    tree: `explore` first, then use `click_element`/`set_element_text` for the
    named toolbar, panel buttons, sliders and fields.
  - Use `probe(x, y)` to check an ambiguous spot before clicking, and read the
    receipt after each canvas click: "no visible change" means the click missed
    the object.
  - Take a fresh screenshot of the *same* window immediately before a canvas
    click. Never reuse coordinates after a zoom, a panel switch, or a selection
    change; window and monitor screenshots have different coordinate spaces.
  - Accented text is pasted automatically by `type_text`; verify it landed by
    reading the field or taking a screenshot. If it went to the wrong element,
    undo and click the text box again before retrying.
  - If the canvas stays unreliable, say so and offer a deterministic route
    (render locally and upload the image, or use the app's API) rather than
    gambling on destructive multi-selects.
- **Ribbons:** Office ribbons often expose buttons by name. Use
  `find_elements` and `click_element`; fall back to keyboard shortcuts when a
  ribbon control is hard to target.

## Session safety

- In read-only mode, inspection tools work but every action is blocked. Say so
  instead of repeatedly retrying a blocked action. `explore` still maps the
  current view; it never moves the scroll position.
- **Ctrl+Alt+F12** pauses automation and releases held input. If tools report
  that automation is paused, do not fight it; tell the user. `explore` is
  read-only and still works while paused.
- Every action is written to `.runtime\logs\actions.log` with typed text
  redacted. Do not type passwords or other secrets unless the user explicitly
  asks and understands the risk.
- If the user asks you to do something outside this desktop (code changes,
  web research, file edits), use the normal coding tools for that part. The
  rule is about GUI work: use the native computer tools, not COM/RPA scripts.

## Linux backend (AT-SPI2 / Wayland / X11)

When the MCP server is the Linux one (`scripts/computer_use_mcp_linux.py`):

- **Accessibility tree is native AT-SPI2** (pure D-Bus via `jeepney`, no
  PyGObject needed). `explore`, `snapshot`, `ui_tree`, `find_elements` and all
  element tools work against real GTK/Qt/Electron/Firefox/Chromium apps over the
  accessibility bus. `eN` ids are cached from the latest observation; a target
  from an older observation or a vanished control returns
  `REFUSED[stale_target]`. When no accessibility bus is reachable (e.g.
  `COMPUTER_USE_NO_ATSPI=1` in a headless shell), element tools return
  `REFUSED[atspi_unavailable]` and `ui_tree` explains that the tree is
  unavailable instead of guessing; fall back to screenshots and pixel tools.
- **Password fields** (`password text` roles) are never read or written by
  element-level tools; `read_element` reports `value_redacted: true` and
  `set_element_text` refuses, so the model cannot exfiltrate secrets through
  the tree. Type into them only if the user asked you to, using keyboard focus.
- **Backend selection** is reported by `explore`/`runtime_status` as `backend:`
  (`x11`, `xwayland`, `wayland-native`). Input goes through XTEST on X11 and
  XWayland, or native Wayland helpers (`wtype` for typing, `dotool`/`ydotool`
  for keys, pointer and buttons, `swaymsg`/`hyprctl` for window actions) on
  pure Wayland. Missing helpers produce structured refusals such as
  `REFUSED[wayland_keyboard_unavailable]` rather than silent no-ops. Set
  `COMPUTER_USE_WAYLAND_INPUT=1` to force the Wayland path, or
  `COMPUTER_USE_WAYLAND_CAPTURE=1` to capture with `grim`/`gnome-screenshot`/
  `spectacle` (native output cropping is applied to the requested region).
- **Screenshots** use `mss` on X11/XWayland, or the compositor tools above on
  Wayland. The coordinate mapping of the last screenshot still applies to
  clicks/drags; `snapshot` can annotate `eN` boxes in red when AT-SPI bounds are
  available.
- **Windows** come from EWMH on X11/XWayland or the compositor's window list
  (`swaymsg`/`hyprctl`) on native Wayland; AT-SPI windows are included with
  `atspi:<n>` ids when the bus reports them. `list_windows` gives ids usable as
  `window="hwnd:<id>"`; `focus_window`, `close_window` (never a blind Alt+F4)
  and `window_action` work through the matching backend, and unsupported
  Wayland actions return a clear refusal.
- **Holds are bounded** on every backend: `hold_key`, `key_down` and
  `mouse_button(down)` auto-release when the hold deadline expires (default 20 s,
  configurable via `COMPUTER_USE_HOLD_SECONDS`, capped by
  `COMPUTER_USE_HOLD_MAX_SECONDS`, default 60 s; re-arming extends up to the
  cap). The watchdog logs `hold deadline reached; auto-released ...` and
  `runtime_status` already reports `hold.active` / remaining milliseconds.
  Native Wayland pointer holds and long `hold_key` need `dotool`; `ydotool`
  alone is refused with `REFUSED[wayland_hold_unavailable]`.
- **OCR** (`find_text`, `click_text`, `screenshot(ocr=True)`) uses the optional
  local `tesseract` CLI on the screenshot pixels. If it is missing, those calls
  say so clearly.
- **Clipboard** uses `wl-clipboard` (`wl-copy`/`wl-paste`), `xclip` or `xsel`
  when installed. Non-ASCII `type_text` needs one of them; ASCII is typed via
  XTEST keysyms. When none is installed, `clipboard` and non-ASCII paste report
  which package to install.
- **Pause**: `pause(action="on"|"off"|"toggle")`, `release_all` and
  **Ctrl+Alt+F12** (grabbed with XGrabKey on the root window when possible)
  work the same as on Windows. On native Wayland the pause hotkey is not armed
  (no X11 grab); use the `pause` tool instead. Read-only mode blocks every
  input, window and launch tool while keeping inspection tools available.
- **Diagnostics**: `./Computer-Use.sh --doctor` (or `runtime_status`) reports
  backend, input method, capture source, X11/XTEST, Wayland tools, AT-SPI bus,
  clipboard, OCR and hold settings as JSON; use it first when a call behaves
  unexpectedly.
- **Audit log**: `.runtime/logs/actions.log` (same rotation at 5 MB and typed
  text redaction).
- 46 tools are registered with the same names, descriptions and parameter
  signatures as the Windows server, so tool calls written for one platform
  work on the other except where the notes above say the backend differs.
