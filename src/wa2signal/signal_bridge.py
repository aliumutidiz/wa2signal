from __future__ import annotations

import io
import json
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import segno

MAX_STICKERS_PER_PACK = 200
DEFAULT_DEVICE_NAME = "StickerBridge"

_LINK_URI_RE = re.compile(r"((?:sgnl://linkdevice|tsdevice:/)\S+)")
_PACK_ID_RE = re.compile(r"pack_id=([0-9a-fA-F]+)")
_PACK_KEY_RE = re.compile(r"pack_key=([0-9a-fA-F]+)")
_ACCOUNT_NUMBER_RE = re.compile(r"(\+\d{6,20})")


class SignalError(RuntimeError):
    """Raised when signal-cli fails or returns unexpected output."""


def build_pack_urls(pack_id: str, pack_key: str) -> tuple[str, str]:
    signal_art_url = f"https://signal.art/addstickers/#pack_id={pack_id}&pack_key={pack_key}"
    sgnl_uri = f"sgnl://addstickers?pack_id={pack_id}&pack_key={pack_key}"
    return signal_art_url, sgnl_uri


def split_into_packs(
    filenames: Sequence[str],
    title: str,
    *,
    max_per_pack: int = MAX_STICKERS_PER_PACK,
) -> list[tuple[str, list[str]]]:
    if not filenames:
        return []
    if max_per_pack < 1:
        raise ValueError("max_per_pack must be >= 1")

    chunks = [list(filenames[i : i + max_per_pack]) for i in range(0, len(filenames), max_per_pack)]
    if len(chunks) == 1:
        return [(title, chunks[0])]
    total = len(chunks)
    return [(f"{title} ({idx}/{total})", chunk) for idx, chunk in enumerate(chunks, start=1)]


def build_manifest(
    title: str,
    author: str,
    staged_stickers: Sequence[tuple[str, str]],
) -> dict[str, Any]:
    if not staged_stickers:
        raise ValueError("Cannot build a sticker pack manifest with zero stickers")
    cover_file, cover_emoji = staged_stickers[0]
    return {
        "title": title,
        "author": author,
        "cover": {
            "file": cover_file,
            "emoji": cover_emoji,
        },
        "stickers": [{"file": filename, "emoji": emoji} for filename, emoji in staged_stickers],
    }


def parse_pack_upload_output(output: str) -> tuple[str, str]:
    # Try JSON first in case --output=json or structured output was emitted.
    for line in output.splitlines():
        stripped = line.strip()
        if not stripped.startswith("{"):
            continue
        try:
            payload = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        pack_id = payload.get("packId") or payload.get("pack_id")
        pack_key = payload.get("packKey") or payload.get("pack_key")
        if pack_id and pack_key:
            return str(pack_id), str(pack_key)

    id_match = _PACK_ID_RE.search(output)
    key_match = _PACK_KEY_RE.search(output)
    if id_match and key_match:
        return id_match.group(1), key_match.group(1)

    excerpt = output.strip()[:300] or "(empty output)"
    raise SignalError(f"Could not parse pack_id/pack_key from signal-cli output: {excerpt}")


def parse_accounts_output(output: str) -> list[str]:
    stripped = output.strip()
    if not stripped:
        return []

    try:
        parsed = json.loads(stripped)
    except json.JSONDecodeError:
        parsed = None

    if isinstance(parsed, list):
        accounts: list[str] = []
        for item in parsed:
            if isinstance(item, str) and item.strip():
                accounts.append(item.strip())
            elif isinstance(item, dict):
                number = item.get("number") or item.get("username") or item.get("account")
                if number:
                    accounts.append(str(number))
        if accounts:
            return accounts

    found: list[str] = []
    for line in stripped.splitlines():
        match = _ACCOUNT_NUMBER_RE.search(line)
        if match and match.group(1) not in found:
            found.append(match.group(1))
    return found


def generate_qr_svg(uri: str) -> str:
    # Standard black-on-white with a 4-module quiet zone; inverted dark-mode QR
    # codes are rejected by mobile scanners including Signal's built-in reader.
    qr = segno.make(uri, error="m")
    buf = io.BytesIO()
    qr.save(buf, kind="svg", xmldecl=False, scale=5, border=4, dark="#000000", light="#ffffff")
    return buf.getvalue().decode("utf-8")


def _base_cmd(signal_cli_bin: str, config_dir: Path | None = None) -> list[str]:
    cmd = [signal_cli_bin]
    if config_dir is not None:
        cmd.extend(["--config", str(config_dir)])
    return cmd


def list_accounts(signal_cli_bin: str | None, *, config_dir: Path | None = None) -> list[str]:
    if not signal_cli_bin:
        return []

    for extra_args in (["--output=json", "listAccounts"], ["listAccounts"]):
        cmd = _base_cmd(signal_cli_bin, config_dir) + extra_args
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
        except (OSError, subprocess.TimeoutExpired):
            return []

        if proc.returncode == 0:
            return parse_accounts_output(proc.stdout)

    return []


