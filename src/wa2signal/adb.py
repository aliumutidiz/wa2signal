from __future__ import annotations

import base64
import subprocess
import time
import urllib.parse
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SIGNAL_ANDROID_PACKAGE = "org.thoughtcrime.securesms"

_WA_MEDIA = "/sdcard/Android/media/com.whatsapp/WhatsApp/Media"
_W4B_MEDIA = "/sdcard/Android/media/com.whatsapp.w4b/WhatsApp Business/Media"
_LEGACY_MEDIA = "/sdcard/WhatsApp/Media"

# WhatsApp keeps every sticker that was sent, received, or favorited in one flat
# folder. Older builds used Sent/ and Private/ subfolders, so those are probed too.
CHAT_STICKER_DIRS: tuple[str, ...] = (
    f"{_WA_MEDIA}/WhatsApp Stickers",
    f"{_WA_MEDIA}/WhatsApp Stickers/Sent",
    f"{_WA_MEDIA}/WhatsApp Stickers/Private",
    f"{_W4B_MEDIA}/WhatsApp Business Stickers",
    f"{_W4B_MEDIA}/WhatsApp Business Stickers/Sent",
    f"{_LEGACY_MEDIA}/WhatsApp Stickers",
    f"{_LEGACY_MEDIA}/WhatsApp Stickers/Sent",
)

# Store packs (including WhatsApp's bundled default packs) live outside the backup set.
PACK_STICKER_DIRS: tuple[str, ...] = (
    f"{_WA_MEDIA}/WhatsApp Backup Excluded Stickers",
    f"{_W4B_MEDIA}/WhatsApp Business Backup Excluded Stickers",
    f"{_LEGACY_MEDIA}/WhatsApp Backup Excluded Stickers",
)

# WhatsApp backs up starred/favorite stickers and 3rd-party added packs here using
# their Base64 SHA-256 digest as the filename (<hash>.webp.crypt14). Matching hashes
# against unencrypted files in WhatsApp Stickers identifies favorites without root.
BACKUP_STICKER_DIRS: tuple[str, ...] = (
    "/sdcard/Android/media/com.whatsapp/WhatsApp/Backups/Stickers",
    "/sdcard/Android/media/com.whatsapp.w4b/WhatsApp Business/Backups/Stickers",
    "/sdcard/WhatsApp/Backups/Stickers",
)

PULL_SCOPES = ("favorites", "recent", "chat", "packs", "all")
DEFAULT_RECENT_DAYS = 90


def dirs_for_scope(scope: str) -> list[tuple[str, str]]:
    """Return ordered (remote_dir, source_tag) pairs for a pull scope."""
    chat = [(d, "chat") for d in CHAT_STICKER_DIRS]
    packs = [(d, "pack") for d in PACK_STICKER_DIRS]
    if scope in ("favorites", "recent", "chat"):
        return chat
    if scope == "packs":
        return packs
    if scope == "all":
        return chat + packs
    raise ValueError(f"Unsupported pull scope: {scope}")


def parse_backup_hash_filename(rel_path: str) -> tuple[str, str] | None:
    """Decode a WhatsApp Backups/Stickers filename into (sha256_hex, tag).

    Top-level files are `<b64_slash_as_dash>.webp.crypt14` (starred/saved favorites).
    Subdirectory files are `<provider>/<pack_id>/<nn>_<url_encoded_b64>.webp.crypt14`
    (third-party added sticker packs).
    """
    cleaned = rel_path.strip().lstrip("./")
    if not cleaned.endswith(".webp.crypt14"):
        return None
    stem = cleaned[: -len(".webp.crypt14")]
    if "/" in stem:
        base = stem.rsplit("/", 1)[-1]
        if "_" in base:
            _, base = base.split("_", 1)
        b64_candidate = urllib.parse.unquote(base)
        tag = "added"
    else:
        b64_candidate = stem.replace("-", "/")
        tag = "favorite"
    try:
        raw = base64.b64decode(b64_candidate, validate=True)
    except (ValueError, base64.binascii.Error):
        return None
    if len(raw) != 32:
        return None
    return raw.hex(), tag


