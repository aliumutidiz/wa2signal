from __future__ import annotations

import asyncio
import json
import os
import threading
import time
import uuid
from collections.abc import AsyncIterator, Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from fastapi import Body, FastAPI, HTTPException, Query, Response
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from PIL import UnidentifiedImageError
from pydantic import BaseModel, Field

from .adb import (
    DEFAULT_RECENT_DAYS,
    AdbError,
    get_adb_status,
    open_uri_on_device,
    pull_stickers,
    require_connected_serial,
)
from .analyzer import scan_workspace, sticker_sort_key
from .config import Settings, check_dependencies, find_binary
from .optimizer import generate_thumbnail, optimize_sticker
from .signal_bridge import (
    LinkSessionManager,
    SignalError,
    list_accounts,
    split_into_packs,
    upload_sticker_pack,
)
from .state import StateStore

STATIC_DIR = Path(__file__).parent / "static"


class PullRequest(BaseModel):
    scope: Literal["favorites", "recent", "chat", "packs", "all"] = "favorites"
    recent_days: int = Field(default=DEFAULT_RECENT_DAYS, ge=1, le=3650)


class OptimizeBatchRequest(BaseModel):
    source: str = "all"
    kind: str = "all"
    pack: str = ""
    q: str = ""


class UploadRequest(BaseModel):
    filenames: list[str] = Field(min_length=1)
    title: str = Field(min_length=1, max_length=128)
    author: str = Field(min_length=1, max_length=128)
    default_emoji: str = Field(default="🙂", min_length=1, max_length=16)
    emoji_overrides: dict[str, str] = Field(default_factory=dict)
    use_exif_emoji: bool = True
    account: str | None = None
    open_on_phone: bool = True


class ByNamesRequest(BaseModel):
    filenames: list[str] = Field(default_factory=list)
    kind: str = "all"
    source: str = "all"
    pack: str = ""
    sort: str = "recent"
    q: str = ""
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=60, ge=1, le=500)


@dataclass
class JobState:
    job_id: str
    kind: str
    status: str = "running"
    total: int = 0
    completed: int = 0
    events: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    result: dict[str, Any] | None = None
    error: str | None = None
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _waiters: list[tuple[asyncio.AbstractEventLoop, asyncio.Event]] = field(
        default_factory=list, repr=False
    )

    def emit(self, event: str, data: dict[str, Any]) -> None:
        with self._lock:
            self.events.append((event, data))
            waiters = list(self._waiters)
        for loop, waiter in waiters:
            if not loop.is_closed():
                loop.call_soon_threadsafe(waiter.set)

    def finish(self, result: dict[str, Any]) -> None:
        with self._lock:
            self.status = "done"
            self.result = result
        self.emit("done", result)

    def fail(self, message: str) -> None:
        with self._lock:
            self.status = "error"
            self.error = message
        self.emit("error", {"message": message})

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "job_id": self.job_id,
                "kind": self.kind,
                "status": self.status,
                "total": self.total,
                "completed": self.completed,
                "result": self.result,
                "error": self.error,
                "events": [{"event": ev, "data": payload} for ev, payload in self.events],
            }

    async def stream(self) -> AsyncIterator[str]:
        loop = asyncio.get_running_loop()
        waiter = asyncio.Event()
        with self._lock:
            self._waiters.append((loop, waiter))

        cursor = 0
        try:
            while True:
                with self._lock:
                    batch = self.events[cursor:]
                    cursor = len(self.events)
                    done = self.status != "running"
                    waiter.clear()

                for event_name, payload in batch:
                    encoded = json.dumps(payload, ensure_ascii=False)
                    yield f"event: {event_name}\ndata: {encoded}\n\n"

                if done:
                    break

                try:
                    await asyncio.wait_for(waiter.wait(), timeout=15.0)
                except TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            with self._lock:
                self._waiters = [(lp, ev) for lp, ev in self._waiters if ev is not waiter]


