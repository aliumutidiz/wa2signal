from __future__ import annotations

import os
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

from wa2signal.config import Settings
from wa2signal.state import StateStore


def make_static_webp(
    path: Path,
    *,
    size: tuple[int, int] = (512, 512),
    noisy: bool = False,
    quality: int = 85,
    lossless: bool = False,
) -> Path:
    if noisy:
        rng = os.urandom(size[0] * size[1] * 4)
        img = Image.frombytes("RGBA", size, rng)
    else:
        w, h = size
        img = Image.new("RGBA", size, (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)
        draw.ellipse((w // 12, h // 12, w - w // 12, h - h // 12), fill=(75, 116, 159, 255))
        draw.rectangle((w // 4, h // 4, w - w // 4, h - h // 4), fill=(228, 228, 231, 255))
    img.save(path, format="WEBP", quality=quality, lossless=lossless)
    return path


def make_animated_webp(
    path: Path,
    *,
    size: tuple[int, int] = (512, 512),
    frame_count: int = 12,
    frame_duration_ms: int = 100,
    noisy: bool = False,
    quality: int = 85,
) -> Path:
    frames: list[Image.Image] = []
    for idx in range(frame_count):
        if noisy:
            # Textured RGB frames exceed 300 KB at q=95 and compress under lossy WebP.
            small = Image.frombytes("RGB", (96, 96), os.urandom(96 * 96 * 3))
            img = small.resize(size, Image.Resampling.BILINEAR).convert("RGBA")
        else:
            img = Image.new("RGBA", size, (0, 0, 0, 0))
            draw = ImageDraw.Draw(img)
            shift = (idx * 18) % max(1, size[0] - 120)
            draw.rectangle((shift, 120, shift + 100, 220), fill=(76, 154, 108, 255))
        frames.append(img)

    frames[0].save(
        path,
        format="WEBP",
        save_all=True,
        append_images=frames[1:],
        duration=[frame_duration_ms] * frame_count,
        loop=0,
        quality=quality,
    )
    return path


@pytest.fixture
def workspace_settings(tmp_path: Path) -> Settings:
    ws = tmp_path / "workspace"
    settings = Settings(workspace_dir=ws)
    settings.ensure_workspace()
    return settings


@pytest.fixture
def state_store(workspace_settings: Settings) -> StateStore:
    return StateStore(workspace_settings.state_file)