def list_backup_sticker_hashes(
    adb_bin: str,
    *,
    serial: str | None = None,
    backup_dirs: Sequence[str] = BACKUP_STICKER_DIRS,
) -> dict[str, str]:
    """Return {sha256_hex: 'favorite'|'added'} from WhatsApp's local Backups/Stickers."""
    target_serial = serial or require_connected_serial(adb_bin)
    hashes: dict[str, str] = {}
    for backup_dir in backup_dirs:
        quoted = quote_remote_shell(backup_dir)
        shell_cmd = (
            f"cd {quoted} 2>/dev/null && find . -maxdepth 3 -type f -name '*.webp.crypt14'"
            " 2>/dev/null"
        )
        proc = _run_adb(adb_bin, ["shell", shell_cmd], serial=target_serial, timeout=30.0)
        for line in proc.stdout.splitlines():
            parsed = parse_backup_hash_filename(line)
            if parsed is None:
                continue
            digest_hex, tag = parsed
            # Preserve 'added' vs 'favorite' with 'favorite' taking precedence if both exist.
            if digest_hex not in hashes or tag == "favorite":
                hashes[digest_hex] = tag
    return hashes


def parse_sha256_listing(output: str) -> dict[str, str]:
    """Parse `sha256sum` output into {filename: sha256_hex}."""
    result: dict[str, str] = {}
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if len(line) < 66:
            continue
        digest = line[:64].lower()
        name = line[64:].strip().lstrip("*")
        if not name or "/" in name or "\\" in name or not name.lower().endswith(".webp"):
            continue
        if all(c in "0123456789abcdef" for c in digest):
            result[name] = digest
    return result


class AdbError(RuntimeError):
    """Raised when an ADB command fails or no authorized device is available."""


@dataclass(slots=True)
class AdbDevice:
    serial: str
    state: str
    model: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {"serial": self.serial, "state": self.state, "model": self.model}


def quote_remote_shell(value: str) -> str:
    """Quote an argument for Android's /system/bin/sh.

    adb shell concatenates its arguments and passes them to the remote POSIX shell,
    so unescaped '&' in URIs is treated as a background operator and truncates the URI.
    """
    return "'" + value.replace("'", "'\"'\"'") + "'"


def parse_adb_devices(output: str) -> list[AdbDevice]:
    devices: list[AdbDevice] = []
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("List of devices") or line.startswith("* "):
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        serial, state = parts[0], parts[1]
        model = None
        for token in parts[2:]:
            if token.startswith("model:"):
                model = token.split(":", 1)[1].replace("_", " ")
                break
        devices.append(AdbDevice(serial=serial, state=state, model=model))
    return devices


def _run_adb(
    adb_bin: str,
    args: Sequence[str],
    *,
    serial: str | None = None,
    timeout: float = 30.0,
) -> subprocess.CompletedProcess[str]:
    cmd = [adb_bin]
    if serial:
        cmd.extend(["-s", serial])
    cmd.extend(args)
    try:
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            shell=False,
            check=False,
        )
    except OSError as exc:
        raise AdbError(f"Failed to execute adb: {exc}") from exc
    except subprocess.TimeoutExpired as exc:
        raise AdbError(f"adb command timed out after {timeout:.0f}s") from exc


def get_adb_status(adb_bin: str | None) -> dict[str, Any]:
    if not adb_bin:
        return {
            "available": False,
            "state": "missing",
            "device": None,
            "devices": [],
            "error": "adb not found in PATH or Android SDK platform-tools",
        }

    try:
        proc = _run_adb(adb_bin, ["devices", "-l"], timeout=10.0)
    except AdbError as exc:
        return {
            "available": True,
            "state": "error",
            "device": None,
            "devices": [],
            "error": str(exc),
        }

    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout).strip() or f"adb exited with code {proc.returncode}"
        return {
            "available": True,
            "state": "error",
            "device": None,
            "devices": [],
            "error": err,
        }

    devices = parse_adb_devices(proc.stdout)
    authorized = next((d for d in devices if d.state == "device"), None)
    if authorized:
        state = "connected"
        primary = authorized
    elif any(d.state == "unauthorized" for d in devices):
        state = "unauthorized"
        primary = next(d for d in devices if d.state == "unauthorized")
    elif any(d.state == "offline" for d in devices):
        state = "offline"
        primary = next(d for d in devices if d.state == "offline")
    else:
        state = "disconnected"
        primary = None

    return {
        "available": True,
        "state": state,
        "device": primary.to_dict() if primary else None,
        "devices": [d.to_dict() for d in devices],
        "error": None,
    }


