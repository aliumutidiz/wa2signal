from __future__ import annotations

import datetime as dt
import json
import re
import struct
from pathlib import Path
from typing import Any

from PIL import Image, ImageSequence, UnidentifiedImageError

from .config import Settings
from .state import StateStore

MAX_SIZE_BYTES = 307_200
REQUIRED_WIDTH = 512
REQUIRED_HEIGHT = 512
MAX_DURATION_MS = 3000
CACHE_SCHEMA = 4

# Many WebP encoders emit 0ms frame duration; viewers render those at ~100ms,
# so treat zero-duration animated frames conservatively during inspection.
_ZERO_FRAME_FALLBACK_MS = 40
_BIDI_MARKS = "\u200e\u200f\u202a\u202b\u202c\u202d\u202e"
_STK_DATE_RE = re.compile(r"^STK-(\d{4})(\d{2})(\d{2})-WA(\d+)", re.IGNORECASE)
_CREATOR_MARKERS = (
    "whatsapp çıkartma oluşturucu",
    "whatsapp sticker maker",
    "whatsapp sticker creator",
    "whatsapp",
)


def _clean_text(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return value.strip(_BIDI_MARKS + " \t\r\n")


def parse_stk_timestamp(filename: str) -> int:
    """Extract an approximate Unix timestamp from WhatsApp's STK-YYYYMMDD-WAxxxx naming."""
    match = _STK_DATE_RE.match(filename)
    if not match:
        return 0
    year, month, day, seq = (int(g) for g in match.groups())
    try:
        base = int(dt.datetime(year, month, day, tzinfo=dt.UTC).timestamp())
    except ValueError:
        return 0
    return base + min(seq, 86399)


def is_self_created_sticker(pack_name: str, pack_publisher: str) -> bool:
    pub = pack_publisher.casefold()
    if pub in ("you", "me", "ben", "sen"):
        return True
    if any(marker in pub for marker in _CREATOR_MARKERS[:3]):
        return True
    return pack_name == "" and "whatsapp" in pub


def infer_source(filename: str, phone_meta: dict[str, Any] | None) -> str:
    if phone_meta and phone_meta.get("source") in ("favorite", "chat", "pack"):
        return str(phone_meta["source"])
    if _STK_DATE_RE.match(filename):
        return "chat"
    return "pack" if ("=" in filename and len(filename) > 30) else "chat"


def extract_whatsapp_exif(exif_bytes: bytes | None) -> tuple[str, str, str]:
    """Parse WhatsApp sticker EXIF JSON for (pack_name, pack_publisher, first_emoji)."""
    if not exif_bytes or b"sticker-pack" not in exif_bytes:
        return "", "", ""
    start = exif_bytes.find(b"{")
    end = exif_bytes.rfind(b"}")
    if start == -1 or end <= start:
        return "", "", ""
    try:
        meta = json.loads(exif_bytes[start : end + 1].decode("utf-8", errors="replace"))
    except json.JSONDecodeError:
        return "", "", ""
    if not isinstance(meta, dict):
        return "", "", ""

    pack_name = _clean_text(meta.get("sticker-pack-name"))
    pack_publisher = _clean_text(meta.get("sticker-pack-publisher"))
    emoji = ""
    emojis = meta.get("emojis")
    if isinstance(emojis, list) and emojis:
        emoji = _clean_text(emojis[0])
    return pack_name, pack_publisher, emoji


def _file_signature(path: Path) -> list[int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return [st.st_mtime_ns, st.st_size]


def _parse_riff_webp(data: bytes) -> dict[str, Any] | None:
    """Inspect a WebP RIFF container directly without decompressing pixel frames.

    Parsing chunk headers avoids decoding thousands of VP8/VP8L bitmaps when
    scanning large sticker collections while still reading exact dimensions,
    ANMF frame durations, and WhatsApp EXIF metadata.
    """
    n = len(data)
    if n < 16 or data[:4] != b"RIFF" or data[8:12] != b"WEBP":
        return None

    pos = 12
    width = 0
    height = 0
    is_animated_flag = False
    anmf_count = 0
    has_static_frame = False
    duration_ms = 0
    exif_bytes: bytes | None = None

    while pos + 8 <= n:
        fourcc = data[pos : pos + 4]
        chunk_size = struct.unpack_from("<I", data, pos + 4)[0]
        pos += 8
        if pos + chunk_size > n:
            return None

        if fourcc == b"VP8X" and chunk_size >= 10:
            flags = data[pos]
            is_animated_flag = bool(flags & 0x02)
            width = 1 + int.from_bytes(data[pos + 4 : pos + 7], "little")
            height = 1 + int.from_bytes(data[pos + 7 : pos + 10], "little")
        elif fourcc == b"VP8 " and chunk_size >= 10:
            if data[pos + 3 : pos + 6] != b"\x9d\x01\x2a":
                return None
            if width == 0 or height == 0:
                width = struct.unpack_from("<H", data, pos + 6)[0] & 0x3FFF
                height = struct.unpack_from("<H", data, pos + 8)[0] & 0x3FFF
            has_static_frame = True
        elif fourcc == b"VP8L" and chunk_size >= 5:
            if data[pos] != 0x2F:
                return None
            if width == 0 or height == 0:
                bits = struct.unpack_from("<I", data, pos + 1)[0]
                width = (bits & 0x3FFF) + 1
                height = ((bits >> 14) & 0x3FFF) + 1
            has_static_frame = True
        elif fourcc == b"ANMF" and chunk_size >= 16:
            anmf_count += 1
            frame_dur = int.from_bytes(data[pos + 12 : pos + 15], "little")
            duration_ms += frame_dur if frame_dur > 0 else _ZERO_FRAME_FALLBACK_MS
        elif fourcc == b"EXIF" and exif_bytes is None:
            exif_bytes = data[pos : pos + chunk_size]

        pos += chunk_size + (chunk_size & 1)

    if width <= 0 or height <= 0 or (anmf_count == 0 and not has_static_frame):
        return None

    is_animated = is_animated_flag and anmf_count > 1
    frame_count = anmf_count if anmf_count > 0 else 1
    if not is_animated:
        duration_ms = 0

    pack_name, pack_publisher, emoji = extract_whatsapp_exif(exif_bytes)
    return {
        "width": width,
        "height": height,
        "is_animated": is_animated,
        "frame_count": frame_count,
        "duration_ms": duration_ms,
        "pack_name": pack_name,
        "pack_publisher": pack_publisher,
        "emoji": emoji,
    }


def _analyze_with_pillow(path: Path) -> dict[str, Any] | None:
    try:
        with Image.open(path) as img:
            width, height = img.size
            pack_name, pack_publisher, emoji = extract_whatsapp_exif(img.info.get("exif"))
            n_frames = int(getattr(img, "n_frames", 1) or 1)
            is_animated = bool(getattr(img, "is_animated", False)) and n_frames > 1
            duration_ms = 0
            if is_animated:
                frame_count = 0
                for frame in ImageSequence.Iterator(img):
                    frame.load()
                    frame_count += 1
                    frame_dur = int(frame.info.get("duration", 0) or 0)
                    duration_ms += frame_dur if frame_dur > 0 else _ZERO_FRAME_FALLBACK_MS
                n_frames = frame_count
            else:
                img.load()
                n_frames = 1
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError, EOFError):
        return None

    return {
        "width": width,
        "height": height,
        "is_animated": is_animated,
        "frame_count": n_frames,
        "duration_ms": duration_ms,
        "pack_name": pack_name,
        "pack_publisher": pack_publisher,
        "emoji": emoji,
    }


def analyze_webp(path: Path) -> dict[str, Any]:
    """Inspect a .webp sticker against Signal's technical limits."""
    try:
        data = path.read_bytes()
    except OSError as exc:
        return {
            "valid": False,
            "status": "unrecoverable",
            "reason": f"Unreadable file: {exc.strerror or exc}",
            "size_bytes": 0,
            "width": 0,
            "height": 0,
            "is_animated": False,
            "frame_count": 0,
            "duration_ms": 0,
            "pack_name": "",
            "pack_publisher": "",
            "emoji": "",
        }

    size_bytes = len(data)

    # WhatsApp Store animated Lottie packs are stored as ZIP archives with a .webp suffix.
    if data[:4] == b"PK\x03\x04":
        return {
            "valid": False,
            "status": "unrecoverable",
            "reason": "Lottie/ZIP sticker (unsupported)",
            "size_bytes": size_bytes,
            "width": 0,
            "height": 0,
            "is_animated": False,
            "frame_count": 0,
            "duration_ms": 0,
            "pack_name": "",
            "pack_publisher": "",
            "emoji": "",
        }

    parsed = _parse_riff_webp(data)
    if parsed is None:
        parsed = _analyze_with_pillow(path)

    if parsed is None:
        return {
            "valid": False,
            "status": "unrecoverable",
            "reason": "Corrupt or unreadable WebP",
            "size_bytes": size_bytes,
            "width": 0,
            "height": 0,
            "is_animated": False,
            "frame_count": 0,
            "duration_ms": 0,
            "pack_name": "",
            "pack_publisher": "",
            "emoji": "",
        }

    width = int(parsed["width"])
    height = int(parsed["height"])
    is_animated = bool(parsed["is_animated"])
    duration_ms = int(parsed["duration_ms"])

    reasons: list[str] = []
    if size_bytes > MAX_SIZE_BYTES:
        reasons.append(f"{size_bytes / 1024:.0f} KB")
    if width != REQUIRED_WIDTH or height != REQUIRED_HEIGHT:
        reasons.append(f"{width}x{height}")
    if is_animated and duration_ms > MAX_DURATION_MS:
        reasons.append(f"{duration_ms / 1000:.1f}s")

    status = "ready" if not reasons else "fixable"
    return {
        "valid": True,
        "status": status,
        "reason": ", ".join(reasons),
        "size_bytes": size_bytes,
        "width": width,
        "height": height,
        "is_animated": is_animated,
        "frame_count": int(parsed["frame_count"]),
        "duration_ms": duration_ms,
        "pack_name": str(parsed["pack_name"]),
        "pack_publisher": str(parsed["pack_publisher"]),
        "emoji": str(parsed["emoji"]),
    }


def build_sticker_record(
    filename: str,
    raw_info: dict[str, Any],
    opt_info: dict[str, Any] | None,
    *,
    version: int,
    source: str = "chat",
    phone_mtime: int = 0,
    favorite: bool = False,
    unrecoverable_reason: str | None = None,
) -> dict[str, Any]:
    if opt_info is not None and opt_info.get("valid"):
        effective = opt_info
        optimized = True
    else:
        effective = raw_info
        optimized = False

    status = str(effective["status"])
    reason = str(effective["reason"])
    if not optimized and unrecoverable_reason and raw_info.get("valid"):
        status = "unrecoverable"
        reason = unrecoverable_reason

    pack_name = str(raw_info.get("pack_name", ""))
    pack_publisher = str(raw_info.get("pack_publisher", ""))
    date_ts = parse_stk_timestamp(filename)
    effective_ts = phone_mtime if phone_mtime > 0 else date_ts
    is_fav = favorite or source == "favorite"

    return {
        "filename": filename,
        "status": status,
        "reason": reason,
        "size_bytes": int(effective["size_bytes"]),
        "width": int(effective["width"]),
        "height": int(effective["height"]),
        "is_animated": bool(effective["is_animated"]),
        "frame_count": int(effective["frame_count"]),
        "duration_ms": int(effective["duration_ms"]),
        "optimized": optimized,
        "raw_size_bytes": int(raw_info["size_bytes"]),
        "raw_status": str(raw_info["status"]),
        "pack_name": pack_name,
        "pack_publisher": pack_publisher,
        "emoji": str(raw_info.get("emoji", "")),
        "is_created": is_self_created_sticker(pack_name, pack_publisher),
        "is_favorite": is_fav,
        "source": source,
        "phone_mtime": effective_ts,
        "date_ts": date_ts,
        "version": version,
    }


def sticker_sort_key(record: dict[str, Any], sort: str = "recent") -> tuple[Any, ...]:
    if sort == "size":
        return (-int(record["size_bytes"]), record["filename"].lower())
    if sort == "pack":
        pack = (record.get("pack_name") or record.get("pack_publisher") or "\uffff").casefold()
        return (pack, -int(record.get("phone_mtime", 0)), record["filename"].lower())
    if sort == "date":
        is_chat = 0 if record.get("source") != "pack" else 1
        return (is_chat, -int(record.get("date_ts", 0)), record["filename"].lower())
    # Default: favorites and personal chat stickers first, most recently used at the top.
    tier = 0 if record.get("is_favorite") else (1 if record.get("source") != "pack" else 2)
    return (tier, -int(record.get("phone_mtime", 0)), record["filename"].lower())


def analyze_single_sticker(
    filename: str,
    settings: Settings,
    store: StateStore,
    *,
    unrecoverable_reason: str | None = None,
    persist: bool = True,
) -> dict[str, Any]:
    raw_path = settings.raw_dir / filename
    opt_path = settings.optimized_dir / filename
    raw_sig = _file_signature(raw_path)
    opt_sig = _file_signature(opt_path)
    meta = store.get_phone_meta().get(filename)
    source = infer_source(filename, meta)
    phone_mtime = int(meta.get("phone_mtime", 0)) if meta else 0
    is_fav = bool(meta.get("favorite", False)) if meta else False

    raw_info = analyze_webp(raw_path)
    opt_info = analyze_webp(opt_path) if opt_sig is not None else None
    version = opt_sig[0] if opt_sig is not None else (raw_sig[0] if raw_sig is not None else 0)
    record = build_sticker_record(
        filename,
        raw_info,
        opt_info,
        version=version,
        source=source,
        phone_mtime=phone_mtime,
        favorite=is_fav,
        unrecoverable_reason=unrecoverable_reason,
    )
    store.set_sticker_entry(
        filename,
        {
            "schema": CACHE_SCHEMA,
            "raw_sig": raw_sig,
            "opt_sig": opt_sig,
            "raw_info": raw_info,
            "opt_info": opt_info,
            "unrecoverable_reason": unrecoverable_reason,
            "record": record,
        },
        persist=persist,
    )
    return record


def scan_workspace(
    settings: Settings, store: StateStore, *, force: bool = False
) -> list[dict[str, Any]]:
    if not settings.raw_dir.is_dir():
        return []

    raw_files = [
        p for p in settings.raw_dir.iterdir() if p.is_file() and p.suffix.lower() == ".webp"
    ]
    cached = {} if force else store.get_sticker_cache()
    phone_meta_map = store.get_phone_meta()
    next_cache: dict[str, dict[str, Any]] = {}
    records: list[dict[str, Any]] = []
    dirty = force or (len(cached) != len(raw_files))

    for raw_path in raw_files:
        filename = raw_path.name
        opt_path = settings.optimized_dir / filename
        raw_sig = _file_signature(raw_path)
        opt_sig = _file_signature(opt_path)
        meta = phone_meta_map.get(filename)
        source = infer_source(filename, meta)
        phone_mtime = int(meta.get("phone_mtime", 0)) if meta else 0
        is_fav = (bool(meta.get("favorite", False)) if meta else False) or source == "favorite"
        expected_ts = phone_mtime if phone_mtime > 0 else parse_stk_timestamp(filename)

        prev = cached.get(filename)
        if (
            prev is not None
            and prev.get("schema") == CACHE_SCHEMA
            and prev.get("raw_sig") == raw_sig
            and prev.get("opt_sig") == opt_sig
            and isinstance(prev.get("record"), dict)
            and prev["record"].get("source") == source
            and prev["record"].get("phone_mtime") == expected_ts
            and bool(prev["record"].get("is_favorite", False)) == is_fav
        ):
            next_cache[filename] = prev
            records.append(prev["record"])
            continue

        dirty = True
        raw_info = (
            prev["raw_info"]
            if (
                prev is not None
                and prev.get("schema") in (3, CACHE_SCHEMA)
                and prev.get("raw_sig") == raw_sig
                and isinstance(prev.get("raw_info"), dict)
            )
            else analyze_webp(raw_path)
        )
        opt_info = analyze_webp(opt_path) if opt_sig is not None else None
        unrecoverable_reason = (
            prev.get("unrecoverable_reason")
            if prev is not None and prev.get("raw_sig") == raw_sig and opt_sig is None
            else None
        )
        version = opt_sig[0] if opt_sig is not None else (raw_sig[0] if raw_sig is not None else 0)
        record = build_sticker_record(
            filename,
            raw_info,
            opt_info,
            version=version,
            source=source,
            phone_mtime=phone_mtime,
            favorite=is_fav,
            unrecoverable_reason=unrecoverable_reason,
        )
        next_cache[filename] = {
            "schema": CACHE_SCHEMA,
            "raw_sig": raw_sig,
            "opt_sig": opt_sig,
            "raw_info": raw_info,
            "opt_info": opt_info,
            "unrecoverable_reason": unrecoverable_reason,
            "record": record,
        }
        records.append(record)

    records.sort(key=lambda r: sticker_sort_key(r, "recent"))

    if dirty and (next_cache or settings.state_file.is_file()):
        store.update_sticker_cache(next_cache, replace=True)

    return records
