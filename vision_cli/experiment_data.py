"""Experiment dataset manifest, split, leakage and coverage foundation.

This module is a local-only, library-first layer above
:mod:`vision_cli.image_dataset`.  It turns image paths plus labels/metadata into
a deterministic, JSON-serialisable manifest, then provides deterministic
stratified splitting, duplicate/leakage detection, coverage reporting and
manifest validation.

Design rules:

* No host, kernel or network access.  Only image bytes are hashed and file
  stat metadata is read.
* Return plain ``dict`` objects; raise :class:`vision_cli.errors.UsageError` or
  :class:`vision_cli.errors.ValidationError` (with a stable ``code``) for
  invalid arguments and manifest failures.
* Never write into source image directories.  All writes target an explicit
  output/state directory and are atomic (temp file + ``os.replace``).
* The schema is versioned; unknown versions are rejected instead of guessed.

The current schema version is :data:`SCHEMA_VERSION` (``1``).
"""

from __future__ import annotations

import copy
import csv
import hashlib
import io
import json
import math
import os
import random
import tempfile
from collections import Counter
from collections.abc import Iterable, Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .errors import CliError, UsageError, ValidationError
from .image_dataset import inspect_images, sha256_file

SCHEMA_VERSION = 1
MANIFEST_KIND = "vision_experiment_dataset"
SPLITS: tuple[str, ...] = ("train", "validation", "test")
DEFAULT_RATIOS: dict[str, float] = {"train": 0.7, "validation": 0.15, "test": 0.15}

#: Metadata names that are first-class in a vision experiment.  Users may add
#: any other key; these are only used for documentation and default coverage.
VISION_METADATA_FIELDS: tuple[str, ...] = (
    "station",
    "工位",
    "lighting",
    "光照",
    "angle",
    "角度",
    "batch",
    "批次",
    "captured_at",
    "camera",
    "project",
    "notes",
)

# Stable error codes returned in structured reports / exceptions.
E_MANIFEST_INVALID = "MANIFEST_INVALID"
E_MANIFEST_VERSION = "MANIFEST_VERSION_UNSUPPORTED"
E_ENTRY_INVALID = "ENTRY_INVALID"
E_DUPLICATE_ENTRY = "DUPLICATE_ENTRY"
E_DUPLICATE_HASH = "DUPLICATE_HASH"
E_UNKNOWN_SPLIT = "UNKNOWN_SPLIT"
E_UNSAFE_PATH = "UNSAFE_PATH"
E_MISSING_FILE = "MISSING_FILE"
E_NOT_A_FILE = "NOT_A_FILE"
E_SIZE_MISMATCH = "SIZE_MISMATCH"
E_HASH_MISMATCH = "HASH_MISMATCH"
E_UNREADABLE_FILE = "UNREADABLE_FILE"
E_UNSAFE_WRITE = "UNSAFE_WRITE"
E_INVALID_SIDECAR = "INVALID_SIDECAR"
E_INVALID_RATIOS = "INVALID_RATIOS"
E_INVALID_INSPECT = "INVALID_INSPECT_RESULT"

W_MISSING_LABEL = "MISSING_LABEL"
W_MISSING_METADATA = "MISSING_METADATA"
W_UNASSIGNED = "UNASSIGNED_ENTRY"
W_EMPTY_SPLIT = "EMPTY_SPLIT"
W_SMALL_SPLIT = "SMALL_SPLIT"
W_CLASS_IMBALANCE = "CLASS_IMBALANCE"
W_SINGLE_LABEL = "SINGLE_LABEL"
W_EMPTY_DATASET = "EMPTY_DATASET"
W_PATH_OUTSIDE_ROOT = "PATH_OUTSIDE_ROOT"
W_UNKNOWN_SPLIT_RESET = "UNKNOWN_SPLIT_RESET"


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _now_iso() -> str:
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def _warning(code: str, message: str, **extra: Any) -> dict[str, Any]:
    item: dict[str, Any] = {"code": code, "message": message}
    item.update(extra)
    return item


def _error(code: str, message: str, **extra: Any) -> dict[str, Any]:
    item: dict[str, Any] = {"code": code, "message": message}
    item.update(extra)
    return item


def _coerce_metadata(raw: Any) -> dict[str, Any]:
    """Normalise metadata to a JSON-safe dict with sorted keys."""
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise UsageError(
            "metadata 条目必须是对象 (dict)",
            code=E_ENTRY_INVALID,
            details={"value_type": type(raw).__name__},
        )
    out: dict[str, Any] = {}
    for key in sorted(raw, key=lambda item: str(item)):
        value = raw[key]
        if value is None or isinstance(value, (bool, int, float, str)):
            out[str(key)] = value
        else:
            out[str(key)] = str(value)
    return out


def _coerce_label(raw: Any) -> str | None:
    if raw is None:
        return None
    if isinstance(raw, str):
        return raw
    if isinstance(raw, (bool, int, float)):
        return str(raw)
    return str(raw)


def _path_keys(raw: str | Path) -> list[str]:
    """Candidate lookup keys for a path mapping (raw/relative/absolute/normcase)."""
    text = str(raw)
    keys = [text]
    try:
        path = Path(text)
    except (OSError, ValueError):
        return keys
    for candidate in (str(path), path.as_posix(), os.path.normcase(str(path))):
        if candidate and candidate not in keys:
            keys.append(candidate)
    try:
        resolved = os.path.normcase(str(path.resolve()))
        if resolved and resolved not in keys:
            keys.append(resolved)
    except (OSError, ValueError):
        pass
    return keys


def _merge_indices(*mappings: Mapping[str, Any] | None) -> dict[str, Any]:
    """Build a path lookup index; earlier mappings take precedence."""
    index: dict[str, Any] = {}
    for mapping in mappings:
        for key, value in (mapping or {}).items():
            for alias in _path_keys(key):
                index.setdefault(alias, value)
    return index


def _lookup(index: Mapping[str, Any], raw: str | Path) -> Any:
    for alias in _path_keys(raw):
        if alias in index:
            return index[alias]
    return None


def _is_unsafe_path(raw: Any) -> str | None:
    """Return a short reason when a manifest path is unsafe to resolve."""
    if not isinstance(raw, str) or not raw.strip():
        return "empty"
    if "\x00" in raw:
        return "nul_byte"
    try:
        path = Path(raw)
    except (OSError, ValueError):
        return "invalid"
    if any(part == ".." for part in path.parts):
        return "parent_traversal"
    # ``C:foo`` is drive-relative on Windows and must not be trusted.
    if path.drive and not path.root:
        return "drive_relative"
    return None


