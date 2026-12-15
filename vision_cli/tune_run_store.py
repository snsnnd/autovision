"""Atomic run records for ``algo auto-tune`` and ``algo bench``.

Each invocation gets an immutable directory::

    <state_dir>/tune_runs/<timestamp>_<kind>_<shortid>/
        manifest.json
        report.json
        command.txt
        images/            # optional rendered candidates

No run directory is ever reused: a UUID suffix is regenerated on collision and
JSON files are written via a temporary file + ``os.replace`` so a crash cannot
leave a partially written manifest/report.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from . import __version__

SCHEMA_VERSION = 1
RUNS_DIRNAME = "tune_runs"
IMAGE_SUFFIXES = (".bmp", ".png", ".jpg", ".jpeg", ".tif", ".tiff")

KIND_AUTO_TUNE = "auto-tune"
KIND_BENCH = "bench"
KIND_LIVE_TUNE = "live-tune"
KIND_ISOLATED_TUNE = "isolated-tune"


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    handle_fd, temp_name = tempfile.mkstemp(
        prefix=f"{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(handle_fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
    except BaseException:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise


def atomic_write_json(path: Path, payload: Any) -> None:
    text = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    _atomic_write_text(path, text)


def _command_line(argv: list[str]) -> str:
    if os.name == "nt":
        return subprocess.list2cmdline(argv)
    try:
        return shlex.join(argv)
    except AttributeError:  # pragma: no cover - Python < 3.8
        return " ".join(argv)


def _create_run_dir(state_dir: str | Path, kind: str, timestamp: str) -> tuple[str, Path]:
    base = Path(state_dir) / RUNS_DIRNAME
    while True:
        shortid = uuid.uuid4().hex[:8]
        run_id = f"{timestamp}_{kind}_{shortid}"
        run_dir = base / run_id
        try:
            run_dir.mkdir(parents=True, exist_ok=False)
        except FileExistsError:
            continue
        return run_id, run_dir


def _compact_dataset(dataset: dict[str, Any] | None) -> dict[str, Any] | None:
    if not dataset:
        return None
    return {
        "ok": bool(dataset.get("ok")),
        "total": int(dataset.get("total") or 0),
        "valid": int(dataset.get("valid") or 0),
        "invalid": int(dataset.get("invalid") or 0),
        "duplicates": int(dataset.get("duplicates") or 0),
        "summary": dataset.get("summary"),
    }


def _copy_rendered_images(source: str | Path | None, run_dir: Path) -> list[str]:
    """Best-effort copy of rendered candidate images into ``run_dir/images``."""
    if not source:
        return []
    src = Path(source)
    if not src.is_dir():
        return []
    resolved_src = src.resolve()
    resolved_run = run_dir.resolve()
    if resolved_src == resolved_run or resolved_run in resolved_src.parents:
        return []
    copied: list[str] = []
    try:
        destination = run_dir / "images"
        for path in sorted(resolved_src.iterdir(), key=lambda p: (p.name.lower(), p.name)):
            if not path.is_file() or path.suffix.lower() not in IMAGE_SUFFIXES:
                continue
            destination.mkdir(parents=True, exist_ok=True)
            target = destination / path.name
            shutil.copy2(path, target)
            copied.append(path.name)
    except OSError:
        # A run record must never turn a successful benchmark into a failure.
        return copied
    return copied


def _image_entries(dataset: dict[str, Any] | None) -> list[dict[str, Any]]:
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


def write_run_record(
    *,
    state_dir: str | Path,
    kind: str,
    algo: str | None,
    args: dict[str, Any] | None = None,
    dataset: dict[str, Any] | None = None,
    duration_ms: float | None = None,
    status: str = "ok",
    metrics: dict[str, Any] | None = None,
    seed: int | None = None,
    cli_argv: list[str] | None = None,
    results: list[dict[str, Any]] | None = None,
    rendered_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Write one immutable run record and return ``{run_id, run_dir}``."""

    argv = [str(item) for item in (cli_argv if cli_argv is not None else sys.argv)]
    timestamp = time.strftime("%Y%m%d_%H%M%S")
    created_at = datetime.now().astimezone().isoformat(timespec="seconds")
    duration = round(float(duration_ms), 2) if duration_ms is not None else None
    run_id, run_dir = _create_run_dir(state_dir, kind, timestamp)

    images = _image_entries(dataset)
    compact_dataset = _compact_dataset(dataset)
    metrics_payload = dict(metrics or {})
    result_payload = {"status": status, **metrics_payload}
    result_rows = list(results or [])

    copied_images = _copy_rendered_images(rendered_dir, run_dir)
    manifest = {
        "schema_version": SCHEMA_VERSION,
        "run_id": run_id,
        "kind": kind,
        "created_at": created_at,
        "status": status,
        "cli_version": __version__,
        "command": _command_line(argv),
        "argv": argv,
        "args": dict(args or {}),
        "algo": algo,
        "seed": seed,
        "duration_ms": duration,
        "duration": duration,
        "images": images,
        "dataset": compact_dataset,
        "metrics": metrics_payload,
        "result": result_payload,
        "files": {
            "manifest": "manifest.json",
            "report": "report.json",
            "command": "command.txt",
            "images": copied_images or None,
        },
    }
    report = {
        "schema_version": SCHEMA_VERSION,
        "run_id": run_id,
        "kind": kind,
        "created_at": created_at,
        "status": status,
        "cli_version": __version__,
        "algo": algo,
        "seed": seed,
        "duration_ms": duration,
        "duration": duration,
        "args": dict(args or {}),
        "images": images,
        "dataset": compact_dataset,
        "metrics": metrics_payload,
        "result": {**result_payload, "results": result_rows},
        "results": result_rows,
    }

    atomic_write_json(run_dir / "manifest.json", manifest)
    atomic_write_json(run_dir / "report.json", report)
    _atomic_write_text(run_dir / "command.txt", _command_line(argv) + "\n")
    return {"run_id": run_id, "run_dir": str(run_dir)}
