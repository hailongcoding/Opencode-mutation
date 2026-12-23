#!/usr/bin/env bash
# ---------------------------------------------------------------------------
#  Launch OpenCode with the computer-use ability for THIS session only.
#  Nothing is installed or enabled globally; everything lives in .runtime/.
#
#  Do not cd to this file's folder: the launcher uses the caller's current
#  directory as the default project folder. Internal paths are absolute.
# ---------------------------------------------------------------------------
set -u

CU_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
CU_LAUNCHER="$CU_ROOT/scripts/launcher_linux.py"
CU_LIB="$CU_ROOT/scripts/update_lib_linux.py"
CU_RECOVER="$CU_ROOT/scripts/launcher_recover_linux.py"

CU_PYTHON="${PYTHON:-}"
if [ -z "$CU_PYTHON" ]; then
    if command -v python3 >/dev/null 2>&1; then
        CU_PYTHON="python3"
    elif command -v python >/dev/null 2>&1; then
        CU_PYTHON="python"
    else
        printf '\n[computer-use] Python 3 was not found.\n' >&2
        printf '  Install Python 3.9+ (for example through your distribution packages), then run Computer-Use.sh again.\n' >&2
        exit 1
    fi
fi

# Local edits to the launcher or update library can break Python parsing before
# the launcher can warn or repair anything. Check syntax first; if it fails,
# restore the latest working release and keep the edited files in
# .runtime/backup/local-modifications/.
preflight() {
    "$CU_PYTHON" - "$CU_LAUNCHER" "$CU_LIB" <<'PY'
import os
import sys

for path in sys.argv[1:]:
    if not os.path.isfile(path):
        sys.stderr.write(f"[computer-use] Missing launcher script: {path}\n")
        raise SystemExit(89)
    try:
        with open(path, "rb") as handle:
            compile(handle.read(), path, "exec")
    except SyntaxError as exc:
        sys.stderr.write(
            f"[computer-use] Local modification broke {os.path.basename(path)}: "
            f"{exc.msg} (line {exc.lineno})\n"
        )
        raise SystemExit(89)
    except OSError as exc:
        sys.stderr.write(f"[computer-use] Could not read {path}: {exc}\n")
        raise SystemExit(89)
PY
}

if ! preflight; then
    echo "  Attempting to restore the latest working release..."
    if [ -f "$CU_RECOVER" ]; then
        "$CU_PYTHON" "$CU_RECOVER"
        RECOVER_RC=$?
    else
        RECOVER_RC=1
    fi
    if [ "$RECOVER_RC" -eq 2 ]; then
        echo "  No local modifications were found; launching to show the local error."
    elif [ "$RECOVER_RC" -eq 0 ]; then
        echo "  Restored the latest working release; launching."
    else
        echo "  Recovery failed; launching to show the local error."
    fi
fi

run_launcher() {
    "$CU_PYTHON" "$CU_LAUNCHER" "$@"
}

CU_RETRIED=""
while :; do
    run_launcher "$@"
    RC=$?
    # Exit code 90 means the launcher hit a terminating startup error, recovered
    # the latest working release, and asks to be started once more.
    if [ "$RC" -eq 90 ] && [ -z "$CU_RETRIED" ]; then
        CU_RETRIED=1
        echo
        echo "  Retrying the launcher with the restored files..."
        continue
    fi
    break
done

if [ "$RC" -ne 0 ]; then
    echo
    echo "Launcher exited with code $RC."
    # Pause only in an interactive terminal; scripted runs must not hang.
    if [ -t 0 ] && [ -t 1 ]; then
        printf 'Press Enter to close...'
        IFS= read -r _ || true
    fi
fi
exit "$RC"