def require_connected_serial(adb_bin: str | None) -> str:
    status = get_adb_status(adb_bin)
    if not status["available"]:
        raise AdbError("adb is not installed or not in PATH")
    if status["state"] == "unauthorized":
        raise AdbError(
            "Android device is unauthorized; accept the USB debugging prompt on the phone"
        )
    if status["state"] != "connected" or not status["device"]:
        raise AdbError("No authorized Android device connected via USB")
    return str(status["device"]["serial"])


def build_intent_command(adb_bin: str, uri: str, *, serial: str | None = None) -> list[str]:
    cmd = [adb_bin]
    if serial:
        cmd.extend(["-s", serial])
    cmd.extend(
        [
            "shell",
            "am",
            "start",
            "-a",
            "android.intent.action.VIEW",
            "-d",
            quote_remote_shell(uri),
            SIGNAL_ANDROID_PACKAGE,
        ]
    )
    return cmd


def open_uri_on_device(adb_bin: str, uri: str, *, serial: str | None = None) -> str:
    target_serial = serial or require_connected_serial(adb_bin)
    cmd = build_intent_command(adb_bin, uri, serial=target_serial)
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15.0,
            shell=False,
            check=False,
        )
    except OSError as exc:
        raise AdbError(f"Failed to launch Android intent: {exc}") from exc
    except subprocess.TimeoutExpired as exc:
        raise AdbError("Timed out launching Android intent via adb") from exc

    combined = "\n".join(part for part in (proc.stdout.strip(), proc.stderr.strip()) if part)
    if proc.returncode != 0 or "Error:" in combined:
        raise AdbError(combined or f"adb am start failed with code {proc.returncode}")
    return combined


@dataclass(slots=True)
class RemoteSticker:
    remote_dir: str
    name: str
    source: str
    mtime: int
    favorite: bool = False


def parse_stat_listing(output: str) -> list[tuple[int, str]]:
    entries: list[tuple[int, str]] = []
    for raw_line in output.splitlines():
        line = raw_line.strip()
        ts_text, sep, name = line.partition("|")
        if not sep or not ts_text.isdigit():
            continue
        if not name or "/" in name or "\\" in name or not name.lower().endswith(".webp"):
            continue
        entries.append((int(ts_text), name))
    return entries


def list_remote_stickers(
    adb_bin: str,
    *,
    serial: str | None = None,
    remote_dirs: Sequence[str] | None = None,
    scope: str = "favorites",
    recent_days: int = DEFAULT_RECENT_DAYS,
    now: float | None = None,
    on_status: Callable[[str], None] | None = None,
) -> list[RemoteSticker]:
    """List remote stickers with their phone modification time, most recently touched first.

    WhatsApp rewrites a sticker file's mtime whenever it is sent or received again,
    so mtime is the closest non-root signal for "recently used" stickers. When
    scope='favorites', files are matched by SHA-256 against WhatsApp/Backups/Stickers.
    """
    target_serial = serial or require_connected_serial(adb_bin)
    dir_specs = [(d, "chat") for d in remote_dirs] if remote_dirs else dirs_for_scope(scope)

    backup_hashes: dict[str, str] = {}
    if scope == "favorites" and remote_dirs is None:
        if on_status:
            on_status("Reading WhatsApp Favorites & Added Packs fingerprints...")
        backup_hashes = list_backup_sticker_hashes(adb_bin, serial=target_serial)
        if not backup_hashes and on_status:
            on_status(
                "No Backups/Stickers fingerprints found on device; falling back to recent 90 days."
            )

    cutoff = 0
    use_recent_cutoff = scope == "recent" or (scope == "favorites" and not backup_hashes)
    if use_recent_cutoff and recent_days > 0:
        cutoff = int((now if now is not None else time.time()) - recent_days * 86400)

    found: list[RemoteSticker] = []
    seen_names: set[str] = set()
    for remote_dir, source_tag in dir_specs:
        quoted = quote_remote_shell(remote_dir)
        shell_cmd = f"cd {quoted} 2>/dev/null && stat -c '%Y|%n' -- *.webp 2>/dev/null"
        proc = _run_adb(adb_bin, ["shell", shell_cmd], serial=target_serial, timeout=60.0)
        stat_entries = parse_stat_listing(proc.stdout)
        if not stat_entries:
            continue

        file_hashes: dict[str, str] = {}
        if backup_hashes:
            if on_status:
                on_status(
                    f"Matching {len(stat_entries)} phone stickers against "
                    f"{len(backup_hashes)} favorites..."
                )
            hash_cmd = f"cd {quoted} 2>/dev/null && sha256sum -- *.webp 2>/dev/null"
            hash_proc = _run_adb(adb_bin, ["shell", hash_cmd], serial=target_serial, timeout=120.0)
            file_hashes = parse_sha256_listing(hash_proc.stdout)

        for mtime, name in stat_entries:
            if name in seen_names:
                continue
            is_fav = False
            effective_source = source_tag
            if backup_hashes:
                digest = file_hashes.get(name)
                if not digest or digest not in backup_hashes:
                    continue
                is_fav = True
                effective_source = "favorite"
            elif mtime < cutoff:
                continue
            seen_names.add(name)
            found.append(RemoteSticker(remote_dir, name, effective_source, mtime, favorite=is_fav))

    found.sort(key=lambda item: item.mtime, reverse=True)
    return found


