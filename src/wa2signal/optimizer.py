from __future__ import annotations

import io
import os
import tempfile
from pathlib import Path
from typing import Any

from PIL import Image, ImageSequence, UnidentifiedImageError

from .analyzer import (
    MAX_DURATION_MS,
    REQUIRED_HEIGHT,
    REQUIRED_WIDTH,
    analyze_single_sticker,
    analyze_webp,
)
from .config import Settings
from .state import StateStore

TARGET_MAX_BYTES = 295 * 1024
CANVAS_SIZE = (REQUIRED_WIDTH, REQUIRED_HEIGHT)
_MIN_FRAME_DURATION_MS = 20
_DEFAULT_FRAME_DURATION_MS = 40


def _fit_on_canvas(
    frame: Image.Image,
    *,
    scale: float = 1.0,
    resample: Image.Resampling = Image.Resampling.LANCZOS,
) -> Image.Image:
    rgba = frame if frame.mode == "RGBA" else frame.convert("RGBA")
    if scale == 1.0 and rgba.size == CANVAS_SIZE:
        return rgba

    box_w = max(1, round(REQUIRED_WIDTH * scale))
    box_h = max(1, round(REQUIRED_HEIGHT * scale))

    src_w, src_h = rgba.size
    ratio = min(box_w / src_w, box_h / src_h)
    new_w = max(1, round(src_w * ratio))
    new_h = max(1, round(src_h * ratio))

    resized = rgba.resize((new_w, new_h), resample) if (new_w, new_h) != (src_w, src_h) else rgba
    canvas = Image.new("RGBA", CANVAS_SIZE, (0, 0, 0, 0))
    offset_x = (REQUIRED_WIDTH - new_w) // 2
    offset_y = (REQUIRED_HEIGHT - new_h) // 2
    canvas.paste(resized, (offset_x, offset_y), resized)
    return canvas


def _save_static_bytes(img: Image.Image, quality: int) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="WEBP", quality=quality, method=6)
    return buf.getvalue()


def _optimize_static(img: Image.Image) -> bytes | None:
    canvas = _fit_on_canvas(img, scale=1.0)

    # Try high quality first; if oversized, binary-search quality in [30, 85].
    top = _save_static_bytes(canvas, 85)
    if len(top) <= TARGET_MAX_BYTES:
        return top

    low_bytes = _save_static_bytes(canvas, 30)
    if len(low_bytes) <= TARGET_MAX_BYTES:
        lo, hi = 30, 85
        best = low_bytes
        while lo <= hi:
            mid = (lo + hi) // 2
            candidate = _save_static_bytes(canvas, mid)
            if len(candidate) <= TARGET_MAX_BYTES:
                best = candidate
                lo = mid + 1
            else:
                hi = mid - 1
        return best

    for scale in (0.9, 0.8, 0.7, 0.6):
        scaled = _fit_on_canvas(img, scale=scale)
        for quality in (45, 35, 30):
            candidate = _save_static_bytes(scaled, quality)
            if len(candidate) <= TARGET_MAX_BYTES:
                return candidate

    return None


def _extract_frames(img: Image.Image) -> list[tuple[Image.Image, int]]:
    frames: list[tuple[Image.Image, int]] = []
    for frame in ImageSequence.Iterator(img):
        # Load before reading duration because Pillow decodes WebP frame metadata lazily.
        frame.load()
        duration = int(frame.info.get("duration", 0) or 0)
        if duration <= 0:
            duration = _DEFAULT_FRAME_DURATION_MS
        frames.append((frame.convert("RGBA").copy(), duration))
    return frames


def _trim_frames(
    frames: list[tuple[Image.Image, int]],
    max_duration_ms: int = MAX_DURATION_MS,
) -> list[tuple[Image.Image, int]]:
    if not frames:
        return []
    trimmed: list[tuple[Image.Image, int]] = []
    elapsed = 0
    for image, duration in frames:
        if elapsed >= max_duration_ms:
            break
        remaining = max_duration_ms - elapsed
        if duration <= remaining:
            trimmed.append((image, duration))
            elapsed += duration
        else:
            if not trimmed or remaining >= _MIN_FRAME_DURATION_MS:
                trimmed.append((image, remaining))
                elapsed += remaining
            break
    if not trimmed:
        first_img, first_dur = frames[0]
        trimmed.append((first_img, min(first_dur, max_duration_ms)))
    return trimmed


def _resample_frames(
    frames: list[tuple[Image.Image, int]],
    target_fps: int | None,
) -> list[tuple[Image.Image, int]]:
    if target_fps is None or len(frames) <= 1:
        return frames

    total_ms = sum(dur for _, dur in frames)
    if total_ms <= 0:
        return frames

    step_ms = max(_MIN_FRAME_DURATION_MS, round(1000 / target_fps))
    current_avg_ms = total_ms / len(frames)
    if step_ms <= current_avg_ms * 1.05:
        return frames

    # Build cumulative end timestamps so each sampled timestamp maps cleanly to a source frame.
    ends: list[int] = []
    cursor = 0
    for _, dur in frames:
        cursor += dur
        ends.append(cursor)

    sampled_indices: list[int] = []
    sampled_durations: list[int] = []
    t = 0
    idx = 0
    while t < total_ms:
        while idx < len(ends) - 1 and ends[idx] <= t:
            idx += 1
        chunk = min(step_ms, total_ms - t)
        if sampled_indices and sampled_indices[-1] == idx:
            sampled_durations[-1] += chunk
        else:
            sampled_indices.append(idx)
            sampled_durations.append(chunk)
        t += chunk

    return [(frames[i][0], dur) for i, dur in zip(sampled_indices, sampled_durations, strict=True)]