def upload_sticker_pack(
    signal_cli_bin: str,
    account: str,
    title: str,
    author: str,
    stickers: Sequence[tuple[Path, str]],
    *,
    config_dir: Path | None = None,
) -> dict[str, Any]:
    if not stickers:
        raise SignalError("No stickers provided for upload")
    if len(stickers) > MAX_STICKERS_PER_PACK:
        raise SignalError(f"Pack exceeds Signal's {MAX_STICKERS_PER_PACK}-sticker limit")

    with tempfile.TemporaryDirectory(prefix="wa2signal-pack-") as tmp_dir:
        pack_dir = Path(tmp_dir)
        staged: list[tuple[str, str]] = []
        for idx, (src_path, emoji) in enumerate(stickers):
            dest_name = f"{idx:03d}.webp"
            shutil.copy2(src_path, pack_dir / dest_name)
            staged.append((dest_name, emoji))

        manifest = build_manifest(title, author, staged)
        manifest_path = pack_dir / "manifest.json"
        manifest_path.write_text(
            json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8"
        )

        cmd = _base_cmd(signal_cli_bin, config_dir)
        if account:
            cmd.extend(["-a", account])
        cmd.extend(["uploadStickerPack", str(manifest_path)])

        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=300.0,
                shell=False,
                check=False,
            )
        except OSError as exc:
            raise SignalError(f"Failed to execute signal-cli: {exc}") from exc
        except subprocess.TimeoutExpired as exc:
            raise SignalError("signal-cli uploadStickerPack timed out") from exc

        combined = "\n".join(part for part in (proc.stdout, proc.stderr) if part)
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout).strip() or f"exit code {proc.returncode}"
            raise SignalError(f"signal-cli upload failed: {detail}")

        pack_id, pack_key = parse_pack_upload_output(combined)
        url, sgnl_uri = build_pack_urls(pack_id, pack_key)
        return {
            "pack_id": pack_id,
            "pack_key": pack_key,
            "title": title,
            "author": author,
            "sticker_count": len(stickers),
            "url": url,
            "sgnl_uri": sgnl_uri,
            "created_at": datetime.now(UTC).isoformat(),
        }


class LinkSessionManager:
    """Manages an interactive `signal-cli link` background process."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._proc: subprocess.Popen[str] | None = None
        self._state: str = "idle"
        self._uri: str | None = None
        self._qr_svg: str | None = None
        self._error: str | None = None

    def start(
        self,
        signal_cli_bin: str,
        *,
        config_dir: Path | None = None,
        device_name: str = DEFAULT_DEVICE_NAME,
        uri_timeout: float = 15.0,
    ) -> dict[str, Any]:
        self.cancel()

        cmd = _base_cmd(signal_cli_bin, config_dir) + ["link", "-n", device_name]
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                shell=False,
            )
        except OSError as exc:
            raise SignalError(f"Failed to start signal-cli link: {exc}") from exc

        uri_ready = threading.Event()
        with self._lock:
            self._proc = proc
            self._state = "waiting_uri"
            self._uri = None
            self._qr_svg = None
            self._error = None

        thread = threading.Thread(
            target=self._watch_process,
            args=(proc, uri_ready),
            name="signal-cli-link",
            daemon=True,
        )
        thread.start()

        uri_ready.wait(timeout=uri_timeout)
        return self.status()

    def _watch_process(self, proc: subprocess.Popen[str], uri_ready: threading.Event) -> None:
        stderr_lines: list[str] = []

        def _drain_stderr() -> None:
            if proc.stderr is None:
                return
            for line in proc.stderr:
                stderr_lines.append(line.strip())

        err_thread = threading.Thread(target=_drain_stderr, daemon=True)
        err_thread.start()

        if proc.stdout is not None:
            for line in proc.stdout:
                match = _LINK_URI_RE.search(line)
                if match:
                    uri = match.group(1)
                    qr_svg = generate_qr_svg(uri)
                    with self._lock:
                        if self._proc is proc:
                            self._uri = uri
                            self._qr_svg = qr_svg
                            self._state = "awaiting_scan"
                    uri_ready.set()

        returncode = proc.wait()
        err_thread.join(timeout=2.0)

        with self._lock:
            if self._proc is not proc:
                uri_ready.set()
                return
            self._proc = None
            if self._state == "cancelled":
                uri_ready.set()
                return
            if returncode == 0:
                self._state = "linked"
                self._error = None
            else:
                self._state = "failed"
                detail = " ".join(part for part in stderr_lines if part).strip()
                self._error = detail or f"signal-cli link exited with code {returncode}"
        uri_ready.set()

    def status(self) -> dict[str, Any]:
        with self._lock:
            active = self._proc is not None and self._proc.poll() is None
            return {
                "active": active,
                "state": self._state,
                "uri": self._uri,
                "qr_svg": self._qr_svg,
                "error": self._error,
            }

    def cancel(self) -> dict[str, Any]:
        with self._lock:
            proc = self._proc
            if proc is not None and proc.poll() is None:
                self._state = "cancelled"
                if sys.platform == "win32":
                    # Kill the full process tree so signal-cli.bat does not orphan java.exe.
                    subprocess.run(
                        ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                        capture_output=True,
                        shell=False,
                        check=False,
                    )
                else:
                    proc.terminate()
                try:
                    proc.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
            self._proc = None
            self._uri = None
            self._qr_svg = None
            self._error = None
            if self._state != "idle":
                self._state = "idle"
            return self.status()