class JobManager:
    def __init__(self, max_jobs: int = 32) -> None:
        self._max_jobs = max_jobs
        self._lock = threading.Lock()
        self._jobs: dict[str, JobState] = {}

    def start(self, kind: str, target: Callable[[JobState], None], *, total: int = 0) -> JobState:
        job_id = uuid.uuid4().hex[:12]
        job = JobState(job_id=job_id, kind=kind, total=total)
        with self._lock:
            self._jobs[job_id] = job
            while len(self._jobs) > self._max_jobs:
                oldest = next(iter(self._jobs))
                if oldest == job_id:
                    break
                del self._jobs[oldest]

        def _runner() -> None:
            try:
                target(job)
            except Exception as exc:
                job.emit("log", {"level": "error", "message": str(exc)})
                job.fail(str(exc))

        threading.Thread(target=_runner, name=f"job-{kind}-{job_id}", daemon=True).start()
        return job

    def get(self, job_id: str) -> JobState | None:
        with self._lock:
            return self._jobs.get(job_id)


def _summarize_counts(records: list[dict[str, Any]]) -> dict[str, int]:
    counts = {
        "total": len(records),
        "ready": 0,
        "fixable": 0,
        "unrecoverable": 0,
        "static": 0,
        "animated": 0,
        "favorites": 0,
        "chat": 0,
        "created": 0,
        "pack": 0,
    }
    for rec in records:
        status = rec["status"]
        if status in counts:
            counts[status] += 1
        if rec["is_animated"]:
            counts["animated"] += 1
        else:
            counts["static"] += 1
        if rec.get("source") == "pack":
            counts["pack"] += 1
        else:
            counts["chat"] += 1
        if rec.get("is_created"):
            counts["created"] += 1
        if rec.get("is_favorite") or rec.get("is_created"):
            counts["favorites"] += 1
    return counts


def _pack_label(record: dict[str, Any]) -> str:
    return (record.get("pack_name") or record.get("pack_publisher") or "").strip()


def _summarize_packs(records: list[dict[str, Any]], *, limit: int = 80) -> list[dict[str, Any]]:
    counts: dict[str, int] = {}
    for rec in records:
        label = _pack_label(rec)
        if not label:
            continue
        counts[label] = counts.get(label, 0) + 1
    ordered = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0].casefold()))
    return [{"name": name, "count": count} for name, count in ordered[:limit]]