def _encode_animated_webp(
    frames: list[tuple[Image.Image, int]],
    quality: int,
) -> bytes:
    images = [img for img, _ in frames]
    durations = [dur for _, dur in frames]
    buf = io.BytesIO()
    images[0].save(
        buf,
        format="WEBP",
        save_all=True,
        append_images=images[1:],
        duration=durations,
        loop=0,
        quality=quality,
        method=2,
    )
    return buf.getvalue()


def _optimize_animated(img: Image.Image) -> bytes | None:
    raw_frames = _extract_frames(img)
    trimmed = _trim_frames(raw_frames, MAX_DURATION_MS)
    if not trimmed:
        return None

    if len(trimmed) == 1:
        return _optimize_static(trimmed[0][0])

    # Monotonic compression ladder: cap at 15 FPS first, then step down FPS,
    # quality, and inner canvas scale. Ratio-based skipping avoids wasting passes
    # on heavily oversized clips.
    ladder: tuple[tuple[float, int, int], ...] = (
        (1.0, 15, 72),
        (1.0, 12, 50),
        (1.0, 10, 34),
        (0.85, 10, 34),
        (0.72, 8, 30),
        (0.60, 8, 25),
    )

    scaled_cache: dict[float, list[tuple[Image.Image, int]]] = {}
    idx = 0
    while idx < len(ladder):
        scale, target_fps, quality = ladder[idx]
        if scale not in scaled_cache:
            # Resample before resizing when scaling down so we resize fewer frames.
            base = _resample_frames(trimmed, target_fps) if scale < 1.0 else trimmed
            scaled_cache[scale] = [
                (_fit_on_canvas(frame, scale=scale, resample=Image.Resampling.BILINEAR), dur)
                for frame, dur in base
            ]
        frames_for_pass = _resample_frames(scaled_cache[scale], target_fps)
        candidate = _encode_animated_webp(frames_for_pass, quality)
        size = len(candidate)
        if size <= TARGET_MAX_BYTES:
            return candidate

        ratio = size / TARGET_MAX_BYTES
        if idx == 0 and ratio > 2.5:
            idx = 3
        elif idx == 0 and ratio > 1.5:
            idx = 2
        elif idx == 1 and ratio > 1.8:
            idx = 3
        else:
            idx += 1

    return None


def _write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".opt-", suffix=".webp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(tmp_name, path)
    except OSError:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def generate_thumbnail(src_path: Path, thumb_path: Path, *, max_size: int = 160) -> Path:
    """Create or reuse a small static first-frame WebP thumbnail for fast grid rendering."""
    try:
        src_mtime = src_path.stat().st_mtime_ns
        if thumb_path.is_file() and thumb_path.stat().st_mtime_ns >= src_mtime:
            return thumb_path
    except OSError:
        pass

    with Image.open(src_path) as img:
        img.seek(0)
        frame = img.convert("RGBA")
        frame.thumbnail((max_size, max_size), Image.Resampling.BILINEAR)
        buf = io.BytesIO()
        frame.save(buf, format="WEBP", quality=75, method=2)

    _write_atomic(thumb_path, buf.getvalue())
    return thumb_path


def optimize_sticker(
    filename: str,
    settings: Settings,
    store: StateStore,
    *,
    persist: bool = True,
) -> dict[str, Any]:
    """Optimize a sticker from workspace/raw into workspace/optimized without altering raw."""
    if Path(filename).name != filename:
        raise ValueError(f"Invalid sticker filename: {filename}")

    raw_path = settings.raw_dir / filename
    if not raw_path.is_file():
        raise FileNotFoundError(f"Raw sticker not found: {filename}")

    opt_path = settings.optimized_dir / filename
    thumb_path = settings.thumbs_dir / filename

    try:
        with Image.open(raw_path) as img:
            n_frames = int(getattr(img, "n_frames", 1) or 1)
            is_animated = bool(getattr(img, "is_animated", False)) and n_frames > 1
            encoded = _optimize_animated(img) if is_animated else _optimize_static(img)
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError, EOFError):
        opt_path.unlink(missing_ok=True)
        return analyze_single_sticker(filename, settings, store, persist=persist)

    if encoded is None:
        opt_path.unlink(missing_ok=True)
        return analyze_single_sticker(
            filename,
            settings,
            store,
            unrecoverable_reason="Still >300 KB after max compression",
            persist=persist,
        )

    _write_atomic(opt_path, encoded)
    thumb_path.unlink(missing_ok=True)
    verification = analyze_webp(opt_path)
    if verification["status"] != "ready":
        opt_path.unlink(missing_ok=True)
        return analyze_single_sticker(
            filename,
            settings,
            store,
            unrecoverable_reason=f"Optimization failed validation ({verification['reason']})",
            persist=persist,
        )

    return analyze_single_sticker(
        filename,
        settings,
        store,
        unrecoverable_reason=None,
        persist=persist,
    )
