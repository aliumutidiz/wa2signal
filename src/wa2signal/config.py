from __future__ import annotations

import os
import shutil
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


def _env_path(key: str) -> Path | None:
    value = os.environ.get(key)
    return Path(value).expanduser() if value else None


DEFAULT_PORT = 8742


@dataclass(slots=True)
class Settings:
    host: str = "127.0.0.1"
    port: int = DEFAULT_PORT
    workspace_dir: Path = field(default_factory=lambda: Path("workspace"))
    adb_path: str | None = None
    signal_cli_path: str | None = None
    signal_config_dir: Path | None = None

    @classmethod
    def from_env(
        cls,
        *,
        host: str | None = None,
        port: int | None = None,
        workspace: str | Path | None = None,
    ) -> Settings:
        resolved_host = host or os.environ.get("WA2SIGNAL_HOST", "127.0.0.1")
        resolved_port = (
            port if port is not None else int(os.environ.get("WA2SIGNAL_PORT", str(DEFAULT_PORT)))
        )
        ws = workspace or os.environ.get("WA2SIGNAL_WORKSPACE", "workspace")
        return cls(
            host=resolved_host,
            port=resolved_port,
            workspace_dir=Path(ws).expanduser(),
            adb_path=os.environ.get("WA2SIGNAL_ADB") or None,
            signal_cli_path=os.environ.get("WA2SIGNAL_SIGNAL_CLI") or None,
            signal_config_dir=_env_path("WA2SIGNAL_SIGNAL_CONFIG"),
        )

    @property
    def raw_dir(self) -> Path:
        return self.workspace_dir / "raw"

    @property
    def optimized_dir(self) -> Path:
        return self.workspace_dir / "optimized"

    @property
    def thumbs_dir(self) -> Path:
        return self.workspace_dir / "thumbs"

    @property
    def state_file(self) -> Path:
        return self.workspace_dir / "state.json"

    def ensure_workspace(self) -> None:
        self.raw_dir.mkdir(parents=True, exist_ok=True)
        self.optimized_dir.mkdir(parents=True, exist_ok=True)


def _android_sdk_adb_candidates() -> list[Path]:
    exe = "adb.exe" if sys.platform == "win32" else "adb"
    candidates: list[Path] = []
    for env_var in ("ANDROID_HOME", "ANDROID_SDK_ROOT"):
        root = os.environ.get(env_var)
        if root:
            candidates.append(Path(root) / "platform-tools" / exe)

    home = Path.home()
    if sys.platform == "win32":
        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data:
            candidates.append(Path(local_app_data) / "Android" / "Sdk" / "platform-tools" / exe)
    elif sys.platform == "darwin":
        candidates.append(home / "Library" / "Android" / "sdk" / "platform-tools" / exe)
    else:
        candidates.append(home / "Android" / "Sdk" / "platform-tools" / exe)
    return candidates


def _signal_cli_candidates() -> list[Path]:
    home = Path.home()
    candidates: list[Path] = []
    if sys.platform == "win32":
        exe = "signal-cli.bat"
        local_app_data = os.environ.get("LOCALAPPDATA")
        roots: list[Path] = [home, Path("C:/tools"), Path("C:/"), Path("C:/Program Files")]
        if local_app_data:
            roots.append(Path(local_app_data))
        candidates.append(home / "scoop" / "shims" / exe)
        for root in roots:
            if not root.is_dir():
                continue
            for folder in sorted(root.glob("signal-cli*"), reverse=True):
                candidates.append(folder / "bin" / exe)
                candidates.append(folder / exe)
    else:
        candidates.extend(
            [
                Path("/opt/homebrew/bin/signal-cli"),
                Path("/usr/local/bin/signal-cli"),
                home / ".local" / "bin" / "signal-cli",
            ]
        )
        opt = Path("/opt")
        if opt.is_dir():
            for folder in sorted(opt.glob("signal-cli*"), reverse=True):
                candidates.append(folder / "bin" / "signal-cli")
    return candidates


def find_binary(name: str, override: str | None = None) -> str | None:
    if override:
        override_path = Path(override).expanduser()
        if override_path.is_file():
            return str(override_path)
        found = shutil.which(override)
        if found:
            return found

    found = shutil.which(name)
    if found:
        return found

    if sys.platform == "win32" and name == "signal-cli":
        bat = shutil.which("signal-cli.bat")
        if bat:
            return bat

    if name == "adb":
        for candidate in _android_sdk_adb_candidates():
            if candidate.is_file():
                return str(candidate)
    elif name == "signal-cli":
        for candidate in _signal_cli_candidates():
            if candidate.is_file():
                return str(candidate)

    return None


def check_dependencies(settings: Settings) -> dict[str, dict[str, Any]]:
    checks = [
        ("adb", settings.adb_path, True),
        ("signal-cli", settings.signal_cli_path, True),
        ("ffmpeg", None, False),
        ("ffprobe", None, False),
        ("webpmux", None, False),
        ("img2webp", None, False),
    ]
    result: dict[str, dict[str, Any]] = {}
    for name, override, required in checks:
        path = find_binary(name, override)
        result[name] = {
            "available": path is not None,
            "path": path,
            "required": required,
        }
    return result
