"""Bounded ring buffer storage and Connect-Only collector for background sampling."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

from .config import RuntimeConfig
from .errors import RuntimeFailure, UsageError, ValidationError
from . import host_client as hc
from .shm_bundle import ShmRingReader, encode_png_bytes, normalize_shm_name

DEFAULT_MAX_ITEMS = 200
DEFAULT_MAX_BYTES = 256 * 1024 * 1024
IMAGE_EXTENSIONS = frozenset({".bmp", ".jpg", ".jpeg", ".png", ".tif", ".tiff"})
VALID_STATUSES = frozenset({"ok", "ng", "unknown"})
VALID_SYNC_STATUSES = frozenset({"exact", "capture_window_stable", "unverified", "unknown"})
DEFAULT_NG_VALUES = frozenset({"false", "0", "ng", "fail", "failed", "error", "不合格", "异常"})
DEFAULT_OK_VALUES = frozenset({"true", "1", "ok", "pass", "passed", "合格", "正常"})

_STORE_LOCKS_GUARD = threading.Lock()
_STORE_LOCKS: dict[Path, threading.RLock] = {}


def _lock_for(path: Path) -> threading.RLock:
    resolved = path.resolve()
    with _STORE_LOCKS_GUARD:
        lock = _STORE_LOCKS.get(resolved)
        if lock is None:
            lock = threading.RLock()
            _STORE_LOCKS[resolved] = lock
        return lock


def sanitize_project_key(name: str | None) -> str:
    """Convert a project name or XML path into a filesystem-safe directory key."""
    raw = (name or "").strip()
    if raw:
        stem = Path(raw).stem if raw.lower().endswith(".xml") else Path(raw).name if ("/" in raw or "\\" in raw) else raw
        cleaned = re.sub(r'[\\/:*?"<>|\s]+', "_", stem).strip("._")
        if cleaned:
            return cleaned
    return "default"


def compute_params_hash(payload: Any) -> str:
    """Return a deterministic short SHA-256 digest representing current parameters."""
    if not payload:
        return "unknown"
    try:
        serialized = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    except TypeError:
        serialized = repr(payload)
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()[:16]


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _atomic_write_json(path: Path, data: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    os.replace(tmp, path)


def _utc_iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat(timespec="milliseconds")


def normalize_status(raw: Any, *, ok_values: Sequence[str] | None = None, ng_values: Sequence[str] | None = None) -> str:
    """Map heterogeneous OK/NG strings or booleans into ``ok`` | ``ng`` | ``unknown``."""
    if raw is None:
        return "unknown"
    if isinstance(raw, bool):
        return "ok" if raw else "ng"
    text = str(raw).strip().casefold()
    if not text:
        return "unknown"
    ok_set = {str(x).strip().casefold() for x in ok_values} if ok_values else DEFAULT_OK_VALUES
    ng_set = {str(x).strip().casefold() for x in ng_values} if ng_values else DEFAULT_NG_VALUES
    if text in ng_set:
        return "ng"
    if text in ok_set:
        return "ok"
    return "unknown"


class RingBufferStore:
    """Thread-safe, disk-backed ring buffer with pin protection and NG-preserving eviction."""

    def __init__(
        self,
        cfg: RuntimeConfig,
        project: str,
        *,
        max_items: int | None = None,
        max_bytes: int | None = None,
    ) -> None:
        self.cfg = cfg
        self.project = (project or "default").strip() or "default"
        self.project_key = sanitize_project_key(self.project)
        self.root = (cfg.state_dir / "buffers" / self.project_key).resolve()
        self.frames_dir = (self.root / "frames").resolve()
        self.tmp_dir = (self.frames_dir / "_tmp").resolve()
        self.index_path = (self.root / "index.json").resolve()
        self._lock = _lock_for(self.index_path)
        self._default_max_items = max_items
        self._default_max_bytes = max_bytes

    @classmethod
    def buffer_exists(cls, cfg: RuntimeConfig, project: str) -> bool:
        key = sanitize_project_key(project)
        return (cfg.state_dir / "buffers" / key / "index.json").is_file()

    @classmethod
    def list_projects(cls, cfg: RuntimeConfig) -> list[dict[str, Any]]:
        base = (cfg.state_dir / "buffers").resolve()
        if not base.is_dir():
            return []
        out: list[dict[str, Any]] = []
        for entry in sorted(base.iterdir(), key=lambda p: p.name):
            idx = entry / "index.json"
            if not idx.is_file():
                continue
            store = cls(cfg, entry.name)
            out.append(store.summary())
        return out

    def _empty_index(self) -> dict[str, Any]:
        return {
            "version": 1,
            "project": self.project,
            "project_key": self.project_key,
            "max_items": self._default_max_items if self._default_max_items is not None else DEFAULT_MAX_ITEMS,
            "max_bytes": self._default_max_bytes if self._default_max_bytes is not None else DEFAULT_MAX_BYTES,
            "seq": 0,
            "seen_sources": [],
            "stats": {
                "ingested_total": 0,
                "evicted_total": 0,
                "duplicates_skipped": 0,
                "errors_total": 0,
                "last_capture_at": None,
                "last_capture_id": None,
                "last_error": None,
                "pinned_over_budget": False,
            },
            "records": [],
        }

    def _load_locked(self) -> dict[str, Any]:
        if not self.index_path.is_file():
            data = self._empty_index()
        else:
            try:
                raw = json.loads(self.index_path.read_text(encoding="utf-8"))
                data = raw if isinstance(raw, dict) else self._empty_index()
            except (OSError, ValueError):
                data = self._empty_index()
        data.setdefault("version", 1)
        data.setdefault("project", self.project)
        data.setdefault("project_key", self.project_key)
        if self._default_max_items is not None:
            data["max_items"] = int(self._default_max_items)
        elif "max_items" not in data:
            data["max_items"] = DEFAULT_MAX_ITEMS
        if self._default_max_bytes is not None:
            data["max_bytes"] = int(self._default_max_bytes)
        elif "max_bytes" not in data:
            data["max_bytes"] = DEFAULT_MAX_BYTES
        data.setdefault("seq", 0)
        if not isinstance(data.get("seen_sources"), list):
            data["seen_sources"] = []
        if not isinstance(data.get("stats"), dict):
            data["stats"] = {}
        stats = data["stats"]
        for key in ("ingested_total", "evicted_total", "duplicates_skipped", "errors_total"):
            stats.setdefault(key, 0)
        stats.setdefault("last_capture_at", None)
        stats.setdefault("last_capture_id", None)
        stats.setdefault("last_error", None)
        stats.setdefault("pinned_over_budget", False)
        if not isinstance(data.get("records"), list):
            data["records"] = []
        return data

    def _save_locked(self, data: Mapping[str, Any]) -> None:
        self.frames_dir.mkdir(parents=True, exist_ok=True)
        _atomic_write_json(self.index_path, data)

    def _delete_frame_file_safe(self, image_path: str | None) -> None:
        if not image_path:
            return
        try:
            target = Path(image_path).resolve()
        except OSError:
            return
        try:
            target.relative_to(self.frames_dir)
        except ValueError:
            return
        if target.is_file():
            try:
                target.unlink()
            except OSError:
                pass

    def _total_bytes(self, records: Sequence[Mapping[str, Any]]) -> int:
        return sum(max(0, int(r.get("image_bytes") or 0)) for r in records)

    def _enforce_limits_locked(
        self,
        data: dict[str, Any],
        *,
        max_items: int | None = None,
        max_bytes: int | None = None,
    ) -> list[str]:
        limit_items = max_items if max_items is not None else data.get("max_items")
        limit_bytes = max_bytes if max_bytes is not None else data.get("max_bytes")
        records: list[dict[str, Any]] = list(data.get("records") or [])
        evicted: list[str] = []

        def _over_budget() -> bool:
            if limit_items is not None and limit_items > 0 and len(records) > limit_items:
                return True
            if limit_bytes is not None and limit_bytes > 0 and self._total_bytes(records) > limit_bytes:
                return True
            return False

        while _over_budget():
            unpinned = [r for r in records if not r.get("pinned")]
            if not unpinned:
                break
            # Evict unpinned "ok" before "ng"/"unknown"; within each tier, evict oldest first.
            victim = min(
                unpinned,
                key=lambda r: (
                    0 if r.get("status") == "ok" else 1,
                    int(r.get("seq") or 0),
                    float(r.get("captured_at") or 0.0),
                ),
            )
            records.remove(victim)
            cid = str(victim.get("capture_id") or "")
            if cid:
                evicted.append(cid)
            self._delete_frame_file_safe(victim.get("image_path"))

        data["records"] = records
        stats = data["stats"]
        stats["evicted_total"] = int(stats.get("evicted_total") or 0) + len(evicted)
        stats["pinned_over_budget"] = _over_budget()
        return evicted

    def configure_limits(self, *, max_items: int | None = None, max_bytes: int | None = None) -> dict[str, Any]:
        """Persist updated retention limits and prune unpinned records if needed."""
        with self._lock:
            data = self._load_locked()
            if max_items is not None:
                if max_items <= 0:
                    raise UsageError("max_items 必须大于 0")
                data["max_items"] = int(max_items)
            if max_bytes is not None:
                if max_bytes <= 0:
                    raise UsageError("max_bytes 必须大于 0")
                data["max_bytes"] = int(max_bytes)
            evicted = self._enforce_limits_locked(data)
            self._save_locked(data)
            return {
                "project": data["project"],
                "max_items": data["max_items"],
                "max_bytes": data["max_bytes"],
                "evicted": evicted,
            }

    def has_seen_source(self, dedupe_key: str) -> bool:
        with self._lock:
            data = self._load_locked()
            return dedupe_key in (data.get("seen_sources") or [])

    def record_error(self, message: str) -> None:
        with self._lock:
            data = self._load_locked()
            stats = data["stats"]
            stats["errors_total"] = int(stats.get("errors_total") or 0) + 1
            stats["last_error"] = {"at": _utc_iso(time.time()), "message": message}
            self._save_locked(data)

    def mark_duplicate_skipped(self) -> None:
        with self._lock:
            data = self._load_locked()
            stats = data["stats"]
            stats["duplicates_skipped"] = int(stats.get("duplicates_skipped") or 0) + 1
            self._save_locked(data)

    def ingest(
        self,
        *,
        image_src: Path | None = None,
        image_bytes_data: bytes | None = None,
        image_ext: str = ".jpg",
        camera_id: str = "default",
        run_id: str | None = None,
        source_mode: str = "webapi_snap",
        source_path: str | None = None,
        source_sequence: int | None = None,
        inspection_id: str | None = None,
        sync_status: str = "unverified",
        params_hash: str = "unknown",
        status: str = "unknown",
        metrics: Mapping[str, Any] | None = None,
        note: str | None = None,
        pinned: bool = False,
        pinned_by: str | None = None,
        dedupe_key: str | None = None,
        captured_at: float | None = None,
        extra: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Atomically persist one sample into the bounded ring buffer."""
        norm_status = status if status in VALID_STATUSES else normalize_status(status)
        norm_sync = sync_status if sync_status in VALID_SYNC_STATUSES else "unknown"
        ts = float(captured_at if captured_at is not None else time.time())

        with self._lock:
            data = self._load_locked()
            seen = list(data.get("seen_sources") or [])
            if dedupe_key and dedupe_key in seen:
                data["stats"]["duplicates_skipped"] = int(data["stats"].get("duplicates_skipped") or 0) + 1
                self._save_locked(data)
                return {"duplicate": True, "dedupe_key": dedupe_key, "record": None, "evicted": []}

            seq = int(data.get("seq") or 0) + 1
            data["seq"] = seq
            capture_id = f"{self.project_key}-{seq:06d}-{uuid.uuid4().hex[:6]}"
            self.frames_dir.mkdir(parents=True, exist_ok=True)

            stored_path: Path | None = None
            img_size = 0
            img_sha: str | None = None
            ext = image_ext if image_ext.startswith(".") else f".{image_ext}"
            if image_src is not None:
                src = Path(image_src)
                if not src.is_file():
                    raise RuntimeFailure(f"待入库图像不存在: {src}")
                ext = src.suffix.lower() or ext
                stored_path = (self.frames_dir / f"{capture_id}{ext}").resolve()
                shutil.copy2(src, stored_path)
                img_size = stored_path.stat().st_size
                img_sha = _sha256_file(stored_path)
            elif image_bytes_data is not None:
                stored_path = (self.frames_dir / f"{capture_id}{ext}").resolve()
                stored_path.write_bytes(image_bytes_data)
                img_size = len(image_bytes_data)
                img_sha = hashlib.sha256(image_bytes_data).hexdigest()

            record: dict[str, Any] = {
                "seq": seq,
                "capture_id": capture_id,
                "project": self.project,
                "run_id": run_id,
                "camera_id": camera_id,
                "source_mode": source_mode,
                "source_path": source_path,
                "source_sequence": source_sequence,
                "inspection_id": inspection_id if inspection_id not in ("", None) else None,
                "sync_status": norm_sync,
                "captured_at": ts,
                "captured_iso": _utc_iso(ts),
                "params_hash": params_hash or "unknown",
                "status": norm_status,
                "metrics": dict(metrics or {}),
                "image_path": str(stored_path) if stored_path is not None else None,
                "image_bytes": img_size,
                "image_sha256": img_sha,
                "pinned": bool(pinned),
                "pinned_by": pinned_by if pinned else None,
                "pinned_at": _utc_iso(ts) if pinned else None,
                "note": note,
            }
            if extra:
                record["extra"] = dict(extra)

            data["records"].append(record)
            if dedupe_key:
                seen.append(dedupe_key)
                if len(seen) > 4096:
                    seen = seen[-4096:]
                data["seen_sources"] = seen

            stats = data["stats"]
            stats["ingested_total"] = int(stats.get("ingested_total") or 0) + 1
            stats["last_capture_at"] = record["captured_iso"]
            stats["last_capture_id"] = capture_id

            evicted = self._enforce_limits_locked(data)
            self._save_locked(data)
            return {
                "duplicate": False,
                "record": record,
                "evicted": evicted,
                "total_records": len(data["records"]),
                "total_bytes": self._total_bytes(data["records"]),
            }

    def list_records(
        self,
        *,
        status: str | None = None,
        camera_id: str | None = None,
        pinned: bool | None = None,
        limit: int = 50,
        newest_first: bool = True,
    ) -> dict[str, Any]:
        if status is not None and status not in VALID_STATUSES:
            raise UsageError(f"无效状态过滤: {status}（可选 ok / ng / unknown）")
        with self._lock:
            data = self._load_locked()
            records = list(data.get("records") or [])
        filtered = [
            r for r in records
            if (status is None or r.get("status") == status)
            and (camera_id is None or r.get("camera_id") == camera_id)
            and (pinned is None or bool(r.get("pinned")) is pinned)
        ]
        if newest_first:
            filtered.reverse()
        capped = filtered[: max(0, int(limit))] if limit > 0 else filtered
        return {
            "project": data["project"],
            "project_key": data["project_key"],
            "index_path": str(self.index_path),
            "max_items": data["max_items"],
            "max_bytes": data["max_bytes"],
            "total_records": len(records),
            "matched_count": len(filtered),
            "returned_count": len(capped),
            "total_bytes": self._total_bytes(records),
            "pinned_count": sum(1 for r in records if r.get("pinned")),
            "ng_count": sum(1 for r in records if r.get("status") == "ng"),
            "ok_count": sum(1 for r in records if r.get("status") == "ok"),
            "unknown_count": sum(1 for r in records if r.get("status") == "unknown"),
            "stats": dict(data.get("stats") or {}),
            "records": capped,
        }

    def summary(self) -> dict[str, Any]:
        with self._lock:
            data = self._load_locked()
            records = list(data.get("records") or [])
        return {
            "project": data["project"],
            "project_key": data["project_key"],
            "index_path": str(self.index_path),
            "max_items": data["max_items"],
            "max_bytes": data["max_bytes"],
            "total_records": len(records),
            "total_bytes": self._total_bytes(records),
            "pinned_count": sum(1 for r in records if r.get("pinned")),
            "ng_count": sum(1 for r in records if r.get("status") == "ng"),
            "ok_count": sum(1 for r in records if r.get("status") == "ok"),
            "unknown_count": sum(1 for r in records if r.get("status") == "unknown"),
            "stats": dict(data.get("stats") or {}),
        }

    def get_record(self, capture_id: str) -> dict[str, Any]:
        cid = (capture_id or "").strip()
        if not cid:
            raise UsageError("capture_id 不能为空")
        with self._lock:
            data = self._load_locked()
            for rec in data.get("records") or []:
                if rec.get("capture_id") == cid:
                    return dict(rec)
        raise ValidationError(f"缓冲区未找到记录: {cid}")

    def set_pin(
        self,
        capture_id: str,
        pinned: bool,
        *,
        pinned_by: str | None = "user",
        note: str | None = None,
    ) -> dict[str, Any]:
        cid = (capture_id or "").strip()
        if not cid:
            raise UsageError("capture_id 不能为空")
        with self._lock:
            data = self._load_locked()
            target = None
            for rec in data.get("records") or []:
                if rec.get("capture_id") == cid:
                    target = rec
                    break
            if target is None:
                raise ValidationError(f"缓冲区未找到记录: {cid}")
            target["pinned"] = bool(pinned)
            if pinned:
                target["pinned_by"] = pinned_by or "user"
                target["pinned_at"] = _utc_iso(time.time())
                if note is not None:
                    target["note"] = note
            else:
                target["pinned_by"] = None
                target["pinned_at"] = None
                if note is not None:
                    target["note"] = note
            evicted = self._enforce_limits_locked(data)
            self._save_locked(data)
            return {"record": dict(target), "evicted": evicted}

    def prune(
        self,
        *,
        max_items: int | None = None,
        max_bytes: int | None = None,
        clear_unpinned: bool = False,
        only_ok: bool = False,
    ) -> dict[str, Any]:
        """Remove unpinned records explicitly or trim to smaller limits; pinned records are never deleted."""
        with self._lock:
            data = self._load_locked()
            records: list[dict[str, Any]] = list(data.get("records") or [])
            removed: list[str] = []
            if clear_unpinned:
                kept: list[dict[str, Any]] = []
                for rec in records:
                    should_drop = (not rec.get("pinned")) and (not only_ok or rec.get("status") == "ok")
                    if should_drop:
                        cid = str(rec.get("capture_id") or "")
                        if cid:
                            removed.append(cid)
                        self._delete_frame_file_safe(rec.get("image_path"))
                    else:
                        kept.append(rec)
                data["records"] = kept
                data["stats"]["evicted_total"] = int(data["stats"].get("evicted_total") or 0) + len(removed)
            if max_items is not None:
                if max_items < 0:
                    raise UsageError("max_items 不能为负数")
                if max_items > 0:
                    data["max_items"] = int(max_items)
            if max_bytes is not None:
                if max_bytes < 0:
                    raise UsageError("max_bytes 不能为负数")
                if max_bytes > 0:
                    data["max_bytes"] = int(max_bytes)
            evicted = self._enforce_limits_locked(data, max_items=max_items, max_bytes=max_bytes)
            self._save_locked(data)
            all_removed = removed + evicted
            return {
                "project": data["project"],
                "removed_count": len(all_removed),
                "removed_ids": all_removed,
                "remaining_count": len(data["records"]),
                "remaining_bytes": self._total_bytes(data["records"]),
                "pinned_preserved": sum(1 for r in data["records"] if r.get("pinned")),
                "pinned_over_budget": bool(data["stats"].get("pinned_over_budget")),
            }


