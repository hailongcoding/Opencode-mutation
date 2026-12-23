#!/usr/bin/env python3
"""Shared helpers for the Linux launcher's release updater.

Pure standard library (Python 3.9+). Mirrors scripts/update_lib.ps1 so a
release folder can be updated identically on Windows and Linux:
fingerprints normalize UTF-8 BOM and CRLF/CR line endings for text files, and
three-way comparisons decide what to replace, keep, back up or conflict.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import zipfile
from datetime import datetime, timezone
from typing import Any, Iterable

TEXT_EXTENSIONS = {
    ".md", ".py", ".ps1", ".psm1", ".psd1", ".cmd", ".bat", ".json",
    ".txt", ".yml", ".yaml", ".toml", ".ini", ".cfg", ".xml", ".html",
    ".css", ".js", ".ts", ".csv", ".sh",
}
TEXT_NAMES = {
    "VERSION", ".gitignore", ".gitattributes", ".editorconfig", "Computer-Use.sh",
}
SKIP_SEGMENTS = {".git", ".runtime", "vendor", "logs", "__pycache__", "dist"}
SKIP_SUFFIXES = (".pyc", ".pyo", ".new")


# --------------------------------------------------------------------- versions
def format_version(value: Any) -> str:
    return str(value or "").strip().lstrip("vV")


def _version_tuple(value: str) -> tuple[int, ...] | None:
    head = format_version(value).split("-", 1)[0]
    try:
        return tuple(int(part) for part in head.split("."))
    except ValueError:
        return None


def is_newer(candidate: str, current: str) -> bool:
    a_text = format_version(candidate)
    b_text = format_version(current)
    if not a_text:
        return False
    if not b_text:
        return True
    a = _version_tuple(a_text)
    b = _version_tuple(b_text)
    if a is not None and b is not None:
        width = max(len(a), len(b))
        return a + (0,) * (width - len(a)) > b + (0,) * (width - len(b))
    return a_text != b_text


# ---------------------------------------------------------------- file selection
def is_tracked_path(relative_path: str) -> bool:
    p = (relative_path or "").replace("\\", "/").strip()
    while p.startswith("./"):
        p = p[2:]
    if not p:
        return False
    if p.lower() == "manifest.json":
        return False
    if any(part in SKIP_SEGMENTS for part in p.split("/")):
        return False
    if p.lower().endswith(SKIP_SUFFIXES):
        return False
    if p.rsplit("/", 1)[-1] == ".DS_Store":
        return False
    return True


def tracked_paths(root: str) -> list[str]:
    """Tracked launcher files: git ls-files when available, else the layout."""
    git_dir = os.path.join(root, ".git")
    git = shutil.which("git")
    if git and os.path.exists(git_dir):
        try:
            done = subprocess.run(
                [git, "-C", root, "ls-files"],
                capture_output=True, text=True, timeout=20,
            )
            if done.returncode == 0:
                paths = sorted({
                    line.strip().replace("\\", "/")
                    for line in done.stdout.splitlines()
                    if line.strip() and is_tracked_path(line.strip())
                })
                if paths:
                    return paths
        except Exception:
            pass

    paths: list[str] = []
    for name in ("README.md", "Computer-Use.cmd", "Computer-Use.sh", "VERSION", ".gitignore"):
        if os.path.isfile(os.path.join(root, name)):
            paths.append(name)
    scripts = os.path.join(root, "scripts")
    if os.path.isdir(scripts):
        for name in sorted(os.listdir(scripts)):
            rel = "scripts/" + name
            if os.path.isfile(os.path.join(scripts, name)) and is_tracked_path(rel):
                paths.append(rel)
    return sorted(set(paths))


# ------------------------------------------------------------------ fingerprints
def is_text_path(relative_path: str) -> bool:
    leaf = relative_path.replace("\\", "/").rsplit("/", 1)[-1]
    if leaf.lower() in {name.lower() for name in TEXT_NAMES}:
        return True
    if leaf == "Computer-Use.sh":
        return True
    _, ext = os.path.splitext(leaf)
    return ext.lower() in TEXT_EXTENSIONS


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def normalize_bytes(data: bytes, relative_path: str) -> bytes:
    if not is_text_path(relative_path):
        return data
    if data.startswith(b"\xef\xbb\xbf"):
        data = data[3:]
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return data
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return text.encode("utf-8")


def fingerprint(path: str, relative_path: str) -> dict | None:
    if not path or not os.path.isfile(path):
        return None
    try:
        with open(path, "rb") as handle:
            raw = handle.read()
    except OSError:
        return None
    data = normalize_bytes(raw, relative_path)
    return {"sha256": sha256_bytes(data), "size": len(data)}


def fingerprints_equal(left: dict | None, right: dict | None) -> bool:
    if not left or not right:
        return False
    if str(left.get("sha256", "")).lower() != str(right.get("sha256", "")).lower():
        return False
    ls, rs = left.get("size", -1), right.get("size", -1)
    try:
        ls, rs = int(ls), int(rs)
    except (TypeError, ValueError):
        return True
    return ls < 0 or rs < 0 or ls == rs


# ----------------------------------------------------------------------- manifest
def _normalize_files_map(files: Any) -> dict[str, dict]:
    result: dict[str, dict] = {}
    if not isinstance(files, dict):
        return result
    for key, value in files.items():
        rel = str(key).replace("\\", "/")
        sha = ""
        size: Any = -1
        if isinstance(value, str):
            sha = value
        elif isinstance(value, dict):
            sha = str(value.get("sha256", ""))
            if value.get("size") is not None:
                size = value.get("size")
        if sha:
            try:
                size_int = int(size)
            except (TypeError, ValueError):
                size_int = -1
            result[rel] = {"sha256": sha.lower(), "size": size_int}
    return result


def read_manifest(path: str) -> dict | None:
    if not path or not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8-sig") as handle:
            obj = json.load(handle)
    except (OSError, ValueError):
        return None
    if not isinstance(obj, dict) or not isinstance(obj.get("files"), dict):
        return None
    files = _normalize_files_map(obj.get("files"))
    if not files:
        return None
    return {
        "manifestVersion": 1,
        "version": format_version(obj.get("version", "")),
        "repo": str(obj.get("repo", "") or ""),
        "generated": str(obj.get("generated", "") or ""),
        "files": files,
    }


def write_json_file(path: str, payload: Any) -> None:
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    temporary = path + ".tmp"
    with open(temporary, "w", encoding="utf-8", newline="\n") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    os.replace(temporary, path)


def new_manifest(root: str, version: str, repo: str, paths: Iterable[str] | None = None) -> dict:
    selected = list(paths) if paths else tracked_paths(root)
    files: dict[str, dict] = {}
    for rel in selected:
        p = str(rel).replace("\\", "/")
        if not is_tracked_path(p):
            continue
        full = os.path.join(root, *p.split("/"))
        fp = fingerprint(full, p)
        if not fp:
            continue
        files[p] = fp
    return {
        "manifestVersion": 1,
        "version": format_version(version),
        "repo": repo,
        "generated": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "files": {key: files[key] for key in sorted(files)},
    }


# -------------------------------------------------------------------- local changes
def local_changes(root: str, baseline_files: dict[str, dict]) -> dict:
    modified: list[str] = []
    missing: list[str] = []
    for rel in sorted(baseline_files):
        p = rel.replace("\\", "/")
        full = os.path.join(root, *p.split("/"))
        fp = fingerprint(full, p)
        if not fp:
            missing.append(p)
        elif not fingerprints_equal(fp, baseline_files[rel]):
            modified.append(p)
    return {
        "modified": modified,
        "missing": missing,
        "total": len(modified) + len(missing),
    }


# ------------------------------------------------------------------------- planning
def update_plan(root: str, baseline_files: dict[str, dict], new_files: dict[str, dict]) -> dict:
    plan: dict[str, list[dict]] = {
        "replace": [], "add": [], "restore": [], "keep": [],
        "conflict": [], "delete": [], "current": [], "removed": [], "backup": [],
    }
    for rel in sorted(set(baseline_files) | set(new_files)):
        p = rel.replace("\\", "/")
        full = os.path.join(root, *p.split("/"))
        local = fingerprint(full, p)
        base = baseline_files.get(p)
        new = new_files.get(p)
        entry = {"path": p, "local": local, "baseline": base, "new": new}

        if new and fingerprints_equal(local, new):
            plan["current"].append(entry)
        elif new and not base:
            if local:
                plan["backup"].append(entry)
            plan["add"].append(entry)
        elif new and base:
            if not local:
                plan["restore"].append(entry)
            elif fingerprints_equal(local, base):
                plan["replace"].append(entry)
            elif not fingerprints_equal(new, base):
                plan["conflict"].append(entry)
            else:
                plan["keep"].append(entry)
        elif not new and base:
            if not local:
                plan["removed"].append(entry)
            elif fingerprints_equal(local, base):
                plan["delete"].append(entry)
            else:
                plan["keep"].append(entry)
    return plan


# ------------------------------------------------------------------------- file I/O
def _safe_target(root: str, relative_path: str) -> str:
    base = os.path.abspath(root)
    target = os.path.abspath(os.path.join(base, *relative_path.split("/")))
    if os.path.commonpath([base, target]) != base:
        raise ValueError(f"path escapes root: {relative_path}")
    return target


def copy_tree_file(source: str, destination: str, executable: bool = False) -> None:
    parent = os.path.dirname(destination)
    if parent:
        os.makedirs(parent, exist_ok=True)
    temporary = destination + ".update-tmp"
    try:
        shutil.copyfile(source, temporary)
        if executable and os.name == "posix":
            try:
                os.chmod(temporary, 0o755)
            except OSError:
                pass
        os.replace(temporary, destination)
    except Exception:
        try:
            os.remove(temporary)
        except OSError:
            pass
        raise


def backup_local_changes(root: str, backup_root: str, changes: dict) -> dict:
    modified = list(changes.get("modified") or [])
    if not modified:
        return {"path": "", "files": []}
    base = os.path.join(backup_root, "local-modifications")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    target = os.path.join(base, stamp)
    suffix = 1
    while os.path.exists(target):
        target = os.path.join(base, f"{stamp}-{suffix}")
        suffix += 1
    os.makedirs(target, exist_ok=True)
    saved: list[str] = []
    for rel in modified:
        p = str(rel).replace("\\", "/")
        source = _safe_target(root, p)
        if not os.path.isfile(source):
            continue
        copy_tree_file(source, _safe_target(target, p))
        saved.append(p)
    return {"path": target, "files": saved}


def apply_update_plan(plan: dict, root: str, new_root: str, backup_root: str, version: str) -> dict:
    result = {
        "replaced": 0, "added": 0, "restored": 0, "kept": len(plan.get("keep") or []),
        "conflicts": 0, "deleted": 0, "backed_up": 0, "errors": [],
    }
    errors: list[str] = result["errors"]
    backup_failed: set[str] = set()

    for entry in plan.get("backup") or []:
        try:
            source = _safe_target(root, entry["path"])
            destination = _safe_target(backup_root, entry["path"])
            copy_tree_file(source, destination)
            result["backed_up"] += 1
        except Exception as exc:  # noqa: BLE001
            backup_failed.add(entry["path"])
            errors.append(f"backup {entry['path']}: {exc}")

    for key, counter, action in (
        ("replace", "replaced", "replace"),
        ("restore", "restored", "restore"),
        ("add", "added", "add"),
    ):
        for entry in plan.get(key) or []:
            if action == "add" and entry["path"] in backup_failed:
                continue
            try:
                source = _safe_target(new_root, entry["path"])
                destination = _safe_target(root, entry["path"])
                copy_tree_file(source, destination,
                               executable=(entry["path"] == "Computer-Use.sh"))
                result[counter] += 1
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{action} {entry['path']}: {exc}")

    for entry in plan.get("conflict") or []:
        try:
            source = _safe_target(new_root, entry["path"])
            destination = _safe_target(root, entry["path"]) + ".new"
            copy_tree_file(source, destination,
                           executable=(entry["path"] == "Computer-Use.sh"))
            result["conflicts"] += 1
        except Exception as exc:  # noqa: BLE001
            errors.append(f"conflict {entry['path']}: {exc}")

    for entry in plan.get("delete") or []:
        try:
            os.remove(_safe_target(root, entry["path"]))
            result["deleted"] += 1
        except Exception as exc:  # noqa: BLE001
            errors.append(f"delete {entry['path']}: {exc}")
    return result


def restore_release_files(root: str, release_root: str, new_files: dict[str, dict],
                          previous_files: dict[str, dict]) -> dict:
    result = {"restored": 0, "removed": 0, "unchanged": 0, "errors": []}
    errors: list[str] = result["errors"]
    for rel in sorted(new_files):
        p = rel.replace("\\", "/")
        source = _safe_target(release_root, p)
        destination = _safe_target(root, p)
        try:
            if fingerprints_equal(fingerprint(destination, p), new_files[p]):
                result["unchanged"] += 1
                continue
            copy_tree_file(source, destination,
                           executable=(p == "Computer-Use.sh"))
            result["restored"] += 1
        except Exception as exc:  # noqa: BLE001
            errors.append(f"restore {p}: {exc}")
    for rel in sorted(previous_files):
        p = rel.replace("\\", "/")
        if p in new_files:
            continue
        destination = _safe_target(root, p)
        if not os.path.isfile(destination):
            continue
        try:
            os.remove(destination)
            result["removed"] += 1
        except Exception as exc:  # noqa: BLE001
            errors.append(f"remove {p}: {exc}")
    return result


# ----------------------------------------------------------------- remote helpers
def download_file(url: str, destination: str, timeout: int = 120) -> None:
    """Download with curl/wget when available, else urllib; atomic replace."""
    parent = os.path.dirname(destination)
    if parent:
        os.makedirs(parent, exist_ok=True)
    temporary = destination + ".part"
    try:
        os.remove(temporary)
    except OSError:
        pass

    curl = shutil.which("curl")
    wget = shutil.which("wget")
    done = False
    if curl:
        code = subprocess.run(
            [curl, "-L", "--fail", "--retry", "3", "--silent", "--show-error",
             "--connect-timeout", "20", "-o", temporary, url],
            timeout=timeout + 60,
        ).returncode
        if code != 0:
            raise RuntimeError(f"Download failed (curl {code}): {url}")
        done = True
    elif wget:
        code = subprocess.run(
            [wget, "-q", "--timeout=20", "-O", temporary, url],
            timeout=timeout + 60,
        ).returncode
        if code != 0:
            raise RuntimeError(f"Download failed (wget {code}): {url}")
        done = True
    if not done:
        request = urllib.request.Request(url, headers={"User-Agent": "computer-use-launcher"})
        with urllib.request.urlopen(request, timeout=timeout) as response, open(temporary, "wb") as handle:
            shutil.copyfileobj(response, handle)
    if not os.path.isfile(temporary) or os.path.getsize(temporary) == 0:
        raise RuntimeError(f"Download failed: {url}")
    os.replace(temporary, destination)


def fetch_text(url: str, timeout: int = 15) -> str:
    request = urllib.request.Request(
        url,
        headers={"User-Agent": "computer-use-launcher", "Accept": "application/vnd.github+json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.read().decode("utf-8", errors="replace")
    except Exception:
        curl = shutil.which("curl")
        if curl:
            done = subprocess.run(
                [curl, "-L", "--fail", "--silent", "--max-time", str(timeout), url],
                capture_output=True, timeout=timeout + 10,
            )
            if done.returncode == 0:
                return done.stdout.decode("utf-8", errors="replace")
        raise


def get_sum_for_asset(url: str, asset: str) -> str | None:
    try:
        text = fetch_text(url)
    except Exception:
        return None
    target = asset.lower()
    for line in text.splitlines():
        if target in line.lower():
            parts = line.strip().split()
            if parts:
                return parts[0]
    return None


def get_latest_release(repo: str, timeout: int = 6) -> dict:
    url = f"https://api.github.com/repos/{repo}/releases/latest"
    try:
        text = fetch_text(url, timeout=timeout)
        release = json.loads(text)
    except urllib.error.HTTPError as exc:
        if getattr(exc, "code", 0) == 404:
            return {"status": "none", "message": "no releases yet"}
        return {"status": "error", "message": str(exc)}
    except Exception as exc:  # noqa: BLE001
        return {"status": "error", "message": str(exc)}
    assets: dict[str, str] = {}
    for asset in release.get("assets") or []:
        name = str(asset.get("name", ""))
        url_value = str(asset.get("browser_download_url", ""))
        if name:
            assets[name] = url_value
    return {
        "status": "ok",
        "version": format_version(release.get("tag_name", "")),
        "tag": str(release.get("tag_name", "")),
        "assets": assets,
        "message": "",
    }


def extract_zip(zip_path: str, destination: str) -> None:
    if os.path.exists(destination):
        shutil.rmtree(destination)
    os.makedirs(destination, exist_ok=True)
    base = os.path.abspath(destination)
    with zipfile.ZipFile(zip_path) as archive:
        for member in archive.infolist():
            name = member.filename.replace("\\", "/")
            target = os.path.abspath(os.path.join(base, *name.split("/")))
            if os.path.commonpath([base, target]) != base:
                raise RuntimeError(f"unsafe path in archive: {member.filename}")
            if member.is_dir():
                os.makedirs(target, exist_ok=True)
                continue
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with archive.open(member) as source, open(target, "wb") as sink:
                shutil.copyfileobj(source, sink)
            if os.name == "posix" and (name == "Computer-Use.sh" or ((member.external_attr >> 16) & 0o111)):
                try:
                    os.chmod(target, 0o755)
                except OSError:
                    pass


if __name__ == "__main__":
    # Small CLI so the module can be exercised without the launcher.
    if len(sys.argv) >= 2 and sys.argv[1] == "manifest":
        root = os.path.abspath(sys.argv[2] if len(sys.argv) > 2 else os.path.join(os.path.dirname(__file__), ".."))
        version = sys.argv[3] if len(sys.argv) > 3 else "0.0.0"
        repo = sys.argv[4] if len(sys.argv) > 4 else "hailongcoding/Opencode-mutation"
        print(json.dumps(new_manifest(root, version, repo), indent=2))
    else:
        print("usage: update_lib_linux.py manifest [root] [version] [repo]")
