from __future__ import annotations

from pathlib import Path

from conftest import make_animated_webp, make_static_webp
from wa2signal.analyzer import (
    MAX_SIZE_BYTES,
    analyze_webp,
    extract_whatsapp_exif,
    parse_stk_timestamp,
    scan_workspace,
    sticker_sort_key,
)
from wa2signal.config import Settings
from wa2signal.state import StateStore


def test_analyze_valid_static_webp(tmp_path: Path) -> None:
    path = make_static_webp(tmp_path / "valid.webp", size=(512, 512))
    info = analyze_webp(path)
    assert info["valid"] is True
    assert info["status"] == "ready"
    assert info["reason"] == ""
    assert info["width"] == 512
    assert info["height"] == 512
    assert info["is_animated"] is False
    assert info["size_bytes"] <= MAX_SIZE_BYTES


def test_analyze_wrong_dimensions_is_fixable(tmp_path: Path) -> None:
    path = make_static_webp(tmp_path / "small.webp", size=(384, 512))
    info = analyze_webp(path)
    assert info["status"] == "fixable"
    assert "384x512" in info["reason"]


def test_analyze_oversized_static_is_fixable(tmp_path: Path) -> None:
    path = make_static_webp(tmp_path / "huge.webp", size=(512, 512), noisy=True, lossless=True)
    assert path.stat().st_size > MAX_SIZE_BYTES
    info = analyze_webp(path)
    assert info["status"] == "fixable"
    assert "KB" in info["reason"]


def test_analyze_over_3s_animated_is_fixable(tmp_path: Path) -> None:
    path = make_animated_webp(tmp_path / "long.webp", frame_count=42, frame_duration_ms=100)
    info = analyze_webp(path)
    assert info["is_animated"] is True
    assert info["duration_ms"] == 4200
    assert info["status"] == "fixable"
    assert "4.2s" in info["reason"]


def test_analyze_corrupt_file_is_unrecoverable(tmp_path: Path) -> None:
    path = tmp_path / "broken.webp"
    path.write_bytes(b"RIFF\x00\x00\x00\x00WEBPnot-a-valid-image")
    info = analyze_webp(path)
    assert info["valid"] is False
    assert info["status"] == "unrecoverable"


def test_analyze_lottie_zip_is_labeled_unsupported(tmp_path: Path) -> None:
    path = tmp_path / "lottie.webp"
    path.write_bytes(b"PK\x03\x04\x14\x00\x08\x08\x08\x00fake-lottie-zip")
    info = analyze_webp(path)
    assert info["valid"] is False
    assert info["status"] == "unrecoverable"
    assert "Lottie/ZIP" in info["reason"]


def test_scan_workspace_uses_cache_and_stays_clean_when_missing(tmp_path: Path) -> None:
    fresh = Settings(workspace_dir=tmp_path / "uncreated")
    store = StateStore(fresh.state_file)
    assert scan_workspace(fresh, store) == []
    assert not fresh.workspace_dir.exists()

    fresh.ensure_workspace()
    make_static_webp(fresh.raw_dir / "a.webp")
    first = scan_workspace(fresh, store)
    assert len(first) == 1
    assert first[0]["status"] == "ready"
    assert fresh.state_file.is_file()

    second = scan_workspace(fresh, store)
    assert second == first


def test_extract_whatsapp_exif_metadata() -> None:
    payload = (
        b"Exif\x00\x00"
        b'{"sticker-pack-id":"123","sticker-pack-name":"\\u200eMy Pack",'
        b'"sticker-pack-publisher":"Creator","emojis":["\\ud83d\\ude02"]}'
    )
    name, publisher, emoji = extract_whatsapp_exif(payload)
    assert name == "My Pack"
    assert publisher == "Creator"
    assert emoji == "😂"
    assert extract_whatsapp_exif(None) == ("", "", "")


def test_sorting_prioritizes_recent_chat_stickers_over_stock_packs() -> None:
    ts_old = parse_stk_timestamp("STK-20250101-WA0001.webp")
    ts_new = parse_stk_timestamp("STK-20261208-WA0002.webp")
    assert ts_new > ts_old > 0

    records = [
        {"filename": "zzzzStockPackBase64==.webp", "source": "pack", "phone_mtime": ts_new + 999},
        {"filename": "STK-20250101-WA0001.webp", "source": "chat", "phone_mtime": ts_old},
        {"filename": "STK-20261208-WA0002.webp", "source": "chat", "phone_mtime": ts_new},
    ]
    ordered = sorted(records, key=lambda r: sticker_sort_key(r, "recent"))
    assert [r["filename"] for r in ordered] == [
        "STK-20261208-WA0002.webp",
        "STK-20250101-WA0001.webp",
        "zzzzStockPackBase64==.webp",
    ]