@dataclass
class CollectorConfig:
    """Configuration for a Connect-Only hybrid collector job."""

    project: str
    url: str | None = None
    snap_comp: str | None = None
    image_attr: str = "输出图像"
    attrs: list[str] = field(default_factory=list)
    wait: float = 0.0
    sync_comp: str | None = None
    status_attr: str | None = None
    ng_values: list[str] = field(default_factory=list)
    ok_values: list[str] = field(default_factory=list)
    sample_interval_s: float = 2.0
    poll_interval_s: float = 0.5
    watch_dirs: list[str] = field(default_factory=list)
    min_file_age_s: float = 0.15
    require_running: bool = True
    max_items: int | None = None
    max_bytes: int | None = None
    run_id: str | None = None
    # Multi-camera sources: [{camera_id, snap_comp, shm_name, image_attr, attrs,
    # wait, sync_comp, status_attr}]. Empty keeps the single --comp/--shm behavior.
    sources: list[dict[str, Any]] = field(default_factory=list)
    shm_names: list[str] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "CollectorConfig":
        return cls(
            project=str(data.get("project") or ""),
            url=data.get("url"),
            snap_comp=data.get("snap_comp"),
            image_attr=str(data.get("image_attr") or "输出图像"),
            attrs=list(data.get("attrs") or []),
            wait=float(data.get("wait") or 0.0),
            sync_comp=data.get("sync_comp"),
            status_attr=data.get("status_attr"),
            ng_values=list(data.get("ng_values") or []),
            ok_values=list(data.get("ok_values") or []),
            sample_interval_s=float(data.get("sample_interval_s", 2.0)),
            poll_interval_s=float(data.get("poll_interval_s", 0.5)),
            watch_dirs=list(data.get("watch_dirs") or []),
            min_file_age_s=float(data.get("min_file_age_s", 0.15)),
            require_running=bool(data.get("require_running", True)),
            max_items=data.get("max_items"),
            max_bytes=data.get("max_bytes"),
            run_id=data.get("run_id"),
            sources=[dict(s) for s in (data.get("sources") or [])],
            shm_names=list(data.get("shm_names") or []),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "project": self.project,
            "url": self.url,
            "snap_comp": self.snap_comp,
            "image_attr": self.image_attr,
            "attrs": list(self.attrs),
            "wait": self.wait,
            "sync_comp": self.sync_comp,
            "status_attr": self.status_attr,
            "ng_values": list(self.ng_values),
            "ok_values": list(self.ok_values),
            "sample_interval_s": self.sample_interval_s,
            "poll_interval_s": self.poll_interval_s,
            "watch_dirs": list(self.watch_dirs),
            "min_file_age_s": self.min_file_age_s,
            "require_running": self.require_running,
            "max_items": self.max_items,
            "max_bytes": self.max_bytes,
            "run_id": self.run_id,
            "sources": [dict(s) for s in self.sources],
            "shm_names": list(self.shm_names),
        }