def _resolve_entry_path(raw: str | Path, root: str | Path | None) -> Path:
    path = Path(str(raw))
    if root is not None and not path.is_absolute():
        path = Path(str(root)) / path
    return path


def _store_path(raw: str | Path, root: str | Path | None) -> tuple[str, bool]:
    """Return ``(stored_path, outside_root)``; relative under ``root`` when possible."""
    path = Path(str(raw))
    if root is None:
        return path.as_posix(), False
    try:
        relative = path.resolve().relative_to(Path(str(root)).resolve())
        return relative.as_posix(), False
    except (OSError, ValueError):
        return path.as_posix(), True


def _entry_sort_key(entry: Mapping[str, Any]) -> tuple[str, str, str]:
    metadata = entry.get("metadata") or {}
    try:
        meta_text = json.dumps(metadata, sort_keys=True, ensure_ascii=False)
    except (TypeError, ValueError):
        meta_text = str(metadata)
    return (
        str(entry.get("path") or ""),
        str(entry.get("sha256") or ""),
        meta_text,
    )


def _group_seed(seed: int, group_key: tuple[str, ...]) -> int:
    payload = json.dumps([int(seed), list(group_key)], ensure_ascii=False)
    digest = hashlib.sha256(payload.encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big")


def _normalize_ratios(ratios: Mapping[str, float] | None) -> dict[str, float]:
    if ratios is None:
        ratios = DEFAULT_RATIOS
    if not isinstance(ratios, Mapping):
        raise UsageError("ratios 必须是对象", code=E_INVALID_RATIOS)
    unknown = sorted(set(ratios) - set(SPLITS))
    if unknown:
        raise UsageError(
            f"未知的 split 名称: {', '.join(unknown)}",
            code=E_INVALID_RATIOS,
            details={"unknown": unknown},
        )
    values: dict[str, float] = {}
    for split in SPLITS:
        try:
            value = float(ratios.get(split, 0.0))
        except (TypeError, ValueError) as exc:
            raise UsageError(
                f"split `{split}` 的比例必须是数字",
                code=E_INVALID_RATIOS,
            ) from exc
        if not math.isfinite(value) or value < 0:
            raise UsageError(
                f"split `{split}` 的比例必须为非负有限数字",
                code=E_INVALID_RATIOS,
            )
        values[split] = value
    total = sum(values.values())
    if total <= 0:
        raise UsageError("split 比例之和必须大于 0", code=E_INVALID_RATIOS)
    return {split: round(values[split] / total, 10) for split in SPLITS}


def _allocate(n: int, ratios: Mapping[str, float]) -> dict[str, int]:
    """Deterministic integer allocation for one stratum.

    When there are at least as many items as non-empty splits, every non-empty
    split receives one item first (so small datasets do not silently lose a
    split), then the remainder is distributed with the largest-remainder
    method.
    """
    active = [split for split in SPLITS if ratios.get(split, 0.0) > 0]
    counts = {split: 0 for split in SPLITS}
    if n <= 0 or not active:
        return counts
    if n >= len(active) and len(active) > 1:
        for split in active:
            counts[split] = 1
        remaining = n - len(active)
    else:
        remaining = n
        active = list(SPLITS)

    raw = {split: remaining * ratios.get(split, 0.0) for split in active}
    floor = {split: int(math.floor(raw[split])) for split in active}
    assigned = sum(floor.values())
    extra = remaining - assigned
    order = sorted(
        active,
        key=lambda split: (-(raw[split] - floor[split]), SPLITS.index(split)),
    )
    for split in order[: max(0, extra)]:
        floor[split] += 1
    for split in active:
        counts[split] += floor[split]
    return counts


def _label_for_counts(entry: Mapping[str, Any]) -> str:
    label = entry.get("label")
    return "__unlabeled__" if label is None else str(label)


def _split_for_counts(entry: Mapping[str, Any]) -> str:
    split = entry.get("split")
    return split if split in SPLITS else "unassigned"


def _metadata_fields(entries: Iterable[Mapping[str, Any]]) -> list[str]:
    fields: set[str] = set()
    for entry in entries:
        metadata = entry.get("metadata")
        if isinstance(metadata, Mapping):
            fields.update(str(key) for key in metadata)
    return sorted(fields)


def _counts(entries: list[Mapping[str, Any]]) -> dict[str, Any]:
    by_label: Counter[str] = Counter()
    by_split: Counter[str] = Counter()
    invalid = 0
    for entry in entries:
        by_label[_label_for_counts(entry)] += 1
        by_split[_split_for_counts(entry)] += 1
        if entry.get("ok") is False:
            invalid += 1
    return {
        "total": len(entries),
        "valid": len(entries) - invalid,
        "invalid": invalid,
        "by_label": dict(sorted(by_label.items())),
        "by_split": {
            split: by_split.get(split, 0) for split in (*SPLITS, "unassigned")
        },
    }


# ---------------------------------------------------------------------------
# Fingerprint
# ---------------------------------------------------------------------------


def compute_fingerprint(manifest: Mapping[str, Any]) -> str:
    """Deterministic SHA-256 over the semantic content of a manifest.

    The timestamp, dataset id and warnings are intentionally excluded so the
    same dataset content yields the same fingerprint across builds and splits
    that only change assignments produce a new fingerprint (splits are part of
    the semantic content).
    """
    entries = manifest.get("entries") or []
    canonical: list[dict[str, Any]] = []
    for entry in sorted(entries, key=_entry_sort_key):
        if not isinstance(entry, Mapping):
            continue
        metadata = entry.get("metadata") or {}
        if not isinstance(metadata, Mapping):
            metadata = {}
        canonical.append(
            {
                "path": entry.get("path"),
                "sha256": entry.get("sha256"),
                "label": entry.get("label"),
                "split": entry.get("split"),
                "metadata": {
                    str(key): metadata[key] for key in sorted(metadata, key=str)
                },
            }
        )
    payload = json.dumps(
        {"schema_version": SCHEMA_VERSION, "entries": canonical},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _refresh_manifest(manifest: dict[str, Any]) -> dict[str, Any]:
    entries = manifest.get("entries") or []
    manifest["counts"] = _counts(entries)
    manifest["metadata_fields"] = _metadata_fields(entries)
    fingerprint = compute_fingerprint(manifest)
    manifest["fingerprint"] = fingerprint
    if manifest.get("dataset_id_derived"):
        manifest["dataset_id"] = f"ds-{fingerprint[:12]}"
    return manifest


# ---------------------------------------------------------------------------
# Sidecar loading
# ---------------------------------------------------------------------------


def _normalize_sidecar_payload(payload: Any, source: str) -> dict[str, Any]:
    labels: dict[str, Any] = {}
    metadata: dict[str, Any] = {}
    splits: dict[str, Any] = {}

    def consume_record(record: Mapping[str, Any]) -> None:
        raw_path = record.get("path")
        if raw_path is None or str(raw_path).strip() == "":
            return
        path = str(raw_path)
        if "label" in record:
            labels[path] = record.get("label")
        if "split" in record:
            splits[path] = record.get("split")
        nested = record.get("metadata")
        if isinstance(nested, Mapping):
            meta = _coerce_metadata(nested)
        else:
            meta = {}
        excluded = {"path", "label", "split", "metadata"}
        for key, value in record.items():
            if key in excluded:
                continue
            meta[str(key)] = value
        if meta:
            metadata[path] = _coerce_metadata(meta)

    if isinstance(payload, list):
        for item in payload:
            if isinstance(item, Mapping):
                consume_record(item)
    elif isinstance(payload, Mapping):
        if any(key in payload for key in ("labels", "metadata", "splits", "entries")):
            if isinstance(payload.get("labels"), Mapping):
                for key, value in payload["labels"].items():
                    labels[str(key)] = value
            if isinstance(payload.get("metadata"), Mapping):
                for key, value in payload["metadata"].items():
                    if isinstance(value, Mapping):
                        metadata[str(key)] = _coerce_metadata(value)
            if isinstance(payload.get("splits"), Mapping):
                for key, value in payload["splits"].items():
                    splits[str(key)] = value
            records = payload.get("entries")
            if isinstance(records, list):
                for item in records:
                    if isinstance(item, Mapping):
                        consume_record(item)
        else:
            for key, value in payload.items():
                path = str(key)
                if isinstance(value, Mapping):
                    consume_record({"path": path, **value})
                else:
                    labels[path] = value
    else:
        raise UsageError(
            f"sidecar 内容格式不支持 ({source})",
            code=E_INVALID_SIDECAR,
            details={"path": source},
        )
    return {"labels": labels, "metadata": metadata, "splits": splits}


def load_sidecar(path: str | Path) -> dict[str, Any]:
    """Load a JSON or CSV label/metadata/split sidecar.

    Supported JSON shapes:

    * ``{"labels": {path: label}, "metadata": {path: {...}}, "splits": {...}}``
    * a list of records: ``{"path": ..., "label": ..., "split": ...,
      "metadata": {...}}`` (extra keys become metadata)
    * a mapping of ``path -> label`` or ``path -> {label, split, metadata, ...}``

    CSV requires a ``path`` column; ``label`` and ``split`` are special and all
    other columns become metadata.
    """
    source = str(path)
    sidecar_path = Path(source)
    try:
        text = sidecar_path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise UsageError(
            f"无法读取 sidecar: {source} ({exc})",
            code=E_INVALID_SIDECAR,
            details={"path": source, "reason": type(exc).__name__},
        ) from exc

    if sidecar_path.suffix.lower() == ".csv":
        labels: dict[str, Any] = {}
        metadata: dict[str, Any] = {}
        splits: dict[str, Any] = {}
        try:
            reader = csv.DictReader(io.StringIO(text))
            if not reader.fieldnames or "path" not in reader.fieldnames:
                raise UsageError(
                    f"CSV sidecar 缺少 path 列: {source}",
                    code=E_INVALID_SIDECAR,
                    details={"path": source},
                )
            for row in reader:
                raw_path = (row.get("path") or "").strip()
                if not raw_path:
                    continue
                if "label" in row or "label" in (reader.fieldnames or []):
                    labels[raw_path] = row.get("label")
                if "split" in row or "split" in (reader.fieldnames or []):
                    splits[raw_path] = row.get("split")
                meta = {
                    key: value
                    for key, value in row.items()
                    if key not in {"path", "label", "split"} and value not in (None, "")
                }
                if meta:
                    metadata[raw_path] = _coerce_metadata(meta)
        except csv.Error as exc:
            raise UsageError(
                f"CSV sidecar 解析失败: {source} ({exc})",
                code=E_INVALID_SIDECAR,
                details={"path": source},
            ) from exc
        return {"labels": labels, "metadata": metadata, "splits": splits}

    try:
        payload = json.loads(text)
    except ValueError as exc:
        raise UsageError(
            f"JSON sidecar 解析失败: {source} ({exc})",
            code=E_INVALID_SIDECAR,
            details={"path": source},
        ) from exc
    return _normalize_sidecar_payload(payload, source)


# ---------------------------------------------------------------------------
# Build
# ---------------------------------------------------------------------------


def build_manifest(
    paths: Iterable[str | Path],
    *,
    labels: Mapping[str, Any] | None = None,
    metadata: Mapping[str, Mapping[str, Any]] | None = None,
    splits: Mapping[str, Any] | None = None,
    root: str | Path | None = None,
    cache_dir: str | Path | None = None,
    dataset_id: str | None = None,
    created_at: str | None = None,
    sidecar: str | Path | None = None,
    inspect_result: Mapping[str, Any] | None = None,
    strict: bool = False,
) -> dict[str, Any]:
    """Build a versioned manifest from image paths, labels and metadata.

    Parameters
    ----------
    paths:
        Image paths in the desired entry order.  Paths are stored relative to
        ``root`` when they live under it, otherwise as POSIX absolute paths.
    labels / metadata / splits:
        Optional per-path mappings.  Explicit arguments override sidecar data.
    root:
        Optional dataset root used to store relative paths and to validate
        path containment later.
    cache_dir:
        Forwarded to :func:`vision_cli.image_dataset.inspect_images` so hashes
        can reuse the existing image hash cache.
    sidecar:
        Optional JSON/CSV sidecar loaded with :func:`load_sidecar`.
    inspect_result:
        Optional pre-computed ``inspect_images`` result (same path order) to
        avoid re-hashing.
    strict:
        When true, missing/unreadable images raise ``ValidationError`` instead
        of only producing warnings.
    """
    raw_paths = [str(item) for item in (paths if not isinstance(paths, (str, Path)) else [paths])]
    total = len(raw_paths)

    if sidecar is not None:
        side = load_sidecar(sidecar)
        side_labels = side.get("labels") or {}
        side_metadata = side.get("metadata") or {}
        side_splits = side.get("splits") or {}
    else:
        side_labels = {}
        side_metadata = {}
        side_splits = {}

    # Explicit arguments win over sidecar values, including when the two use
    # different but equivalent path representations (absolute vs relative).
    label_index = _merge_indices(labels, side_labels)
    metadata_index = _merge_indices(metadata, side_metadata)
    split_index = _merge_indices(splits, side_splits)

    if inspect_result is not None:
        rows = inspect_result.get("images")
        if not isinstance(rows, list) or len(rows) != total:
            raise UsageError(
                "inspect_result 与 paths 数量不一致",
                code=E_INVALID_INSPECT,
                details={"paths": total, "rows": len(rows) if isinstance(rows, list) else None},
            )
    else:
        inspected = inspect_images(raw_paths, cache_dir=cache_dir)
        rows = inspected.get("images") or []

    entries: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    invalid: list[dict[str, Any]] = []

    for index, raw in enumerate(raw_paths):
        row = rows[index] if index < len(rows) else {}
        stored_path, outside_root = _store_path(raw, root)
        if outside_root:
            warnings.append(
                _warning(
                    W_PATH_OUTSIDE_ROOT,
                    f"路径不在 root 内，已按绝对路径记录: {raw}",
                    path=raw,
                    root=str(root),
                )
            )

        label = _coerce_label(_lookup(label_index, raw))
        if label is None:
            warnings.append(
                _warning(W_MISSING_LABEL, f"缺少标签 (label): {raw}", path=stored_path)
            )

        raw_meta = _lookup(metadata_index, raw)
        entry_metadata = _coerce_metadata(raw_meta) if raw_meta is not None else {}

        split_raw = _lookup(split_index, raw)
        split: str | None
        if split_raw in SPLITS:
            split = split_raw
        elif split_raw in (None, ""):
            split = None
        else:
            raise UsageError(
                f"未知 split `{split_raw}`: {raw}",
                code=E_UNKNOWN_SPLIT,
                details={"path": raw, "split": split_raw},
            )

        try:
            stat_result = Path(raw).stat()
            size: int | None = int(stat_result.st_size)
        except OSError:
            size = None

        ok = bool(row.get("ok"))
        error = row.get("error")
        entry = {
            "path": stored_path,
            "size": size,
            "sha256": row.get("sha256"),
            "label": label,
            "split": split,
            "metadata": entry_metadata,
            "width": row.get("width"),
            "height": row.get("height"),
            "format": row.get("format"),
            "ok": ok,
            "error": error,
        }
        entries.append(entry)
        if not ok:
            code = E_MISSING_FILE if error == "not_found" else E_UNREADABLE_FILE
            invalid.append(
                _error(
                    code,
                    f"图像不可用: {raw} ({error})",
                    path=stored_path,
                    reason=error,
                )
            )
            warnings.append(
                _warning(
                    code,
                    f"图像不可用: {raw} ({error})",
                    path=stored_path,
                    reason=error,
                )
            )

    if strict and invalid:
        raise ValidationError(
            f"数据集包含 {len(invalid)} 个不可用图像",
            code=invalid[0]["code"],
            details={"errors": invalid, "total": total},
        )

    fingerprint = compute_fingerprint({"entries": entries})
    derived = dataset_id is None
    entry_manifest: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "kind": MANIFEST_KIND,
        "created_at": created_at or _now_iso(),
        "dataset_id": dataset_id if dataset_id is not None else f"ds-{fingerprint[:12]}",
        "dataset_id_derived": derived,
        "fingerprint": fingerprint,
        "root": str(Path(str(root)).resolve()) if root is not None else None,
        "counts": _counts(entries),
        "metadata_fields": _metadata_fields(entries),
        "split_strategy": None,
        "seed": None,
        "warnings": warnings,
        "entries": entries,
    }
    return entry_manifest


# ---------------------------------------------------------------------------
# Split
# ---------------------------------------------------------------------------


def split_manifest(
    manifest: Mapping[str, Any],
    *,
    ratios: Mapping[str, float] | None = None,
    seed: int = 0,
    stratify_by: Iterable[str] | None = ("label",),
    preserve_existing: bool = True,
) -> dict[str, Any]:
    """Assign deterministic, stratified splits and return a new manifest.

    Existing valid split values are preserved when ``preserve_existing`` is
    true; only unassigned (or unknown) entries are allocated.  Grouping and
    shuffling are order-independent for the same set of entries and ``seed``,
    so repeated runs produce identical assignments.
    """
    normalized = _normalize_ratios(ratios)
    try:
        seed_int = int(seed)
    except (TypeError, ValueError) as exc:
        raise UsageError("seed 必须是整数", code=E_INVALID_RATIOS) from exc

    result = copy.deepcopy(dict(manifest))
    entries = result.get("entries")
    if not isinstance(entries, list):
        raise UsageError("manifest.entries 必须是列表", code=E_MANIFEST_INVALID)
    if any(not isinstance(entry, dict) for entry in entries):
        raise UsageError("manifest.entries 只能包含对象", code=E_ENTRY_INVALID)

    strata = [str(key) for key in (stratify_by or ())]

    groups: dict[tuple[str, ...], list[int]] = {}
    preserved = 0
    reset_unknown = 0
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            continue
        current = entry.get("split")
        if preserve_existing and current in SPLITS:
            preserved += 1
            continue
        if current not in (None, ""):
            reset_unknown += 1
        key: list[str] = []
        for field in strata:
            if field == "label":
                key.append(_label_for_counts(entry))
            else:
                metadata = entry.get("metadata")
                value = (
                    metadata.get(field)
                    if isinstance(metadata, Mapping)
                    else None
                )
                key.append("__missing__" if value is None else str(value))
        groups.setdefault(tuple(key), []).append(index)

    warnings = result.get("warnings")
    if not isinstance(warnings, list):
        warnings = []
    if reset_unknown:
        warnings.append(
            _warning(
                W_UNKNOWN_SPLIT_RESET,
                f"{reset_unknown} 个条目的 split 未知，已重新分配",
                count=reset_unknown,
            )
        )

    for group_key in sorted(groups):
        indices = groups[group_key]
        # Sort so allocation is independent of the incoming entry order.
        indices = sorted(indices, key=lambda idx: _entry_sort_key(entries[idx]))
        random.Random(_group_seed(seed_int, group_key)).shuffle(indices)
        allocation = _allocate(len(indices), normalized)
        cursor = 0
        for split in SPLITS:
            for _ in range(allocation[split]):
                entries[indices[cursor]]["split"] = split
                cursor += 1

    result["warnings"] = warnings
    result["split_strategy"] = {
        "method": "stratified",
        "stratify_by": strata,
        "ratios": {split: normalized[split] for split in SPLITS},
        "seed": seed_int,
        "preserve_existing": bool(preserve_existing),
        "preserved": preserved,
    }
    result["seed"] = seed_int
    return _refresh_manifest(result)


# ---------------------------------------------------------------------------
# Leakage / duplicates
# ---------------------------------------------------------------------------


def detect_leakage(manifest: Mapping[str, Any]) -> dict[str, Any]:
    """Detect content duplicates (same SHA-256) and duplicate path entries.

    A duplicate becomes *cross-split leakage* when the same content appears in
    more than one assigned split.  Near-duplicate detection (resized/re-encoded
    copies) is intentionally out of scope.
    """
    entries = manifest.get("entries")
    if not isinstance(entries, list):
        raise UsageError("manifest.entries 必须是列表", code=E_MANIFEST_INVALID)

    by_hash: dict[str, list[int]] = {}
    by_path: dict[str, list[int]] = {}
    for index, entry in enumerate(entries):
        if not isinstance(entry, Mapping):
            continue
        digest = entry.get("sha256")
        if isinstance(digest, str) and digest:
            by_hash.setdefault(digest, []).append(index)
        raw_path = entry.get("path")
        if isinstance(raw_path, str) and raw_path:
            key = os.path.normcase(os.path.normpath(raw_path))
            by_path.setdefault(key, []).append(index)

    duplicates: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    leakage_count = 0
    for digest in sorted(by_hash):
        indices = by_hash[digest]
        if len(indices) < 2:
            continue
        paths = [str(entries[idx].get("path")) for idx in indices]
        assigned_splits = sorted(
            {
                str(entries[idx].get("split"))
                for idx in indices
                if entries[idx].get("split") in SPLITS
            }
        )
        cross_split = len(assigned_splits) > 1
        if cross_split:
            leakage_count += 1
        duplicates.append(
            {
                "sha256": digest,
                "indices": indices,
                "paths": paths,
                "splits": assigned_splits,
                "cross_split": cross_split,
            }
        )
        warnings.append(
            _warning(
                E_DUPLICATE_HASH,
                f"重复内容 SHA-256: {', '.join(paths)}",
                sha256=digest,
                paths=paths,
                cross_split=cross_split,
            )
        )

    aliases: list[dict[str, Any]] = []
    for key in sorted(by_path):
        indices = by_path[key]
        if len(indices) < 2:
            continue
        paths = [str(entries[idx].get("path")) for idx in indices]
        aliases.append({"path": key, "indices": indices, "paths": paths})
        warnings.append(
            _warning(
                E_DUPLICATE_ENTRY,
                f"重复条目路径: {key}",
                path=key,
                count=len(indices),
            )
        )

    return {
        "ok": not duplicates and not aliases,
        "duplicate_hash_count": len(duplicates),
        "leakage_count": leakage_count,
        "duplicate_entry_count": len(aliases),
        "duplicates": duplicates,
        "path_aliases": aliases,
        "warnings": warnings,
    }


# ---------------------------------------------------------------------------
# Coverage
# ---------------------------------------------------------------------------


def _stratum_value(value: Any) -> str:
    if value is None:
        return "__missing__"
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def coverage_report(
    manifest: Mapping[str, Any],
    *,
    metadata_keys: Iterable[str] | None = None,
    min_split_size: int = 1,
    imbalance_ratio: float = 2.0,
) -> dict[str, Any]:
    """Summarise label/split/metadata coverage and emit advisory warnings."""
    entries = manifest.get("entries")
    if not isinstance(entries, list):
        raise UsageError("manifest.entries 必须是列表", code=E_MANIFEST_INVALID)

    by_label: Counter[str] = Counter()
    by_split: Counter[str] = Counter()
    label_split: dict[str, Counter[str]] = {}
    missing_labels = 0

    fields = (
        [str(key) for key in metadata_keys]
        if metadata_keys is not None
        else list(manifest.get("metadata_fields") or ())
    )
    field_stats: dict[str, dict[str, Any]] = {
        field: {
            "present": 0,
            "missing": 0,
            "values": {},
        }
        for field in fields
    }

    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        label = _label_for_counts(entry)
        split = _split_for_counts(entry)
        by_label[label] += 1
        by_split[split] += 1
        label_split.setdefault(label, Counter())[split] += 1
        if entry.get("label") is None:
            missing_labels += 1
        metadata = entry.get("metadata")
        metadata = metadata if isinstance(metadata, Mapping) else {}
        for field in fields:
            value = metadata.get(field)
            stats = field_stats[field]
            if value is None:
                stats["missing"] += 1
                continue
            stats["present"] += 1
            key = _stratum_value(value)
            bucket = stats["values"].setdefault(
                key, {"count": 0, "by_split": Counter()}
            )
            bucket["count"] += 1
            bucket["by_split"][split] += 1

    warnings: list[dict[str, Any]] = []
    if not entries:
        warnings.append(_warning(W_EMPTY_DATASET, "数据集为空"))

    empty_splits = [split for split in SPLITS if by_split.get(split, 0) == 0]
    for split in empty_splits:
        warnings.append(
            _warning(W_EMPTY_SPLIT, f"split `{split}` 为空", split=split)
        )
    small_splits = [
        split
        for split in SPLITS
        if 0 < by_split.get(split, 0) < max(1, int(min_split_size))
    ]
    for split in small_splits:
        warnings.append(
            _warning(
                W_SMALL_SPLIT,
                f"split `{split}` 样本过少: {by_split[split]}",
                split=split,
                count=by_split[split],
            )
        )

    if missing_labels:
        warnings.append(
            _warning(
                W_MISSING_LABEL,
                f"{missing_labels} 个条目缺少标签",
                count=missing_labels,
            )
        )

    for field in fields:
        stats = field_stats[field]
        if stats["missing"]:
            warnings.append(
                _warning(
                    W_MISSING_METADATA,
                    f"元数据 `{field}` 缺失 {stats['missing']} 个条目",
                    field=field,
                    missing=stats["missing"],
                    present=stats["present"],
                )
            )

    class_counts = sorted(by_label.values())
    imbalance_value: float | None = None
    if len(class_counts) == 1:
        warnings.append(
            _warning(
                W_SINGLE_LABEL,
                f"只有一个标签类别: {next(iter(by_label))}",
                label=next(iter(by_label)),
            )
        )
    elif len(class_counts) > 1 and class_counts[0] > 0:
        imbalance_value = round(class_counts[-1] / class_counts[0], 4)
        if imbalance_value > float(imbalance_ratio):
            warnings.append(
                _warning(
                    W_CLASS_IMBALANCE,
                    f"类别不平衡: max/min = {imbalance_value}",
                    ratio=imbalance_value,
                    by_label=dict(sorted(by_label.items())),
                )
            )

    strata: list[dict[str, Any]] = []
    metadata_report: dict[str, Any] = {}
    for field in fields:
        stats = field_stats[field]
        values_report: dict[str, Any] = {}
        for value in sorted(stats["values"]):
            bucket = stats["values"][value]
            by_split_value = {
                split: bucket["by_split"].get(split, 0)
                for split in (*SPLITS, "unassigned")
            }
            values_report[value] = {
                "count": bucket["count"],
                "by_split": by_split_value,
            }
            strata.append(
                {
                    "field": field,
                    "value": value,
                    "count": bucket["count"],
                    "by_split": by_split_value,
                }
            )
        metadata_report[field] = {
            "present": stats["present"],
            "missing": stats["missing"],
            "values": values_report,
        }

    ok = bool(entries) and not empty_splits
    return {
        "ok": ok,
        "total": by_split.get("train", 0)
        + by_split.get("validation", 0)
        + by_split.get("test", 0)
        + by_split.get("unassigned", 0),
        "by_label": dict(sorted(by_label.items())),
        "by_split": {
            split: by_split.get(split, 0) for split in (*SPLITS, "unassigned")
        },
        "by_label_split": {
            label: {
                split: label_split[label].get(split, 0)
                for split in (*SPLITS, "unassigned")
            }
            for label in sorted(label_split)
        },
        "metadata": metadata_report,
        "strata": strata,
        "empty_splits": empty_splits,
        "small_splits": small_splits,
        "missing_labels": missing_labels,
        "imbalance_ratio": imbalance_value,
        "warnings": warnings,
    }


# ---------------------------------------------------------------------------
# Load / validate
# ---------------------------------------------------------------------------


def load_manifest(source: str | Path) -> dict[str, Any]:
    """Read and JSON-parse a manifest file, raising ``ValidationError`` on failure."""
    path = Path(str(source))
    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise ValidationError(
            f"无法读取 manifest: {source} ({exc})",
            code=E_MANIFEST_INVALID,
            details={"path": str(source), "reason": type(exc).__name__},
        ) from exc
    try:
        payload = json.loads(text)
    except ValueError as exc:
        raise ValidationError(
            f"manifest JSON 解析失败: {source} ({exc})",
            code=E_MANIFEST_INVALID,
            details={"path": str(source)},
        ) from exc
    if not isinstance(payload, dict):
        raise ValidationError(
            f"manifest 顶层必须是对象: {source}",
            code=E_MANIFEST_INVALID,
            details={"path": str(source)},
        )
    return payload


def split_paths(
    manifest: Mapping[str, Any],
    split: str | None = None,
    *,
    root: str | Path | None = None,
    only_ok: bool = True,
    require_exists: bool = False,
) -> list[str]:
    """Return absolute image paths for one split (or all splits when ``None``).

    Paths preserve manifest entry order. Relative POSIX paths are joined to the
    explicit ``root`` or ``manifest["root"]``. Entries marked ``ok=false`` are
    skipped by default; ``require_exists`` also filters paths that are not
    regular files (useful before starting a warm search session).
    """
    if not isinstance(manifest, Mapping):
        raise ValidationError("manifest 必须是对象", code=E_MANIFEST_INVALID)
    base = Path(str(root if root is not None else manifest.get("root") or ".")).expanduser()
    wanted = str(split) if split is not None else None
    entries = manifest.get("entries")
    if not isinstance(entries, list):
        raise ValidationError("manifest 缺少 entries 数组", code=E_MANIFEST_INVALID)
    paths: list[str] = []
    for index, entry in enumerate(entries):
        if not isinstance(entry, Mapping):
            raise ValidationError(
                f"manifest entry 必须是对象: index={index}",
                code=E_ENTRY_INVALID,
            )
        if wanted is not None and str(entry.get("split") or "") != wanted:
            continue
        if only_ok and entry.get("ok") is False:
            continue
        raw = str(entry.get("path") or "").strip()
        if not raw:
            raise ValidationError(
                f"manifest entry 缺少 path: index={index}",
                code=E_ENTRY_INVALID,
            )
        path = Path(raw)
        if not path.is_absolute():
            path = base / path
        resolved = path.resolve()
        if require_exists and not resolved.is_file():
            continue
        paths.append(str(resolved))
    if wanted is not None and not paths:
        raise ValidationError(
            f"split 没有可用图片: {wanted}",
            code=E_MANIFEST_INVALID,
            details={"split": wanted, "root": str(base)},
        )
    return paths


def validate_manifest(
    manifest: Mapping[str, Any] | str | Path,
    *,
    root: str | Path | None = None,
    check_files: bool = True,
    check_hashes: bool = True,
    check_duplicates: bool = True,
    raise_on_error: bool = False,
) -> dict[str, Any]:
    """Validate a manifest and return a structured errors/warnings report.

    Error codes include ``MANIFEST_INVALID``, ``MANIFEST_VERSION_UNSUPPORTED``,
    ``ENTRY_INVALID``, ``DUPLICATE_ENTRY``, ``UNKNOWN_SPLIT``, ``UNSAFE_PATH``,
    ``MISSING_FILE``, ``SIZE_MISMATCH``, ``HASH_MISMATCH`` and
    ``DUPLICATE_HASH``.  Set ``raise_on_error`` to raise ``ValidationError``
    whose ``code`` is the first error code.
    """
    errors: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    checked_files = 0

    if isinstance(manifest, Mapping):
        payload: dict[str, Any] = dict(manifest)
    else:
        try:
            payload = load_manifest(manifest)
        except CliError as exc:
            errors.append({"code": exc.code, "message": str(exc)})
            report = {
                "ok": False,
                "error_count": 1,
                "warning_count": 0,
                "checked_files": 0,
                "errors": errors,
                "warnings": warnings,
            }
            if raise_on_error:
                raise
            return report

    version = payload.get("schema_version")
    if isinstance(version, bool) or not isinstance(version, int):
        errors.append(
            _error(E_MANIFEST_INVALID, "缺少或非法的 schema_version")
        )
    elif version not in (SCHEMA_VERSION,):
        errors.append(
            _error(
                E_MANIFEST_VERSION,
                f"不支持的 schema_version: {version} (支持 {SCHEMA_VERSION})",
                schema_version=version,
            )
        )

    kind = payload.get("kind")
    if kind is not None and kind != MANIFEST_KIND:
        errors.append(
            _error(E_MANIFEST_INVALID, f"未知 manifest kind: {kind}", kind=kind)
        )

    entries = payload.get("entries")
    if not isinstance(entries, list):
        errors.append(_error(E_MANIFEST_INVALID, "manifest.entries 必须是列表"))
        entries = []

    root_resolved: Path | None = None
    if root is not None:
        try:
            root_resolved = Path(str(root)).resolve()
        except OSError:
            root_resolved = Path(str(root))

    seen_paths: dict[str, int] = {}
    hash_owner: dict[str, int] = {}

    for index, entry in enumerate(entries):
        if not isinstance(entry, Mapping):
            errors.append(
                _error(E_ENTRY_INVALID, f"条目 #{index} 必须是对象", index=index)
            )
            continue

        raw_path = entry.get("path")
        if not isinstance(raw_path, str):
            errors.append(
                _error(
                    E_ENTRY_INVALID,
                    f"条目 #{index} 缺少字符串 path",
                    index=index,
                )
            )
            continue
        unsafe = _is_unsafe_path(raw_path)
        if unsafe is not None:
            errors.append(
                _error(
                    E_UNSAFE_PATH,
                    f"不安全的路径 ({unsafe}): {raw_path}",
                    index=index,
                    path=raw_path,
                    reason=unsafe,
                )
            )
            continue

        resolved_path = _resolve_entry_path(raw_path, root_resolved)
        try:
            resolved_abs = resolved_path.resolve()
        except OSError:
            resolved_abs = resolved_path
        if root_resolved is not None and not resolved_abs.is_relative_to(root_resolved):
            errors.append(
                _error(
                    E_UNSAFE_PATH,
                    f"路径逃逸出 root: {raw_path}",
                    index=index,
                    path=raw_path,
                    reason="outside_root",
                )
            )
            continue

        split = entry.get("split")
        if split not in (None, "") and split not in SPLITS:
            errors.append(
                _error(
                    E_UNKNOWN_SPLIT,
                    f"未知 split `{split}`: {raw_path}",
                    index=index,
                    path=raw_path,
                    split=split,
                )
            )
        if split in (None, ""):
            warnings.append(
                _warning(
                    W_UNASSIGNED,
                    f"条目未分配 split: {raw_path}",
                    index=index,
                    path=raw_path,
                )
            )
        if entry.get("label") is None:
            warnings.append(
                _warning(
                    W_MISSING_LABEL,
                    f"条目缺少标签: {raw_path}",
                    index=index,
                    path=raw_path,
                )
            )

        path_key = os.path.normcase(
            os.path.normpath(str(resolved_abs))
        )
        if path_key in seen_paths:
            errors.append(
                _error(
                    E_DUPLICATE_ENTRY,
                    f"重复条目: {raw_path} (首次出现在 #{seen_paths[path_key]})",
                    index=index,
                    path=raw_path,
                    first_index=seen_paths[path_key],
                )
            )
        else:
            seen_paths[path_key] = index

        digest = entry.get("sha256")
        if check_duplicates and isinstance(digest, str) and digest:
            if digest in hash_owner:
                errors.append(
                    _error(
                        E_DUPLICATE_HASH,
                        f"重复内容 SHA-256: {raw_path} (首次出现在 #{hash_owner[digest]})",
                        index=index,
                        path=raw_path,
                        sha256=digest,
                        first_index=hash_owner[digest],
                    )
                )
            else:
                hash_owner[digest] = index

        if not check_files:
            continue
        checked_files += 1
        try:
            stat_result = resolved_path.stat()
        except FileNotFoundError:
            errors.append(
                _error(
                    E_MISSING_FILE,
                    f"文件不存在: {raw_path}",
                    index=index,
                    path=raw_path,
                )
            )
            continue
        except OSError as exc:
            errors.append(
                _error(
                    E_UNREADABLE_FILE,
                    f"无法读取文件: {raw_path} ({exc})",
                    index=index,
                    path=raw_path,
                    reason=type(exc).__name__,
                )
            )
            continue
        if not resolved_path.is_file():
            errors.append(
                _error(
                    E_NOT_A_FILE,
                    f"不是文件: {raw_path}",
                    index=index,
                    path=raw_path,
                )
            )
            continue

        expected_size = entry.get("size")
        if isinstance(expected_size, int) and not isinstance(expected_size, bool):
            if int(stat_result.st_size) != expected_size:
                errors.append(
                    _error(
                        E_SIZE_MISMATCH,
                        f"文件大小不匹配: {raw_path} "
                        f"(期望 {expected_size}, 实际 {stat_result.st_size})",
                        index=index,
                        path=raw_path,
                        expected=expected_size,
                        actual=int(stat_result.st_size),
                    )
                )

        if check_hashes and isinstance(digest, str) and digest:
            try:
                actual = sha256_file(resolved_path)
            except OSError as exc:
                errors.append(
                    _error(
                        E_UNREADABLE_FILE,
                        f"无法计算哈希: {raw_path} ({exc})",
                        index=index,
                        path=raw_path,
                    )
                )
                continue
            if actual != digest:
                errors.append(
                    _error(
                        E_HASH_MISMATCH,
                        f"SHA-256 不匹配: {raw_path}",
                        index=index,
                        path=raw_path,
                        expected=digest,
                        actual=actual,
                    )
                )

    report = {
        "ok": not errors,
        "error_count": len(errors),
        "warning_count": len(warnings),
        "checked_files": checked_files,
        "errors": errors,
        "warnings": warnings,
    }
    if errors and raise_on_error:
        first = errors[0]
        raise ValidationError(
            f"数据集清单校验失败: {first['message']}",
            code=str(first.get("code") or "VALIDATION_ERROR"),
            details=report,
        )
    return report


# ---------------------------------------------------------------------------
# Atomic writes
# ---------------------------------------------------------------------------


def _source_dirs(
    manifest: Mapping[str, Any],
    source_paths: Iterable[str | Path] | None,
) -> list[Path]:
    dirs: set[Path] = set()
    root = manifest.get("root")
    entries = manifest.get("entries")
    if isinstance(entries, list):
        for entry in entries:
            if not isinstance(entry, Mapping):
                continue
            raw_path = entry.get("path")
            if not isinstance(raw_path, str) or not raw_path:
                continue
            try:
                resolved = _resolve_entry_path(raw_path, root).resolve()
            except OSError:
                continue
            dirs.add(resolved.parent)
    for item in source_paths or ():
        path = Path(str(item))
        try:
            dirs.add(path.resolve() if path.is_dir() else path.resolve().parent)
        except OSError:
            continue
    return sorted(dirs, key=str)


def _assert_safe_write(
    destination: Path,
    *,
    target_dir: str | Path | None,
    source_dirs: Iterable[Path],
) -> Path:
    try:
        resolved = destination.resolve()
    except OSError:
        resolved = destination
    if target_dir is not None:
        try:
            allowed = Path(str(target_dir)).resolve()
        except OSError:
            allowed = Path(str(target_dir))
        if not resolved.is_relative_to(allowed):
            raise UsageError(
                f"写入目标不在 target_dir 内: {destination}",
                code=E_UNSAFE_WRITE,
                details={"destination": str(destination), "target_dir": str(target_dir)},
            )
    for source_dir in source_dirs:
        if resolved == source_dir or resolved.is_relative_to(source_dir):
            raise UsageError(
                f"拒绝写入源图像目录: {destination}",
                code=E_UNSAFE_WRITE,
                details={"destination": str(destination), "source_dir": str(source_dir)},
            )
    return resolved


def _atomic_write_bytes(destination: Path, payload: bytes) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{destination.name}.",
        suffix=".tmp",
        dir=str(destination.parent),
    )
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, destination)
        tmp_name = ""
    finally:
        if tmp_name:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def write_manifest(
    manifest: Mapping[str, Any],
    destination: str | Path,
    *,
    target_dir: str | Path | None = None,
    name: str = "manifest.json",
    source_paths: Iterable[str | Path] | None = None,
    indent: int = 2,
) -> dict[str, Any]:
    """Atomically write a manifest JSON file.

    ``destination`` may be a file or a directory (then ``name`` is appended).
    When ``target_dir`` is given the resolved destination must stay inside it.
    Writes inside any source image directory are always refused with
    ``UNSAFE_WRITE``.  Returns the written path, byte size and SHA-256.
    """
    destination_path = Path(str(destination))
    if destination_path.is_dir() or not destination_path.suffix:
        destination_path = destination_path / name
    resolved = _assert_safe_write(
        destination_path,
        target_dir=target_dir,
        source_dirs=_source_dirs(manifest, source_paths),
    )
    try:
        text = json.dumps(
            dict(manifest),
            ensure_ascii=False,
            indent=indent,
            default=str,
        )
    except (TypeError, ValueError) as exc:
        raise UsageError(
            f"manifest 无法序列化为 JSON: {exc}",
            code=E_MANIFEST_INVALID,
        ) from exc
    payload = (text + "\n").encode("utf-8")
    _atomic_write_bytes(resolved, payload)
    return {
        "path": str(resolved),
        "bytes": len(payload),
        "sha256": hashlib.sha256(payload).hexdigest(),
        "dataset_id": manifest.get("dataset_id"),
        "fingerprint": manifest.get("fingerprint"),
    }


