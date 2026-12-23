#!/usr/bin/env python3
"""Recover a launcher whose local source edits broke startup.

Self-contained on purpose: it does not import the launcher or update library,
because either of those may be the edited file that broke. It detects tracked
files that differ from .runtime/update/installed.json (or manifest.json),
downloads the latest GitHub release zip, verifies it against SHA256SUMS and
the release manifest, saves edited files under
.runtime/backup/local-modifications/<timestamp>/ (plain backup files, not a
separate version), restores the tracked tree and updates the baseline.

Falls back to .runtime/update/last.zip when GitHub is unreachable.
Exit codes: 0 recovered, 2 nothing to recover, 1 failed.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
import zipfile
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RUNTIME = ROOT / ".runtime"
UPDATE_DIR = RUNTIME / "update"
BASELINE_PATH = UPDATE_DIR / "installed.json"
STATE_PATH = UPDATE_DIR / "state.json"
MANIFEST_PATH = ROOT / "manifest.json"
BACKUP_BASE = RUNTIME / "backup" / "local-modifications"
DEFAULT_REPO = "hailongcoding/Opencode-mutation"

TEXT_EXTENSIONS = {
    ".md", ".py", ".ps1", ".psm1", ".psd1", ".cmd", ".bat", ".json",
    ".txt", ".yml", ".yaml", ".toml", ".ini", ".cfg", ".xml", ".html",
    ".css", ".js", ".ts", ".csv", ".sh",
}
TEXT_NAMES = {"VERSION", ".gitignore", ".gitattributes", ".editorconfig", "Computer-Use.sh"}


def is_text_path(relative_path: str) -> bool:
    leaf = relative_path.replace("\\", "/").rsplit("/", 1)[-1]
    if leaf.lower() in {name.lower() for name in TEXT_NAMES}:
        return True
    ext = os.path.splitext(leaf)[1]
    return bool(ext) and ext.lower() in TEXT_EXTENSIONS


def normalize_bytes(data: bytes, relative_path: str) -> bytes:
    if not is_text_path(relative_path):
        return data
    if data.startswith(b"\xef\xbb\xbf"):
        data = data[3:]
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return data
    return text.replace("\r\n", "\n").replace("\r", "\n").encode("utf-8")


def fingerprint(path: Path, relative_path: str) -> dict | None:
    if not path.is_file():
        return None
    try:
        data = normalize_bytes(path.read_bytes(), relative_path)
    except OSError:
        return None
    return {"sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}


def fingerprints_equal(left: dict | None, right: dict | None) -> bool:
    if not left or not right:
        return False
    if str(left.get("sha256", "")).lower() != str(right.get("sha256", "")).lower():
        return False
    try:
        return int(left.get("size", -1)) == int(right.get("size", -1))
    except (TypeError, ValueError):
        return True


def read_manifest(path: Path) -> dict | None:
    if not path.is_file():
        return None
    try:
        obj = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    if not isinstance(obj, dict) or not isinstance(obj.get("files"), dict):
        return None
    files: dict[str, dict] = {}
    for key, value in obj["files"].items():
        rel = str(key).replace("\\", "/")
        if isinstance(value, str) and value:
            files[rel] = {"sha256": value.lower(), "size": -1}
        elif isinstance(value, dict) and value.get("sha256"):
            try:
                size = int(value.get("size", -1))
            except (TypeError, ValueError):
                size = -1
            files[rel] = {"sha256": str(value["sha256"]).lower(), "size": size}
    if not files:
        return None
    return {
        "version": str(obj.get("version", "")).strip().lstrip("vV"),
        "repo": str(obj.get("repo", "") or ""),
        "files": files,
    }


def local_changes(root: Path, files: dict[str, dict]) -> dict:
    modified: list[str] = []
    missing: list[str] = []
    for rel in sorted(files):
        rel_norm = rel.replace("\\", "/")
        full = root.joinpath(*rel_norm.split("/"))
        fp = fingerprint(full, rel_norm)
        if fp is None:
            missing.append(rel_norm)
        elif not fingerprints_equal(fp, files[rel]):
            modified.append(rel_norm)
    return {"modified": modified, "missing": missing,
            "total": len(modified) + len(missing)}


def step(message: str) -> None:
    print(f"  {message}", flush=True)


def warn(message: str) -> None:
    print(f"  [!!] {message}", flush=True)


def fetch_text(url: str, timeout: int = 10) -> str:
    request = urllib.request.Request(
        url, headers={"User-Agent": "computer-use-launcher",
                      "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read().decode("utf-8", errors="replace")


def download_file(url: str, destination: Path, timeout: int = 180) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = Path(str(destination) + ".part")
    try:
        temporary.unlink()
    except OSError:
        pass
    curl = shutil.which("curl")
    try:
        if curl:
            done = subprocess.run(
                [curl, "-L", "--fail", "--retry", "3", "--silent", "--show-error",
                 "--connect-timeout", "20", "-o", str(temporary), url],
                timeout=timeout,
            )
            code = int(done.returncode or 0)
            if code != 0:
                raise RuntimeError(f"Download failed (curl {code}): {url}")
        else:
            request = urllib.request.Request(url, headers={"User-Agent": "computer-use-launcher"})
            with urllib.request.urlopen(request, timeout=timeout) as response, open(temporary, "wb") as sink:
                shutil.copyfileobj(response, sink)
        if not temporary.is_file() or temporary.stat().st_size == 0:
            raise RuntimeError(f"Download failed: {url}")
        os.replace(temporary, destination)
    except Exception:
        try:
            temporary.unlink()
        except OSError:
            pass
        raise


def latest_release(repo: str) -> dict:
    try:
        release = json.loads(fetch_text(f"https://api.github.com/repos/{repo}/releases/latest"))
    except urllib.error.HTTPError as exc:
        if getattr(exc, "code", 0) == 404:
            raise RuntimeError("no releases published yet") from exc
        raise
    assets = {}
    for asset in release.get("assets") or []:
        assets[str(asset.get("name", ""))] = str(asset.get("browser_download_url", ""))
    return {
        "version": str(release.get("tag_name", "")).strip().lstrip("vV"),
        "assets": assets,
    }


def extract_zip(zip_path: Path, staging: Path) -> None:
    if staging.exists():
        shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(parents=True, exist_ok=True)
    base = os.path.abspath(str(staging))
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


def verify_release(staging: Path, expected_version: str) -> tuple[dict, str]:
    manifest_path = staging / "manifest.json"
    manifest = read_manifest(manifest_path)
    if not manifest:
        raise RuntimeError("The release has no readable manifest.json.")
    if expected_version and manifest["version"] != expected_version:
        raise RuntimeError(
            f"The release manifest says v{manifest['version']}, not v{expected_version}."
        )
    for key, expected in manifest["files"].items():
        staged = staging.joinpath(*key.split("/"))
        fp = fingerprint(staged, key)
        if not fingerprints_equal(fp, expected):
            raise RuntimeError(f"The release file {key} does not match its manifest.")
    return manifest, manifest_path.read_text(encoding="utf-8")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def write_text_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = Path(str(path) + ".tmp")
    temporary.write_text(text, encoding="utf-8", newline="\n")
    os.replace(temporary, path)


def recover(reason: str = "") -> int:
    baseline = read_manifest(BASELINE_PATH) or read_manifest(MANIFEST_PATH)
    if not baseline:
        warn("No manifest or local baseline found; cannot detect local modifications.")
        return 2
    changes = local_changes(ROOT, baseline["files"])
    modified_count = len(changes["modified"])
    missing_count = len(changes["missing"])
    if modified_count == 0 and missing_count == 0:
        step("No local source modifications detected; nothing to recover.")
        return 2
    warn(f"Local source modifications detected ({modified_count} modified, {missing_count} missing).")
    if reason:
        step(f"Startup error: {reason}")

    repo = baseline.get("repo") or DEFAULT_REPO
    staging = UPDATE_DIR / "recovery-staging"
    zip_path = UPDATE_DIR / "recovery.zip"
    sums_path = UPDATE_DIR / "SHA256SUMS.recovery"
    released_version = ""
    source_label = ""
    manifest_json = ""
    staged_manifest: dict | None = None
    try:
        UPDATE_DIR.mkdir(parents=True, exist_ok=True)
        try:
            release = latest_release(repo)
            zip_name = f"computer-use-{release['version']}.zip"
            if zip_name not in release["assets"]:
                raise RuntimeError(f"Latest release has no {zip_name} asset.")
            step(f"Downloading {zip_name} from GitHub...")
            download_file(release["assets"][zip_name], zip_path)
            if "SHA256SUMS" in release["assets"]:
                download_file(release["assets"]["SHA256SUMS"], sums_path)
                expected = ""
                for line in sums_path.read_text(encoding="utf-8", errors="replace").splitlines():
                    if zip_name in line:
                        parts = line.strip().split()
                        if parts:
                            expected = parts[0].lower()
                        break
                if expected:
                    actual = sha256_file(zip_path)
                    if actual != expected:
                        raise RuntimeError(f"Release v{release['version']} checksum mismatch.")
                    step("Checksum ok.")
            extract_zip(zip_path, staging)
            staged_manifest, manifest_json = verify_release(staging, release["version"])
            released_version = staged_manifest["version"]
            source_label = "GitHub release"
        except Exception as exc:  # noqa: BLE001
            warn(f"Latest GitHub release unavailable: {exc}")
            cached = UPDATE_DIR / "last.zip"
            if not cached.is_file():
                raise RuntimeError(
                    "No cached release zip (.runtime/update/last.zip) is available either."
                ) from exc
            step("Using the cached last release zip...")
            extract_zip(cached, staging)
            staged_manifest, manifest_json = verify_release(staging, "")
            released_version = staged_manifest["version"]
            source_label = "cached last release"
        assert staged_manifest is not None

        backup_path = ""
        if modified_count > 0:
            stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
            backup_path_obj = BACKUP_BASE / stamp
            suffix = 1
            while backup_path_obj.exists():
                backup_path_obj = BACKUP_BASE / f"{stamp}-{suffix}"
                suffix += 1
            backup_path_obj.mkdir(parents=True, exist_ok=True)
            for rel in changes["modified"]:
                source = ROOT.joinpath(*rel.split("/"))
                destination = backup_path_obj.joinpath(*rel.split("/"))
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, destination)
            backup_path = str(backup_path_obj)
            step(f"[ok] Saved {modified_count} modified file(s) to {backup_path}")

        restored = 0
        removed = 0
        for key in sorted(staged_manifest["files"]):
            rel = key.replace("\\", "/")
            source = staging.joinpath(*rel.split("/"))
            destination = ROOT.joinpath(*rel.split("/"))
            if fingerprints_equal(fingerprint(destination, rel), staged_manifest["files"][rel]):
                continue
            destination.parent.mkdir(parents=True, exist_ok=True)
            temporary = Path(str(destination) + ".recovery-tmp")
            shutil.copyfile(source, temporary)
            os.replace(temporary, destination)
            restored += 1
        for key in sorted(baseline["files"]):
            rel = key.replace("\\", "/")
            if rel in staged_manifest["files"]:
                continue
            destination = ROOT.joinpath(*rel.split("/"))
            if destination.is_file():
                destination.unlink()
                removed += 1

        write_text_atomic(MANIFEST_PATH, manifest_json)
        write_text_atomic(BASELINE_PATH, manifest_json)
        recovered_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        state = {
            "version": released_version,
            "installedAt": recovered_at,
            "source": "recovery",
            "recoveredAt": recovered_at,
            "recoveryBackup": backup_path,
            "restored": restored,
            "removed": removed,
        }
        write_text_atomic(STATE_PATH, json.dumps(state, indent=2) + "\n")
        saved_note = (
            f"Your modified files were saved to {backup_path} (plain backup, not a separate version)."
            if backup_path else "No edited files needed backing up."
        )
        step(
            f"Restored {source_label} v{released_version} ({restored} file(s) restored, "
            f"{removed} removed). {saved_note}"
        )
        return 0
    except Exception as exc:  # noqa: BLE001
        warn(f"Recovery failed: {exc}")
        return 1
    finally:
        for leftover in (zip_path, sums_path):
            try:
                leftover.unlink()
            except OSError:
                pass
        shutil.rmtree(staging, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    reason = ""
    index = 0
    while index < len(args):
        arg = args[index]
        if arg.lower() in {"--reason", "-reason"} and index + 1 < len(args):
            reason = args[index + 1]
            index += 2
            continue
        if arg.lower().startswith("--reason="):
            reason = arg.split("=", 1)[1]
        elif arg.lower().startswith("-reason="):
            reason = arg.split("=", 1)[1]
        index += 1
    try:
        return recover(reason)
    except Exception as exc:  # noqa: BLE001
        print(f"[computer-use] Recovery failed: {exc}", flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
