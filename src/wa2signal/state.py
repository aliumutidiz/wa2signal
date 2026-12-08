from __future__ import annotations

import json
import os
import tempfile
import threading
from pathlib import Path
from typing import Any


class StateStore:
    """Thread-safe JSON persistence for cached sticker analysis and upload history."""

    def __init__(self, state_file: Path) -> None:
        self._path = state_file
        self._lock = threading.RLock()
        self._data: dict[str, Any] | None = None

    def _load(self) -> dict[str, Any]:
        if self._data is not None:
            return self._data
        if not self._path.is_file():
            self._data = {"stickers": {}, "phone_meta": {}, "history": []}
            return self._data
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            self._data = {"stickers": {}, "phone_meta": {}, "history": []}
            return self._data
        stickers = raw.get("stickers")
        phone_meta = raw.get("phone_meta")
        if not isinstance(phone_meta, dict):
            phone_meta = {}
            legacy_sources = raw.get("sources")
            if isinstance(legacy_sources, dict):
                for name, tag in legacy_sources.items():
                    mapped = "pack" if tag == "pack" else "chat"
                    phone_meta[name] = {"source": mapped, "phone_mtime": 0}
        history = raw.get("history")
        self._data = {
            "stickers": stickers if isinstance(stickers, dict) else {},
            "phone_meta": phone_meta,
            "history": history if isinstance(history, list) else [],
        }
        return self._data

    def _save(self) -> None:
        if self._data is None:
            return
        self._path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(self._data, separators=(",", ":"), ensure_ascii=False)
        fd, tmp_name = tempfile.mkstemp(dir=self._path.parent, prefix=".state-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
            os.replace(tmp_name, self._path)
        except OSError:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
            raise

    def get_sticker_cache(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            return dict(self._load()["stickers"])

    def update_sticker_cache(
        self, entries: dict[str, dict[str, Any]], *, replace: bool = False
    ) -> None:
        with self._lock:
            data = self._load()
            if replace:
                data["stickers"] = dict(entries)
            else:
                data["stickers"].update(entries)
            self._save()

    def set_sticker_entry(
        self,
        filename: str,
        entry: dict[str, Any],
        *,
        persist: bool = True,
    ) -> None:
        with self._lock:
            data = self._load()
            data["stickers"][filename] = entry
            if persist:
                self._save()

    def flush(self) -> None:
        with self._lock:
            if self._data is not None:
                self._save()

    def clear_sticker_data(self) -> None:
        """Clear cached sticker analysis and phone metadata while preserving upload history."""
        with self._lock:
            data = self._load()
            data["stickers"] = {}
            data["phone_meta"] = {}
            self._save()

    def get_phone_meta(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            return {k: dict(v) for k, v in self._load()["phone_meta"].items()}

    def merge_phone_meta(self, updates: dict[str, dict[str, Any]]) -> None:
        """Record per-file phone source ('favorite'|'chat'|'pack'), favorite flag, and mtime."""
        priority = {"favorite": 3, "chat": 2, "pack": 1}
        with self._lock:
            data = self._load()
            current: dict[str, dict[str, Any]] = data["phone_meta"]
            changed = False
            for name, meta in updates.items():
                new_src = str(meta.get("source") or "chat")
                new_mtime = int(meta.get("phone_mtime") or 0)
                new_fav = bool(meta.get("favorite", False)) or new_src == "favorite"
                prev = current.get(name)
                if prev is None:
                    current[name] = {
                        "source": new_src,
                        "phone_mtime": new_mtime,
                        "favorite": new_fav,
                    }
                    changed = True
                    continue
                prev_src = str(prev.get("source") or "chat")
                prev_mtime = int(prev.get("phone_mtime") or 0)
                prev_fav = bool(prev.get("favorite", False)) or prev_src == "favorite"
                chosen_src = (
                    new_src if priority.get(new_src, 0) >= priority.get(prev_src, 0) else prev_src
                )
                chosen_mtime = max(prev_mtime, new_mtime)
                chosen_fav = prev_fav or new_fav
                if chosen_src != prev_src or chosen_mtime != prev_mtime or chosen_fav != prev_fav:
                    current[name] = {
                        "source": chosen_src,
                        "phone_mtime": chosen_mtime,
                        "favorite": chosen_fav,
                    }
                    changed = True
            if changed:
                self._save()

    def list_history(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._load()["history"])

    def get_uploaded_filenames(self) -> set[str]:
        with self._lock:
            uploaded: set[str] = set()
            for item in self._load()["history"]:
                names = item.get("filenames")
                if isinstance(names, list):
                    uploaded.update(str(n) for n in names)
            return uploaded

    def add_history_entry(self, entry: dict[str, Any]) -> None:
        with self._lock:
            data = self._load()
            data["history"].insert(0, entry)
            self._save()

    def get_history_entry(self, pack_id: str) -> dict[str, Any] | None:
        with self._lock:
            for item in self._load()["history"]:
                if item.get("pack_id") == pack_id:
                    return dict(item)
            return None

    def delete_history_entry(self, pack_id: str) -> bool:
        with self._lock:
            data = self._load()
            before = len(data["history"])
            data["history"] = [item for item in data["history"] if item.get("pack_id") != pack_id]
            changed = len(data["history"]) != before
            if changed:
                self._save()
            return changed