class WorkspaceIndex:
    """Thread-safe, single-flight in-memory index over analyzed stickers."""

    def __init__(self, settings: Settings, store: StateStore) -> None:
        self._settings = settings
        self._store = store
        self._lock = threading.RLock()
        self._scan_lock = threading.Lock()
        self._loaded = False
        self._scanning = False
        self._records: list[dict[str, Any]] = []
        self._by_name: dict[str, dict[str, Any]] = {}
        self._counts: dict[str, int] = _summarize_counts([])

    def _set_records(self, records: list[dict[str, Any]]) -> None:
        self._records = records
        self._by_name = {r["filename"]: r for r in records}
        self._counts = _summarize_counts(records)
        self._loaded = True

    def hydrate_from_cache(self) -> None:
        """Load already-cached records from state.json immediately so startup is instant."""
        cached = self._store.get_sticker_cache()
        if not cached:
            return
        records = [
            entry["record"]
            for entry in cached.values()
            if isinstance(entry, dict) and isinstance(entry.get("record"), dict)
        ]
        records.sort(key=lambda r: sticker_sort_key(r, "recent"))
        with self._lock:
            if not self._loaded:
                self._records = records
                self._by_name = {r["filename"]: r for r in records}
                self._counts = _summarize_counts(records)

    def start_background_refresh(self, *, force: bool = False) -> bool:
        with self._lock:
            if self._scanning:
                return False
            self._scanning = True

        def _worker() -> None:
            try:
                self.refresh(force=force)
            finally:
                with self._lock:
                    self._scanning = False

        threading.Thread(target=_worker, name="workspace-index", daemon=True).start()
        return True

    def is_scanning(self) -> bool:
        with self._lock:
            return self._scanning

    def ensure_loaded(self) -> None:
        with self._lock:
            if self._loaded:
                return
        with self._scan_lock:
            with self._lock:
                if self._loaded:
                    return
                self._scanning = True
            try:
                records = scan_workspace(self._settings, self._store, force=False)
                with self._lock:
                    self._set_records(records)
            finally:
                with self._lock:
                    self._scanning = False

    def refresh(self, *, force: bool = False) -> list[dict[str, Any]]:
        with self._scan_lock:
            with self._lock:
                self._scanning = True
            try:
                records = scan_workspace(self._settings, self._store, force=force)
                with self._lock:
                    self._set_records(records)
                    return list(self._records)
            finally:
                with self._lock:
                    self._scanning = False

    def update_record(self, record: dict[str, Any]) -> dict[str, int]:
        self.ensure_loaded()
        with self._lock:
            name = record["filename"]
            if name in self._by_name:
                self._by_name[name] = record
                self._records = [record if r["filename"] == name else r for r in self._records]
            else:
                self._by_name[name] = record
                self._records.append(record)
                self._records.sort(key=lambda r: sticker_sort_key(r, "recent"))
            self._counts = _summarize_counts(self._records)
            return dict(self._counts)

    def records(self) -> list[dict[str, Any]]:
        self.ensure_loaded()
        with self._lock:
            return list(self._records)

    def by_name(self) -> dict[str, dict[str, Any]]:
        self.ensure_loaded()
        with self._lock:
            return dict(self._by_name)

    def counts(self, *, blocking: bool = True) -> dict[str, int]:
        if blocking:
            self.ensure_loaded()
        with self._lock:
            return dict(self._counts)


def _filter_records(
    records: list[dict[str, Any]],
    *,
    status: str = "all",
    kind: str = "all",
    source: str = "all",
    pack: str = "",
    sort: str = "recent",
    q: str = "",
    uploaded_names: set[str] | None = None,
    hide_uploaded: bool = False,
) -> list[dict[str, Any]]:
    filtered = records
    if status != "all":
        filtered = [r for r in filtered if r["status"] == status]
    if kind == "static":
        filtered = [r for r in filtered if not r["is_animated"]]
    elif kind == "animated":
        filtered = [r for r in filtered if r["is_animated"]]
    if source == "favorites":
        filtered = [r for r in filtered if r.get("is_favorite") or r.get("is_created")]
    elif source == "favorite_only":
        filtered = [r for r in filtered if r.get("is_favorite")]
    elif source == "chat":
        filtered = [r for r in filtered if r.get("source") != "pack"]
    elif source == "pack":
        filtered = [r for r in filtered if r.get("source") == "pack"]
    elif source == "created":
        filtered = [r for r in filtered if r.get("is_created")]
    if hide_uploaded and uploaded_names:
        filtered = [r for r in filtered if r["filename"] not in uploaded_names]
    if pack:
        filtered = [r for r in filtered if _pack_label(r) == pack]
    needle = q.strip().lower()
    if needle:
        filtered = [
            r
            for r in filtered
            if needle in r["filename"].lower()
            or needle in r.get("pack_name", "").lower()
            or needle in r.get("pack_publisher", "").lower()
        ]
    if sort != "recent":
        filtered = sorted(filtered, key=lambda r: sticker_sort_key(r, sort))
    return filtered


def _validate_filename(filename: str) -> str:
    if not filename or Path(filename).name != filename or "/" in filename or "\\" in filename:
        raise HTTPException(status_code=400, detail="Invalid sticker filename")
    return filename


