from __future__ import annotations

import hashlib
from unittest.mock import patch

from conftest import make_animated_webp, make_static_webp
from wa2signal.analyzer import MAX_DURATION_MS, MAX_SIZE_BYTES, analyze_webp
from wa2signal.config import Settings
from wa2signal.optimizer import optimize_sticker
from wa2signal.state import StateStore


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def test_optimize_static_wrong_dimensions_preserves_raw(
    workspace_settings: Settings,
    state_store: StateStore,
) -> None:
    raw = make_static_webp(workspace_settings.raw_dir / "rect.webp", size=(320, 480))
    before_hash = _sha256(raw.read_bytes())

    record = optimize_sticker("rect.webp", workspace_settings, state_store)

    assert record["status"] == "ready"
    assert record["optimized"] is True
    assert record["width"] == 512
    assert record["height"] == 512
    assert record["size_bytes"] <= MAX_SIZE_BYTES
    assert _sha256(raw.read_bytes()) == before_hash
    assert (workspace_settings.optimized_dir / "rect.webp").is_file()


def test_optimize_oversized_static_under_limit(
    workspace_settings: Settings,
    state_store: StateStore,
) -> None:
    raw = make_static_webp(
        workspace_settings.raw_dir / "oversized.webp",
        size=(512, 512),
        noisy=True,
        lossless=True,
    )
    assert raw.stat().st_size > MAX_SIZE_BYTES

    record = optimize_sticker("oversized.webp", workspace_settings, state_store)
    assert record["status"] == "ready"
    assert record["size_bytes"] <= MAX_SIZE_BYTES
    assert record["width"] == 512
    assert record["height"] == 512


def test_optimize_long_animated_trims_to_3s(
    workspace_settings: Settings,
    state_store: StateStore,
) -> None:
    raw = make_animated_webp(
        workspace_settings.raw_dir / "long_anim.webp",
        size=(400, 400),
        frame_count=45,
        frame_duration_ms=100,
    )
    assert analyze_webp(raw)["duration_ms"] == 4500

    record = optimize_sticker("long_anim.webp", workspace_settings, state_store)
    assert record["status"] == "ready"
    assert record["is_animated"] is True
    assert record["width"] == 512
    assert record["height"] == 512
    assert record["duration_ms"] <= MAX_DURATION_MS
    assert record["size_bytes"] <= MAX_SIZE_BYTES


def test_optimize_oversized_animated_reduces_size(
    workspace_settings: Settings,
    state_store: StateStore,
) -> None:
    raw = make_animated_webp(
        workspace_settings.raw_dir / "heavy_anim.webp",
        size=(512, 512),
        frame_count=12,
        frame_duration_ms=100,
        noisy=True,
        quality=95,
    )
    assert raw.stat().st_size > MAX_SIZE_BYTES

    record = optimize_sticker("heavy_anim.webp", workspace_settings, state_store)
    assert record["status"] == "ready"
    assert record["size_bytes"] <= MAX_SIZE_BYTES
    assert record["duration_ms"] <= MAX_DURATION_MS
    assert record["width"] == 512
    assert record["height"] == 512


def test_optimize_corrupt_remains_unrecoverable(
    workspace_settings: Settings,
    state_store: StateStore,
) -> None:
    (workspace_settings.raw_dir / "corrupt.webp").write_bytes(b"not a webp")
    record = optimize_sticker("corrupt.webp", workspace_settings, state_store)
    assert record["status"] == "unrecoverable"
    assert not (workspace_settings.optimized_dir / "corrupt.webp").exists()


def test_optimize_uncompressible_marks_unrecoverable_in_state(
    workspace_settings: Settings,
    state_store: StateStore,
) -> None:
    make_static_webp(workspace_settings.raw_dir / "stubborn.webp", size=(400, 400))
    with patch("wa2signal.optimizer._optimize_static", return_value=None):
        record = optimize_sticker("stubborn.webp", workspace_settings, state_store)
    assert record["status"] == "unrecoverable"
    assert "300 KB" in record["reason"]
    assert not (workspace_settings.optimized_dir / "stubborn.webp").exists()
