"""Image dataset preflight for ``algo bench`` and ``algo auto-tune``.

The preflight is intentionally local-only: it reads file bytes for a stable
SHA-256 identity and asks Pillow to decode dimensions/format. No host, kernel or
network access happens here, and corrupt/unreadable inputs are reported as
invalid rows instead of aborting the whole inspection.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from pathlib import Path
from typing import Any, Iterable

_CHUNK_SIZE = 1024 * 1024
_SAMPLE_BYTES = 4096
_CACHE_FILE_NAME = "image_hash_cache.json"
_CACHE_VERSION = 2
_CACHE_FIELDS = ("sha256", "width", "height", "format", "ok", "error")


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(_CHUNK_SIZE), b""):
            digest.update(chunk)
    return digest.hexdigest()


def sha256_file(path: str | Path) -> str:
    """Public full-file SHA-256 helper shared with experiment dataset manifests.

    This is a thin wrapper over the existing internal implementation so the
    cache and inspection code paths keep a single hashing routine.
    """
    return _sha256_file(Path(path))


def _sample_sha256(path: Path, size: int) -> str:
    """Cheap head/tail fingerprint used to validate cache entries.

    The cache reuses full SHA-256 + decoded metadata only when path, size and
    mtime match.  A timestamp-preserving copy can still replace content with the
    same byte count; this 8 KiB sample (or the whole file when smaller) detects
    that case without re-reading/re-hashing large images.
    """
    digest = hashlib.sha256()
    digest.update(str(int(size)).encode("ascii"))
    digest.update(b"\0")
    with path.open("rb") as handle:
        if size <= _SAMPLE_BYTES * 2:
            digest.update(handle.read())
        else:
            digest.update(handle.read(_SAMPLE_BYTES))
            digest.update(b"\0")
            handle.seek(size - _SAMPLE_BYTES)
            digest.update(handle.read(_SAMPLE_BYTES))
    return digest.hexdigest()


def _cache_path(cache_dir: str | Path) -> Path:
    return Path(cache_dir) / _CACHE_FILE_NAME


def _cache_disabled() -> bool:
    """Escape hatch for cold-cache measurements: set ``VCLI_DISABLE_IMAGE_CACHE=1``."""
    return os.environ.get("VCLI_DISABLE_IMAGE_CACHE") == "1"


def _load_cache(cache_dir: str | Path) -> dict[str, dict[str, Any]]:
    """Best-effort cache read; a corrupt/missing/unreadable cache starts empty."""
    try:
        payload = json.loads(_cache_path(cache_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    entries = payload.get("entries") if isinstance(payload, dict) else None
    if not isinstance(entries, dict):
        return {}
    return {str(key): value for key, value in entries.items() if isinstance(value, dict)}


def _write_cache(cache_dir: str | Path, entries: dict[str, dict[str, Any]]) -> None:
    """Atomically persist the cache; cache failures must never break inspection."""
    path = _cache_path(cache_dir)
    payload = json.dumps(
        {"version": _CACHE_VERSION, "entries": entries},
        ensure_ascii=False,
        separators=(",", ":"),
        default=str,
    )
    tmp_name: str | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=".image_hash_cache.", suffix=".tmp", dir=str(path.parent)
        )
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
        os.replace(tmp_name, path)
        tmp_name = None
    except OSError:
        pass
    finally:
        if tmp_name is not None:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def _entry_matches(entry: dict[str, Any], stat_result: os.stat_result) -> bool:
    """Reuse a cache entry only when size *and* mtime_ns still match."""
    try:
        return (
            int(entry.get("size")) == int(stat_result.st_size)
            and int(entry.get("mtime_ns")) == int(stat_result.st_mtime_ns)
        )
    except (TypeError, ValueError):
        return False


def _row_from_cache(entry: dict[str, Any], raw_path: str) -> dict[str, Any]:
    return {
        "path": str(Path(raw_path)),
        "ok": bool(entry.get("ok")),
        "width": entry.get("width"),
        "height": entry.get("height"),
        "format": entry.get("format"),
        "sha256": entry.get("sha256"),
        "error": entry.get("error"),
        "duplicate_of": None,
    }


def _entry_from_row(row: dict[str, Any], stat_result: os.stat_result) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "size": int(stat_result.st_size),
        "mtime_ns": int(stat_result.st_mtime_ns),
    }
    for field in _CACHE_FIELDS:
        entry[field] = row.get(field)
    return entry


def _inspect_one(raw_path: str) -> dict[str, Any]:
    path = Path(str(raw_path))
    row: dict[str, Any] = {
        "path": str(path),
        "ok": False,
        "width": None,
        "height": None,
        "format": None,
        "sha256": None,
        "error": None,
        "duplicate_of": None,
    }

    try:
        if not path.exists():
            row["error"] = "not_found"
            return row
        if not path.is_file():
            row["error"] = "not_a_file"
            return row
        row["sha256"] = _sha256_file(path)
    except OSError as exc:
        row["error"] = f"unreadable:{type(exc).__name__}:{exc}"
        return row

    try:
        from PIL import Image

        # ``verify()`` detects truncated/corrupt payloads, but consumes the
        # decoder; reopen to read the actual dimensions/format.
        with Image.open(path) as probe:
            probe.verify()
        with Image.open(path) as image:
            width, height = image.size
            row["width"] = int(width)
            row["height"] = int(height)
            row["format"] = str(image.format or path.suffix.lstrip(".")).upper() or None
        row["ok"] = True
    except Exception as exc:  # noqa: BLE001 - a bad image is data, not a crash
        row["error"] = f"{type(exc).__name__}:{exc}"

    return row


def inspect_images(
    paths: Iterable[str | Path] | str | Path,
    cache_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Inspect image files and return a stable, JSON-friendly summary.

    Input order is preserved. ``duplicate_of`` points at the first *valid* image
    with the same SHA-256 (input order), and duplicate files are still counted as
    valid so callers can decide whether that is fatal.

    When ``cache_dir`` is given, SHA-256 and decode metadata are cached in
    ``<cache_dir>/image_hash_cache.json`` keyed by resolved path, size and
    ``mtime_ns``.  An entry is reused only while size *and* mtime still match, so
    edited files are re-inspected automatically.  The cache is written atomically
    and a corrupt cache is simply rebuilt.
    """

    if isinstance(paths, (str, Path)):
        items: list[str | Path] = [paths]
    else:
        items = list(paths)

    cache_enabled = cache_dir is not None and not _cache_disabled()
    cache: dict[str, dict[str, Any]] = _load_cache(cache_dir) if cache_enabled else {}
    cache_dirty = False
    cache_hits = 0
    cache_misses = 0
    rows: list[dict[str, Any]] = []

    for item in items:
        raw = str(item)
        cache_key: str | None = None
        stat_result: os.stat_result | None = None
        if cache_enabled:
            try:
                candidate = Path(raw)
                if candidate.is_file():
                    stat_result = candidate.stat()
                    cache_key = str(candidate.resolve())
            except OSError:
                cache_key = None
                stat_result = None

        entry = cache.get(cache_key) if cache_key is not None else None
        sample_hash: str | None = None
        if cache_key is not None and stat_result is not None:
            try:
                sample_hash = _sample_sha256(Path(cache_key), int(stat_result.st_size))
            except OSError:
                sample_hash = None
        if (
            entry is not None
            and stat_result is not None
            and sample_hash is not None
            and entry.get("sample_sha256") == sample_hash
            and _entry_matches(entry, stat_result)
        ):
            rows.append(_row_from_cache(entry, raw))
            cache_hits += 1
            continue

        row = _inspect_one(raw)
        if cache_enabled:
            cache_misses += 1
            if cache_key is not None and stat_result is not None:
                cached = _entry_from_row(row, stat_result)
                cached["sample_sha256"] = sample_hash
                cache[cache_key] = cached
                cache_dirty = True
        rows.append(row)

    if cache_enabled and cache_dirty:
        _write_cache(cache_dir, cache)

    seen: dict[str, str] = {}
    duplicates = 0
    warnings: list[str] = []
    for row in rows:
        if not row["ok"] or not row["sha256"]:
            continue
        first = seen.get(row["sha256"])
        if first is None:
            seen[row["sha256"]] = row["path"]
        else:
            row["duplicate_of"] = first
            duplicates += 1
            warnings.append(f"duplicate image hash: {row['path']} == {first}")

    valid = sum(1 for row in rows if row["ok"])
    invalid = len(rows) - valid
    summary = f"{valid}/{len(rows)} valid, {invalid} invalid, {duplicates} duplicate"
    return {
        "ok": invalid == 0,
        "total": len(rows),
        "valid": valid,
        "invalid": invalid,
        "duplicates": duplicates,
        "valid_count": valid,
        "invalid_count": invalid,
        "duplicate_count": duplicates,
        "summary": summary,
        "warnings": warnings,
        "images": rows,
        "cache": {
            "enabled": cache_enabled,
            "file": str(_cache_path(cache_dir)) if cache_enabled else None,
            "hits": cache_hits,
            "misses": cache_misses,
        },
    }


def image_entries(dataset: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Compact ``path/sha256/ok`` projection for run manifests."""
    entries: list[dict[str, Any]] = []
    for row in (dataset or {}).get("images") or []:
        entries.append(
            {
                "path": row.get("path"),
                "sha256": row.get("sha256"),
                "ok": bool(row.get("ok")),
            }
        )
    return entries