def _infer_status_from_path(path: Path) -> str:
    tokens = " ".join([path.parent.name, path.stem]).casefold()
    if any(tok in tokens for tok in ("error", "fail", "_ng", "-ng", "ng_", "不良", "不合格")):
        return "ng"
    if any(tok in tokens for tok in ("_ok", "-ok", "ok_", "pass", "good", "合格")):
        return "ok"
    return "unknown"


def _extract_sequence_from_name(stem: str) -> int | None:
    match = re.search(r"(?:frame|seq|idx|id|n)?[_-]?(\d{1,9})$", stem, re.IGNORECASE)
    if match:
        try:
            return int(match.group(1))
        except ValueError:
            return None
    return None


def _read_sidecar(img_path: Path) -> dict[str, Any] | None:
    candidate = img_path.with_suffix(".json")
    if not candidate.is_file():
        return None
    try:
        raw = json.loads(candidate.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else None
    except (OSError, ValueError):
        return None


class ConnectOnlyCollector:
    """Connect-Only hybrid collector combining bypass directory watch and WebApi sampling.

    Safety invariants:
    - Never calls ``win_ui.start_host`` or ``win_ui.stop_host``.
    - Never writes project XML or online component parameters.
    - Verifies ``组件管理器.当前工程名称`` and ``组件管理器.工作状态`` before WebApi sampling.
    """

    def __init__(self, cfg: RuntimeConfig, spec: CollectorConfig) -> None:
        if not (spec.project or "").strip():
            raise UsageError("collector 需要指定 target project")
        if not spec.snap_comp and not spec.watch_dirs and not spec.sources and not spec.shm_names:
            raise UsageError("collector 至少需要配置 --shm（原子共享内存环形队列）、--watch-dir（旁路落盘目录）、--comp（抽样组件）或 sources 之一")
        for index, source in enumerate(spec.sources):
            if not isinstance(source, dict) or (
                not str(source.get("snap_comp") or "").strip()
                and not str(source.get("shm_name") or "").strip()
            ):
                raise UsageError(f"sources[{index}] 缺少 snap_comp 或 shm_name")
            if not str(source.get("camera_id") or "").strip():
                raise UsageError(f"sources[{index}] 缺少 camera_id（多源必须显式标识，不能按名字猜测）")
        camera_ids = [str(s.get("camera_id")) for s in spec.sources]
        if len(set(camera_ids)) != len(camera_ids):
            raise UsageError("sources 的 camera_id 不能重复")
        self.cfg = cfg
        self.spec = spec
        self.run_id = spec.run_id or f"run-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
        self.store = RingBufferStore(
            cfg,
            spec.project,
            max_items=spec.max_items,
            max_bytes=spec.max_bytes,
        )
        self._last_sample_mono = 0.0
        self._last_sample_by_source: dict[str, float] = {}
        self._cycle_count = 0
        self._host_skips = 0
        self._last_host_check: dict[str, Any] = {"connected": False, "reason": "not_checked"}
        self._last_cycle_at: str | None = None
        self._native_session: Any = None
        self._native_events_seen: int = 0
        self._shm_readers: dict[str, tuple[str, str | None, ShmRingReader]] = {}
        for raw_shm in spec.shm_names:
            norm = normalize_shm_name(raw_shm)
            if norm not in self._shm_readers:
                cam_id = str(raw_shm).strip()
                self._shm_readers[norm] = (cam_id, spec.status_attr, ShmRingReader(norm))
        for source in spec.sources:
            raw_shm = str(source.get("shm_name") or "").strip()
            if not raw_shm:
                continue
            norm = normalize_shm_name(raw_shm)
            cam_id = str(source.get("camera_id") or raw_shm)
            st_attr = str(source.get("status_attr") or spec.status_attr or "") or None
            if norm not in self._shm_readers:
                self._shm_readers[norm] = (cam_id, st_attr, ShmRingReader(norm))

    def _close_native_session(self) -> None:
        if self._native_session is not None:
            try:
                self._native_session.close()
            except Exception:
                pass
            self._native_session = None

    def close(self) -> None:
        self._close_native_session()
        for _norm, (_cam_id, _st_attr, reader) in self._shm_readers.items():
            try:
                reader.close()
            except Exception:
                pass
        self._shm_readers.clear()

    def _ingest_shm(self) -> list[dict[str, Any]]:
        ingested: list[dict[str, Any]] = []
        for _norm, (camera_id, status_attr, reader) in self._shm_readers.items():
            try:
                frames = reader.drain_new()
            except FileNotFoundError:
                continue
            for frame in frames:
                metrics = dict(frame.metrics or {})
                status_raw = None
                if status_attr:
                    short_key = status_attr.split(".", 1)[1] if status_attr.startswith(f"{camera_id}.") else status_attr
                    status_raw = metrics.get(short_key)
                    if status_raw is None:
                        status_raw = metrics.get(status_attr)
                else:
                    for candidate in ("是否合格", f"{camera_id}.是否合格", "检测结果综合-1.是否合格"):
                        if candidate in metrics and metrics[candidate] is not None:
                            status_raw = metrics[candidate]
                            break
                status = normalize_status(
                    status_raw,
                    ok_values=self.spec.ok_values or None,
                    ng_values=self.spec.ng_values or None,
                )
                png_bytes = encode_png_bytes(frame.width, frame.height, frame.bpp, frame.pixels)
                res = self.store.ingest(
                    image_bytes_data=png_bytes,
                    image_ext=".png",
                    camera_id=camera_id,
                    run_id=self.run_id,
                    source_mode="shm_ring",
                    source_path=frame.shm_name,
                    source_sequence=frame.inspection_id,
                    inspection_id=f"{frame.shm_name}:{frame.inspection_id}",
                    sync_status="exact",
                    params_hash="shm",
                    status=status,
                    metrics=metrics,
                    dedupe_key=f"shm:{frame.shm_name}:{frame.inspection_id}",
                    captured_at=time.time(),
                    extra={
                        "atomic": True,
                        "sync_status": "exact",
                        "seq": frame.seq,
                        "slot_index": frame.slot_index,
                        "timestamp_us": frame.timestamp_us,
                        "shm_name": frame.shm_name,
                        "image_size": [frame.width, frame.height, frame.bpp],
                    },
                )
                if not res.get("duplicate") and res.get("record"):
                    ingested.append(res["record"])
        return ingested

    def _poll_native_events(self, host_state: Mapping[str, Any]) -> list[dict[str, Any]]:
        base = str(host_state.get("base") or "")
        if not host_state.get("connected") or not base.startswith("native://"):
            return []
        try:
            from . import native_client as nc
            from .native_session import NativeSession

            if self._native_session is None:
                self._native_session = NativeSession(
                    self.cfg,
                    local=False,
                    host=nc.parse_native_host(base),
                    serve_supported=True,
                    timeout=5.0,
                )
                self._native_session.open()
            resp = self._native_session.request("events.poll", max_events=64, timeout=1.5)
            data = resp.get("data") if isinstance(resp.get("data"), dict) else resp
            events = list((data or {}).get("events") or [])
            self._native_events_seen += len(events)
            return events
        except Exception:
            self._close_native_session()
            return []

    def _check_host(self) -> dict[str, Any]:
        try:
            base = hc.discover_base(self.cfg.exe_path, url=self.spec.url, timeout=1.0)
            attrs = hc.get_attributes(base, ["组件管理器.当前工程名称", "组件管理器.工作状态"])
        except RuntimeFailure as exc:
            return {"connected": False, "reason": "host_offline", "error": str(exc)}

        actual_proj = attrs.get("组件管理器.当前工程名称")
        work_state = attrs.get("组件管理器.工作状态")
        expected_stem = sanitize_project_key(self.spec.project).casefold()
        actual_stem = sanitize_project_key(str(actual_proj or "")).casefold()
        if not actual_proj or actual_stem != expected_stem:
            return {
                "connected": False,
                "reason": "project_mismatch",
                "base": base,
                "actual_project": actual_proj,
                "expected_project": self.spec.project,
                "work_state": work_state,
            }
        if self.spec.require_running and not hc.work_state_is_running(work_state):
            return {
                "connected": False,
                "reason": "host_not_running",
                "base": base,
                "actual_project": actual_proj,
                "work_state": work_state,
            }
        return {
            "connected": True,
            "reason": "ok",
            "base": base,
            "actual_project": actual_proj,
            "work_state": work_state,
        }

    def _ingest_bypass_dirs(self, host_state: Mapping[str, Any], now: float) -> list[dict[str, Any]]:
        ingested: list[dict[str, Any]] = []
        webapi_params_hash: str | None = None

        def _lazy_webapi_params_hash() -> str:
            nonlocal webapi_params_hash
            if webapi_params_hash is not None:
                return webapi_params_hash
            webapi_params_hash = "unknown"
            if host_state.get("connected") and self.spec.attrs:
                try:
                    res = hc.get_attributes_partial(str(host_state["base"]), self.spec.attrs)
                    webapi_params_hash = compute_params_hash(res.get("values"))
                except RuntimeFailure:
                    pass
            return webapi_params_hash

        for raw_dir in self.spec.watch_dirs:
            watch_path = Path(raw_dir).resolve()
            if not watch_path.is_dir():
                continue
            candidates = sorted(
                (p for p in watch_path.iterdir() if p.is_file() and p.suffix.lower() in IMAGE_EXTENSIONS),
                key=lambda p: (p.stat().st_mtime, p.name),
            )
            for img_path in candidates:
                try:
                    stat = img_path.stat()
                except OSError:
                    continue
                if self.spec.min_file_age_s > 0 and (now - stat.st_mtime) < self.spec.min_file_age_s:
                    continue
                dedupe_key = f"bypass:{img_path.resolve()}:{stat.st_size}:{stat.st_mtime_ns}"
                if self.store.has_seen_source(dedupe_key):
                    continue

                sidecar = _read_sidecar(img_path)
                metrics: dict[str, Any] = {}
                inspection_id: str | None = None
                source_sequence = _extract_sequence_from_name(img_path.stem)
                camera_id = f"bypass:{watch_path.name}"
                params_hash: str | None = None
                sync_status = "unverified"
                status = _infer_status_from_path(img_path)

                if sidecar is not None:
                    if isinstance(sidecar.get("metrics"), Mapping):
                        metrics = dict(sidecar["metrics"])
                    else:
                        metrics = {
                            k: v for k, v in sidecar.items()
                            if k not in ("inspection_id", "source_sequence", "camera_id", "params_hash", "status", "sync_status")
                        }
                    raw_iid = sidecar.get("inspection_id")
                    inspection_id = str(raw_iid) if raw_iid not in ("", None) else None
                    if sidecar.get("source_sequence") is not None:
                        try:
                            source_sequence = int(sidecar["source_sequence"])
                        except (TypeError, ValueError):
                            pass
                    if sidecar.get("camera_id"):
                        camera_id = str(sidecar["camera_id"])
                    if sidecar.get("params_hash"):
                        params_hash = str(sidecar["params_hash"])
                    if sidecar.get("status") is not None:
                        status = normalize_status(
                            sidecar["status"],
                            ok_values=self.spec.ok_values or None,
                            ng_values=self.spec.ng_values or None,
                        )
                    # Metrics or an inspection identifier alone do not prove that the
                    # sidecar and image came from one atomic kernel result.  Only trust
                    # an explicit producer declaration; otherwise retain unknown
                    # provenance instead of manufacturing exact synchronization.
                    declared_sync = str(sidecar.get("sync_status") or "unknown")
                    sync_status = declared_sync if declared_sync in VALID_SYNC_STATUSES else "unknown"

                if params_hash is None:
                    params_hash = _lazy_webapi_params_hash()

                res = self.store.ingest(
                    image_src=img_path,
                    camera_id=camera_id,
                    run_id=self.run_id,
                    source_mode="bypass_watch",
                    source_path=str(img_path.resolve()),
                    source_sequence=source_sequence,
                    inspection_id=inspection_id,
                    sync_status=sync_status,
                    params_hash=params_hash,
                    status=status,
                    metrics=metrics,
                    dedupe_key=dedupe_key,
                    captured_at=stat.st_mtime,
                )
                if not res.get("duplicate") and res.get("record"):
                    ingested.append(res["record"])
        return ingested

    def _sample_webapi(self, host_state: Mapping[str, Any]) -> dict[str, Any] | None:
        from .domains import runtime as rt_dom

        if not self.spec.snap_comp or not host_state.get("connected"):
            return None
        self.store.tmp_dir.mkdir(parents=True, exist_ok=True)
        tmp_path = (self.store.tmp_dir / f"snap_{uuid.uuid4().hex[:10]}.jpg").resolve()
        snap_attrs: list[str] | None = None
        if self.spec.attrs:
            prefix = f"{self.spec.snap_comp}."
            snap_attrs = [a[len(prefix):] if a.startswith(prefix) else a for a in self.spec.attrs]
        try:
            snap_res = rt_dom.snap(
                self.cfg,
                self.spec.snap_comp,
                attrs=snap_attrs,
                image_attr=self.spec.image_attr,
                out=str(tmp_path),
                wait=self.spec.wait,
                sync_comp=self.spec.sync_comp,
                url=str(host_state["base"]),
            )
            snap_data = dict(snap_res.data)
            attrs_map = dict(snap_data.get("attrs") or {})
            identity = dict(snap_data.get("frame_identity") or {})
            source_sequence: int | None = None
            after_counters = identity.get("after_image") or identity.get("after_wait") or {}
            if isinstance(after_counters, Mapping):
                for val in after_counters.values():
                    try:
                        source_sequence = int(float(str(val)))
                        break
                    except (TypeError, ValueError):
                        continue

            tier = str(identity.get("tier") or "")
            atomic = bool(identity.get("atomic"))
            identity_sync = str(identity.get("sync_status") or "")
            if atomic and identity_sync == "exact":
                sync_status = "exact"
                # A frame/native ID is not automatically an inspection ID.  Preserve
                # only an explicitly supplied inspection identity from an atomic
                # bundle rather than re-labelling native_id.
                inspection_id = identity.get("inspection_id")
            elif tier in ("native_verified", "capture_window_stable"):
                sync_status = "capture_window_stable"
                inspection_id = None
            else:
                sync_status = "unverified"
                inspection_id = None

            status_raw = None
            if self.spec.status_attr:
                short_key = self.spec.status_attr.split(".", 1)[1] if self.spec.status_attr.startswith(f"{self.spec.snap_comp}.") else self.spec.status_attr
                status_raw = attrs_map.get(short_key)
                if status_raw is None:
                    status_raw = attrs_map.get(self.spec.status_attr)
            else:
                for candidate in ("是否合格", f"{self.spec.snap_comp}.是否合格", "检测结果综合-1.是否合格"):
                    if candidate in attrs_map and attrs_map[candidate] is not None:
                        status_raw = attrs_map[candidate]
                        break
            status = normalize_status(
                status_raw,
                ok_values=self.spec.ok_values or None,
                ng_values=self.spec.ng_values or None,
            )
            saved_file = Path(str((snap_data.get("image") or {}).get("path") or tmp_path))
            res = self.store.ingest(
                image_src=saved_file,
                camera_id=self.spec.snap_comp,
                run_id=self.run_id,
                source_mode="webapi_snap",
                source_path=None,
                source_sequence=source_sequence,
                inspection_id=inspection_id,  # None unless native_verified provides real native ID
                sync_status=sync_status,
                params_hash=compute_params_hash(attrs_map),
                status=status,
                metrics=attrs_map,
                extra={"fresh": snap_data.get("fresh"), "frame_identity": identity},
            )
            return res.get("record")
        finally:
            if tmp_path.is_file():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass

    def _sample_source(self, source: Mapping[str, Any], host_state: Mapping[str, Any]) -> dict[str, Any] | None:
        """Sample one camera source; each row carries its explicit camera_id."""
        from .domains import runtime as rt_dom

        snap_comp = str(source.get("snap_comp") or "").strip()
        if not snap_comp or not host_state.get("connected"):
            return None
        camera_id = str(source.get("camera_id") or snap_comp).strip()
        image_attr = str(source.get("image_attr") or self.spec.image_attr or "输出图像")
        raw_attrs = source.get("attrs") or self.spec.attrs
        if isinstance(raw_attrs, str):
            attrs_list = [a for a in raw_attrs.split(",") if a.strip()]
        else:
            attrs_list = [str(a) for a in (raw_attrs or [])]
        sync_comp = source.get("sync_comp") or self.spec.sync_comp
        status_attr = source.get("status_attr") or self.spec.status_attr
        wait = float(source.get("wait", self.spec.wait) or 0.0)

        self.store.tmp_dir.mkdir(parents=True, exist_ok=True)
        tmp_path = (self.store.tmp_dir / f"snap_{uuid.uuid4().hex[:10]}.jpg").resolve()
        snap_attrs: list[str] | None = None
        if attrs_list:
            prefix = f"{snap_comp}."
            snap_attrs = [a[len(prefix):] if a.startswith(prefix) else a for a in attrs_list]
        try:
            snap_res = rt_dom.snap(
                self.cfg,
                snap_comp,
                attrs=snap_attrs,
                image_attr=image_attr,
                out=str(tmp_path),
                wait=wait,
                sync_comp=sync_comp,
                url=str(host_state["base"]),
            )
            snap_data = dict(snap_res.data)
            attrs_map = dict(snap_data.get("attrs") or {})
            identity = dict(snap_data.get("frame_identity") or {})
            source_sequence: int | None = None
            after_counters = identity.get("after_image") or identity.get("after_wait") or {}
            if isinstance(after_counters, Mapping):
                for val in after_counters.values():
                    try:
                        source_sequence = int(float(str(val)))
                        break
                    except (TypeError, ValueError):
                        continue

            tier = str(identity.get("tier") or "")
            atomic = bool(identity.get("atomic"))
            identity_sync = str(identity.get("sync_status") or "")
            if atomic and identity_sync == "exact":
                sync_status = "exact"
                inspection_id = identity.get("inspection_id")
            elif tier in ("native_verified", "capture_window_stable"):
                sync_status = "capture_window_stable"
                inspection_id = None
            else:
                sync_status = "unverified"
                inspection_id = None

            status_raw = None
            if status_attr:
                short_key = status_attr.split(".", 1)[1] if status_attr.startswith(f"{snap_comp}.") else status_attr
                status_raw = attrs_map.get(short_key)
                if status_raw is None:
                    status_raw = attrs_map.get(status_attr)
            else:
                for candidate in ("是否合格", f"{snap_comp}.是否合格", "检测结果综合-1.是否合格"):
                    if candidate in attrs_map and attrs_map[candidate] is not None:
                        status_raw = attrs_map[candidate]
                        break
            status = normalize_status(
                status_raw,
                ok_values=self.spec.ok_values or None,
                ng_values=self.spec.ng_values or None,
            )
            saved_file = Path(str((snap_data.get("image") or {}).get("path") or tmp_path))
            res = self.store.ingest(
                image_src=saved_file,
                camera_id=camera_id,
                run_id=self.run_id,
                source_mode="webapi_snap",
                source_path=None,
                source_sequence=source_sequence,
                inspection_id=inspection_id,
                sync_status=sync_status,
                params_hash=compute_params_hash(attrs_map),
                status=status,
                metrics=attrs_map,
                extra={"fresh": snap_data.get("fresh"), "frame_identity": identity, "snap_comp": snap_comp},
            )
            return res.get("record")
        finally:
            if tmp_path.is_file():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass

    def run_once(self) -> dict[str, Any]:
        """Run a single non-blocking collection cycle (SHM ring + bypass scan + WebApi sample if due)."""
        self._cycle_count += 1
        now = time.time()
        mono = time.monotonic()
        self._last_cycle_at = _utc_iso(now)

        needs_host = bool(
            self.spec.snap_comp
            or any(str(s.get("snap_comp") or "").strip() for s in self.spec.sources)
            or self.spec.watch_dirs
        )
        host_state = self._check_host() if needs_host else {"connected": False, "reason": "shm_only"}
        self._last_host_check = host_state
        if not host_state.get("connected") and (
            self.spec.snap_comp or any(str(s.get("snap_comp") or "").strip() for s in self.spec.sources)
        ):
            self._host_skips += 1

        ingested_records: list[dict[str, Any]] = []
        errors: list[str] = []

        if self._shm_readers:
            try:
                ingested_records.extend(self._ingest_shm())
            except Exception as exc:
                msg = f"shm_ring: {type(exc).__name__}: {exc}"
                errors.append(msg)
                self.store.record_error(msg)

        if self.spec.watch_dirs:
            try:
                ingested_records.extend(self._ingest_bypass_dirs(host_state, now))
            except Exception as exc:  # isolate bypass errors from WebApi sampling
                msg = f"bypass_watch: {type(exc).__name__}: {exc}"
                errors.append(msg)
                self.store.record_error(msg)

        if host_state.get("connected"):
            native_events = self._poll_native_events(host_state)
            triggered_comps = {
                str(ev.get("component") or "")
                for ev in native_events
                if isinstance(ev, Mapping) and int(ev.get("major") or 0) in (6, 7, 10)
            }
            if self.spec.sources:
                source_specs: list[Mapping[str, Any]] = [
                    s for s in self.spec.sources if str(s.get("snap_comp") or "").strip()
                ]
            elif self.spec.snap_comp:
                source_specs = [{
                    "camera_id": self.spec.snap_comp,
                    "snap_comp": self.spec.snap_comp,
                }]
            else:
                source_specs = []
            for source in source_specs:
                camera_id = str(source.get("camera_id") or source.get("snap_comp"))
                snap_comp_name = str(source.get("snap_comp") or "")
                sync_comp_name = str(source.get("sync_comp") or self.spec.sync_comp or "")
                event_hit = (
                    (snap_comp_name and snap_comp_name in triggered_comps)
                    or (sync_comp_name and sync_comp_name in triggered_comps)
                    or ("*" in triggered_comps)
                )
                last = self._last_sample_by_source.get(camera_id, 0.0)
                due = event_hit or last == 0.0 or (mono - last) >= max(0.0, self.spec.sample_interval_s)
                if not due:
                    continue
                self._last_sample_by_source[camera_id] = mono
                if not self.spec.sources:
                    self._last_sample_mono = mono
                try:
                    rec = self._sample_source(source, host_state)
                    if rec is not None:
                        ingested_records.append(rec)
                except Exception as exc:
                    msg = f"webapi_snap[{camera_id}]: {type(exc).__name__}: {exc}"
                    errors.append(msg)
                    self.store.record_error(msg)

        return {
            "run_id": self.run_id,
            "project": self.spec.project,
            "cycle": self._cycle_count,
            "at": self._last_cycle_at,
            "host_state": host_state,
            "ingested_count": len(ingested_records),
            "ingested_ids": [r["capture_id"] for r in ingested_records],
            "host_skips": self._host_skips,
            "errors": errors,
            "buffer": self.store.summary(),
        }

    def status_snapshot(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "config": self.spec.to_dict(),
            "cycle_count": self._cycle_count,
            "host_skips": self._host_skips,
            "native_events_seen": self._native_events_seen,
            "last_cycle_at": self._last_cycle_at,
            "last_host_check": self._last_host_check,
            "buffer": self.store.summary(),
        }