def pull_stickers(
    adb_bin: str,
    dest_dir: Path,
    *,
    serial: str | None = None,
    remote_dirs: Sequence[str] | None = None,
    scope: str = "favorites",
    recent_days: int = DEFAULT_RECENT_DAYS,
    on_progress: Callable[[int, int, str, str], None] | None = None,
    on_status: Callable[[str], None] | None = None,
    workers: int = 4,
) -> dict[str, Any]:
    target_serial = serial or require_connected_serial(adb_bin)
    dest_dir.mkdir(parents=True, exist_ok=True)
    remote_files = list_remote_stickers(
        adb_bin,
        serial=target_serial,
        remote_dirs=remote_dirs,
        scope=scope,
        recent_days=recent_days,
        on_status=on_status,
    )
    total = len(remote_files)
    pulled = 0
    skipped = 0
    failed = 0
    errors: list[str] = []
    missing: list[RemoteSticker] = []
    phone_meta: dict[str, dict[str, Any]] = {}

    for item in remote_files:
        phone_meta[item.name] = {
            "source": item.source,
            "phone_mtime": item.mtime,
            "favorite": item.favorite,
        }
        if (dest_dir / item.name).is_file():
            skipped += 1
        else:
            missing.append(item)

    completed = skipped
    if skipped and on_progress:
        on_progress(completed, total, "", "skipped")

    def _pull_one(item: RemoteSticker) -> tuple[str, bool, str]:
        local_path = dest_dir / item.name
        proc = _run_adb(
            adb_bin,
            ["pull", "-a", f"{item.remote_dir}/{item.name}", str(local_path)],
            serial=target_serial,
            timeout=60.0,
        )
        if proc.returncode == 0 and local_path.is_file():
            return item.name, True, ""
        msg = (proc.stderr or proc.stdout).strip() or f"exit code {proc.returncode}"
        local_path.unlink(missing_ok=True)
        return item.name, False, msg

    if missing:
        max_workers = max(1, min(workers, len(missing)))
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futures = [pool.submit(_pull_one, item) for item in missing]
            for fut in as_completed(futures):
                filename, ok, err_msg = fut.result()
                completed += 1
                if ok:
                    pulled += 1
                    outcome = "pulled"
                else:
                    failed += 1
                    errors.append(f"{filename}: {err_msg}")
                    phone_meta.pop(filename, None)
                    outcome = "failed"
                if on_progress:
                    on_progress(completed, total, filename, outcome)

    return {
        "scope": scope,
        "found": total,
        "pulled": pulled,
        "skipped": skipped,
        "failed": failed,
        "errors": errors,
        "phone_meta": phone_meta,
    }