def create_app(settings: Settings | None = None) -> FastAPI:
    cfg = settings or Settings.from_env()
    store = StateStore(cfg.state_file)
    index = WorkspaceIndex(cfg, store)
    jobs = JobManager()
    link_manager = LinkSessionManager()

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        if cfg.raw_dir.is_dir():
            index.hydrate_from_cache()
            index.start_background_refresh(force=False)
        yield
        link_manager.cancel()

    app = FastAPI(title="wa2signal", version="0.1.0", lifespan=lifespan)
    app.state.settings = cfg
    app.state.store = store
    app.state.index = index
    app.state.jobs = jobs
    app.state.link_manager = link_manager

    if STATIC_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    @app.get("/", include_in_schema=False)
    def root() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon() -> Response:
        return Response(status_code=204)

    @app.get("/api/status")
    async def get_status() -> dict[str, Any]:
        deps = await asyncio.to_thread(check_dependencies, cfg)
        adb_bin = deps["adb"]["path"]
        signal_bin = deps["signal-cli"]["path"]

        adb_status, accounts = await asyncio.gather(
            asyncio.to_thread(get_adb_status, adb_bin),
            asyncio.to_thread(list_accounts, signal_bin, config_dir=cfg.signal_config_dir),
        )
        if not index.is_scanning() and cfg.raw_dir.is_dir():
            await asyncio.to_thread(index.ensure_loaded)

        return {
            "dependencies": deps,
            "adb": adb_status,
            "signal": {
                "available": signal_bin is not None,
                "accounts": accounts,
                "linked": len(accounts) > 0,
                "link_session": link_manager.status(),
            },
            "counts": index.counts(blocking=False),
            "indexing": index.is_scanning(),
            "workspace": str(cfg.workspace_dir),
        }

    @app.get("/api/packs")
    async def list_packs(source: str = Query(default="all")) -> dict[str, Any]:
        records = await asyncio.to_thread(index.records)
        scoped = _filter_records(records, source=source)
        return {"items": _summarize_packs(scoped)}

    @app.get("/api/stickers")
    async def list_stickers(
        status: str = Query(default="all"),
        kind: str = Query(default="all"),
        source: str = Query(default="all"),
        pack: str = Query(default=""),
        sort: str = Query(default="recent"),
        q: str = Query(default=""),
        hide_uploaded: bool = Query(default=False),
        offset: int = Query(default=0, ge=0),
        limit: int = Query(default=60, ge=1, le=500),
    ) -> dict[str, Any]:
        records = await asyncio.to_thread(index.records)
        uploaded_names = store.get_uploaded_filenames()
        counts = index.counts()
        counts["uploaded"] = len(uploaded_names)
        filtered = _filter_records(
            records,
            status=status,
            kind=kind,
            source=source,
            pack=pack,
            sort=sort,
            q=q,
            uploaded_names=uploaded_names,
            hide_uploaded=hide_uploaded,
        )
        page = [
            {**r, "uploaded": r["filename"] in uploaded_names}
            for r in filtered[offset : offset + limit]
        ]
        return {
            "items": page,
            "total_filtered": len(filtered),
            "counts": counts,
            "offset": offset,
            "limit": limit,
        }

    @app.get("/api/stickers/filenames")
    async def list_sticker_filenames(
        status: str = Query(default="all"),
        kind: str = Query(default="all"),
        source: str = Query(default="all"),
        pack: str = Query(default=""),
        sort: str = Query(default="recent"),
        q: str = Query(default=""),
        hide_uploaded: bool = Query(default=False),
    ) -> dict[str, Any]:
        records = await asyncio.to_thread(index.records)
        uploaded_names = store.get_uploaded_filenames()
        filtered = _filter_records(
            records,
            status=status,
            kind=kind,
            source=source,
            pack=pack,
            sort=sort,
            q=q,
            uploaded_names=uploaded_names,
            hide_uploaded=hide_uploaded,
        )
        return {"filenames": [r["filename"] for r in filtered], "total": len(filtered)}

    @app.post("/api/stickers/by-names")
    async def list_stickers_by_names(payload: ByNamesRequest) -> dict[str, Any]:
        by_name = await asyncio.to_thread(index.by_name)
        uploaded_names = store.get_uploaded_filenames()
        matched = [by_name[name] for name in payload.filenames if name in by_name]
        filtered = _filter_records(
            matched,
            status="all",
            kind=payload.kind,
            source=payload.source,
            pack=payload.pack,
            sort=payload.sort,
            q=payload.q,
        )
        page = [
            {**r, "uploaded": r["filename"] in uploaded_names}
            for r in filtered[payload.offset : payload.offset + payload.limit]
        ]
        counts = index.counts()
        counts["uploaded"] = len(uploaded_names)
        return {
            "items": page,
            "total_filtered": len(filtered),
            "counts": counts,
            "offset": payload.offset,
            "limit": payload.limit,
        }

    @app.post("/api/stickers/rescan")
    async def rescan_stickers() -> dict[str, Any]:
        await asyncio.to_thread(index.refresh, force=True)
        return {"counts": index.counts()}

    @app.post("/api/workspace/clear")
    async def clear_workspace() -> dict[str, Any]:
        def _clear() -> int:
            removed = 0
            for directory in (cfg.raw_dir, cfg.optimized_dir, cfg.thumbs_dir):
                if not directory.is_dir():
                    continue
                for entry in directory.iterdir():
                    if entry.is_file():
                        entry.unlink(missing_ok=True)
                        removed += 1
            store.clear_sticker_data()
            index.refresh(force=True)
            return removed

        removed_count = await asyncio.to_thread(_clear)
        return {"cleared_files": removed_count, "counts": index.counts(blocking=False)}

    @app.get("/api/stickers/{filename}/image")
    def get_sticker_image(
        filename: str,
        source: str = Query(default="effective"),
        v: str | None = Query(default=None),
    ) -> FileResponse:
        safe_name = _validate_filename(filename)
        opt_path = cfg.optimized_dir / safe_name
        raw_path = cfg.raw_dir / safe_name

        use_opt = source != "raw" and opt_path.is_file()
        target = opt_path if use_opt else raw_path

        if not target.is_file():
            raise HTTPException(status_code=404, detail="Sticker file not found")

        headers = (
            {"Cache-Control": "public, max-age=31536000, immutable"}
            if v
            else {"Cache-Control": "no-cache"}
        )
        return FileResponse(target, media_type="image/webp", headers=headers)

    @app.get("/api/stickers/{filename}/thumb")
    async def get_sticker_thumb(
        filename: str,
        v: str | None = Query(default=None),
    ) -> FileResponse:
        safe_name = _validate_filename(filename)
        opt_path = cfg.optimized_dir / safe_name
        raw_path = cfg.raw_dir / safe_name
        src = opt_path if opt_path.is_file() else raw_path
        if not src.is_file():
            raise HTTPException(status_code=404, detail="Sticker file not found")

        thumb_path = cfg.thumbs_dir / safe_name
        try:
            target = await asyncio.to_thread(generate_thumbnail, src, thumb_path)
        except (UnidentifiedImageError, OSError, SyntaxError, ValueError, EOFError):
            target = src

        headers = (
            {"Cache-Control": "public, max-age=31536000, immutable"}
            if v
            else {"Cache-Control": "no-cache"}
        )
        return FileResponse(target, media_type="image/webp", headers=headers)

    @app.post("/api/adb/pull")
    async def start_adb_pull(payload: PullRequest | None = Body(default=None)) -> dict[str, Any]:
        scope = payload.scope if payload is not None else "favorites"
        recent_days = payload.recent_days if payload is not None else DEFAULT_RECENT_DAYS
        adb_bin = find_binary("adb", cfg.adb_path)
        try:
            serial = await asyncio.to_thread(require_connected_serial, adb_bin)
        except AdbError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        assert adb_bin is not None

        def _run_pull(job: JobState) -> None:
            cfg.ensure_workspace()
            job.emit(
                "log",
                {
                    "level": "info",
                    "message": f"Scanning WhatsApp stickers on {serial} (scope: {scope})...",
                },
            )
            last_emit = 0.0

            def _on_status(msg: str) -> None:
                job.emit("log", {"level": "info", "message": msg})
                job.emit("progress", {"completed": 0, "total": 0, "label": msg})

            def _on_progress(current: int, total: int, filename: str, outcome: str) -> None:
                nonlocal last_emit
                job.total = total
                job.completed = current
                now = time.monotonic()
                if outcome == "failed":
                    job.emit("log", {"level": "error", "message": f"Pull failed: {filename}"})
                if current == total or (now - last_emit) >= 0.15:
                    last_emit = now
                    job.emit(
                        "progress",
                        {
                            "completed": current,
                            "total": total,
                            "filename": filename,
                            "outcome": outcome,
                        },
                    )

            summary = pull_stickers(
                adb_bin,
                cfg.raw_dir,
                serial=serial,
                scope=scope,
                recent_days=recent_days,
                on_progress=_on_progress,
                on_status=_on_status,
            )
            phone_meta = summary.pop("phone_meta", {})
            if phone_meta:
                store.merge_phone_meta(phone_meta)
            job.emit(
                "log",
                {
                    "level": "info",
                    "message": (
                        f"Pull complete ({scope}): {summary['pulled']} new, "
                        f"{summary['skipped']} existing, {summary['failed']} failed. "
                        "Indexing workspace..."
                    ),
                },
            )
            index.refresh(force=False)
            summary["counts"] = index.counts()
            job.finish(summary)

        job = jobs.start("adb_pull", _run_pull)
        return {"job_id": job.job_id, "scope": scope}

    @app.post("/api/stickers/{filename}/optimize")
    async def optimize_single(filename: str) -> dict[str, Any]:
        safe_name = _validate_filename(filename)
        try:
            record = await asyncio.to_thread(optimize_sticker, safe_name, cfg, store)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        counts = index.update_record(record)
        return {"sticker": record, "counts": counts}

    @app.post("/api/optimize/all")
    async def start_optimize_all(
        payload: OptimizeBatchRequest | None = Body(default=None),
    ) -> dict[str, Any]:
        records = await asyncio.to_thread(index.records)
        if payload is not None:
            scoped = _filter_records(
                records,
                status="fixable",
                kind=payload.kind,
                source=payload.source,
                pack=payload.pack,
                q=payload.q,
            )
        else:
            scoped = [r for r in records if r["status"] == "fixable"]
        targets = [r["filename"] for r in scoped]

        def _run_batch(job: JobState) -> None:
            total = len(targets)
            job.total = total
            if total == 0:
                job.emit("log", {"level": "info", "message": "No fixable stickers to optimize."})
                job.finish({"total": 0, "optimized": 0, "failed": 0, "counts": index.counts()})
                return

            workers = max(1, min(os.cpu_count() or 4, 6, total))
            job.emit(
                "log",
                {
                    "level": "info",
                    "message": f"Optimizing {total} fixable sticker(s) using {workers} workers...",
                },
            )
            succeeded = 0
            failed = 0
            completed = 0

            # libwebp inside Pillow releases the GIL, so threaded encoding scales across cores.
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = {
                    pool.submit(optimize_sticker, name, cfg, store, persist=False): name
                    for name in targets
                }
                for fut in as_completed(futures):
                    name = futures[fut]
                    updated = fut.result()
                    counts = index.update_record(updated)
                    completed += 1
                    job.completed = completed
                    if updated["status"] == "ready":
                        succeeded += 1
                        kb = updated["size_bytes"] / 1024
                        job.emit(
                            "log",
                            {
                                "level": "info",
                                "message": f"[{completed}/{total}] {name} -> {kb:.0f} KB",
                            },
                        )
                    else:
                        failed += 1
                        reason = updated["reason"]
                        job.emit(
                            "log",
                            {
                                "level": "error",
                                "message": (
                                    f"[{completed}/{total}] {name} unrecoverable ({reason})"
                                ),
                            },
                        )
                    if completed % 10 == 0 or completed == total:
                        store.flush()
                    job.emit("sticker_updated", {"sticker": updated, "counts": counts})
                    job.emit("progress", {"completed": completed, "total": total, "filename": name})

            store.flush()
            job.finish(
                {
                    "total": total,
                    "optimized": succeeded,
                    "failed": failed,
                    "counts": index.counts(),
                }
            )

        job = jobs.start("optimize_all", _run_batch, total=len(targets))
        return {"job_id": job.job_id, "total": len(targets)}

    @app.get("/api/signal/link/status")
    async def get_signal_link_status() -> dict[str, Any]:
        session = link_manager.status()
        accounts: list[str] = []
        if session["state"] == "linked":
            signal_bin = find_binary("signal-cli", cfg.signal_cli_path)
            accounts = await asyncio.to_thread(
                list_accounts, signal_bin, config_dir=cfg.signal_config_dir
            )
        return {"link_session": session, "accounts": accounts, "linked": len(accounts) > 0}

    @app.post("/api/signal/link/start")
    async def start_signal_link() -> dict[str, Any]:
        signal_bin = find_binary("signal-cli", cfg.signal_cli_path)
        if not signal_bin:
            raise HTTPException(
                status_code=400, detail="signal-cli is not installed or not in PATH"
            )
        try:
            session = await asyncio.to_thread(
                link_manager.start,
                signal_bin,
                config_dir=cfg.signal_config_dir,
            )
        except SignalError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return session

    @app.post("/api/signal/link/open-phone")
    async def open_signal_link_on_phone() -> dict[str, Any]:
        session = link_manager.status()
        uri = session.get("uri")
        if not uri:
            raise HTTPException(
                status_code=400, detail="No active Signal link URI; start linking first"
            )
        adb_bin = find_binary("adb", cfg.adb_path)
        if not adb_bin:
            raise HTTPException(status_code=400, detail="adb is not installed or not in PATH")
        try:
            output = await asyncio.to_thread(open_uri_on_device, adb_bin, uri)
        except AdbError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"ok": True, "output": output}

    @app.post("/api/signal/link/cancel")
    def cancel_signal_link() -> dict[str, Any]:
        return link_manager.cancel()

    @app.post("/api/signal/upload")
    async def start_signal_upload(payload: UploadRequest) -> dict[str, Any]:
        signal_bin = find_binary("signal-cli", cfg.signal_cli_path)
        if not signal_bin:
            raise HTTPException(
                status_code=400, detail="signal-cli is not installed or not in PATH"
            )

        accounts = await asyncio.to_thread(
            list_accounts, signal_bin, config_dir=cfg.signal_config_dir
        )
        account = payload.account or (accounts[0] if accounts else None)
        if not account:
            raise HTTPException(
                status_code=400, detail="No linked Signal account found; link a device first"
            )

        by_name = await asyncio.to_thread(index.by_name)

        deduped: list[str] = []
        seen: set[str] = set()
        for name in payload.filenames:
            safe = _validate_filename(name)
            if safe in seen:
                continue
            seen.add(safe)
            deduped.append(safe)

        missing = [name for name in deduped if name not in by_name]
        if missing:
            raise HTTPException(
                status_code=404, detail=f"Sticker(s) not found: {', '.join(missing[:5])}"
            )

        not_ready = [name for name in deduped if by_name[name]["status"] != "ready"]
        if not_ready:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"{len(not_ready)} selected sticker(s) are not ready; "
                    "optimize or deselect them first"
                ),
            )

        packs = split_into_packs(deduped, payload.title.strip())
        adb_bin = find_binary("adb", cfg.adb_path)

        def _run_upload(job: JobState) -> None:
            uploaded: list[dict[str, Any]] = []
            total = len(packs)
            job.total = total
            job.emit(
                "log",
                {
                    "level": "info",
                    "message": (
                        f"Uploading {len(deduped)} sticker(s) in {total} pack(s) via {account}..."
                    ),
                },
            )

            for idx, (pack_title, pack_files) in enumerate(packs, start=1):
                sticker_inputs: list[tuple[Path, str]] = []
                for name in pack_files:
                    opt_path = cfg.optimized_dir / name
                    src_path = opt_path if opt_path.is_file() else (cfg.raw_dir / name)
                    exif_emoji = by_name[name].get("emoji", "") if payload.use_exif_emoji else ""
                    emoji = (
                        payload.emoji_overrides.get(name) or exif_emoji or payload.default_emoji
                    ).strip() or "🙂"
                    sticker_inputs.append((src_path, emoji))

                job.emit(
                    "log",
                    {
                        "level": "info",
                        "message": (
                            f"[{idx}/{total}] Uploading '{pack_title}' "
                            f"({len(pack_files)} stickers)..."
                        ),
                    },
                )
                entry = upload_sticker_pack(
                    signal_bin,
                    account,
                    pack_title,
                    payload.author.strip(),
                    sticker_inputs,
                    config_dir=cfg.signal_config_dir,
                )
                entry["filenames"] = list(pack_files)
                store.add_history_entry(entry)
                uploaded.append(entry)
                job.completed = idx
                job.emit("pack_uploaded", entry)
                job.emit("progress", {"completed": idx, "total": total, "title": pack_title})
                job.emit(
                    "log", {"level": "info", "message": f"Uploaded '{pack_title}': {entry['url']}"}
                )

                if payload.open_on_phone and adb_bin:
                    try:
                        open_uri_on_device(adb_bin, entry["sgnl_uri"])
                        job.emit(
                            "log",
                            {
                                "level": "info",
                                "message": f"Opened install prompt on phone for '{pack_title}'",
                            },
                        )
                    except AdbError as exc:
                        job.emit(
                            "log",
                            {
                                "level": "warn",
                                "message": f"Uploaded, but could not open on phone: {exc}",
                            },
                        )

            job.finish({"packs": uploaded, "total_packs": total, "total_stickers": len(deduped)})

        job = jobs.start("signal_upload", _run_upload, total=len(packs))
        return {"job_id": job.job_id, "pack_count": len(packs)}

    @app.get("/api/jobs/{job_id}")
    def get_job(job_id: str) -> dict[str, Any]:
        job = jobs.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Job not found")
        return job.snapshot()

    @app.get("/api/jobs/{job_id}/events")
    async def stream_job_events(job_id: str) -> StreamingResponse:
        job = jobs.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Job not found")
        return StreamingResponse(
            job.stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    @app.get("/api/history")
    def get_history() -> dict[str, Any]:
        return {"items": store.list_history()}

    @app.post("/api/history/{pack_id}/open-phone")
    async def open_history_pack_on_phone(pack_id: str) -> dict[str, Any]:
        entry = store.get_history_entry(pack_id)
        if not entry:
            raise HTTPException(status_code=404, detail="Pack not found in history")
        adb_bin = find_binary("adb", cfg.adb_path)
        if not adb_bin:
            raise HTTPException(status_code=400, detail="adb is not installed or not in PATH")
        try:
            output = await asyncio.to_thread(open_uri_on_device, adb_bin, entry["sgnl_uri"])
        except AdbError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"ok": True, "output": output}

    @app.delete("/api/history/{pack_id}")
    def delete_history_pack(pack_id: str) -> dict[str, Any]:
        deleted = store.delete_history_entry(pack_id)
        if not deleted:
            raise HTTPException(status_code=404, detail="Pack not found in history")
        return {"deleted": True}

    return app