def write_split_files(
    manifest: Mapping[str, Any],
    target_dir: str | Path,
    *,
    prefix: str = "",
    suffix: str = ".txt",
    source_paths: Iterable[str | Path] | None = None,
) -> dict[str, Any]:
    """Atomically write one path-per-line file for each split.

    ``train.txt`` / ``validation.txt`` / ``test.txt`` are always emitted;
    ``unassigned.txt`` is added only when unassigned entries exist.  The target
    directory must not be a source image directory.
    """
    try:
        target = Path(str(target_dir)).resolve()
    except OSError:
        target = Path(str(target_dir))
    _assert_safe_write(
        target / "_probe_",
        target_dir=target_dir,
        source_dirs=_source_dirs(manifest, source_paths),
    )

    entries = manifest.get("entries")
    if not isinstance(entries, list):
        raise UsageError("manifest.entries 必须是列表", code=E_MANIFEST_INVALID)

    buckets: dict[str, list[str]] = {split: [] for split in (*SPLITS, "unassigned")}
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        raw_path = entry.get("path")
        if not isinstance(raw_path, str) or not raw_path:
            continue
        buckets[_split_for_counts(entry)].append(raw_path)

    files: dict[str, Any] = {}
    for split in (*SPLITS, "unassigned"):
        paths = sorted(buckets[split])
        if split == "unassigned" and not paths:
            continue
        text = "\n".join(paths)
        if text:
            text += "\n"
        payload = text.encode("utf-8")
        destination = _assert_safe_write(
            target / f"{prefix}{split}{suffix}",
            target_dir=target_dir,
            source_dirs=_source_dirs(manifest, source_paths),
        )
        _atomic_write_bytes(destination, payload)
        files[split] = {
            "path": str(destination),
            "count": len(paths),
            "bytes": len(payload),
            "sha256": hashlib.sha256(payload).hexdigest(),
        }

    return {
        "target_dir": str(target),
        "files": files,
        "total": sum(bucket_count["count"] for bucket_count in files.values()),
    }
