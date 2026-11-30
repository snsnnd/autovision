"""Verifiable task-level evidence packages with SHA-256 manifests."""

from __future__ import annotations

import hashlib
import json
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping


class EvidencePackageWriter:
    schema_version = 1

    def write(
        self,
        package_dir: str | Path,
        report: Mapping[str, Any],
        *,
        artifacts: Iterable[str | Path] = (),
        extra: Mapping[str, Any] | None = None,
    ) -> Path:
        dest = Path(package_dir).resolve()
        if dest.exists():
            raise FileExistsError(f"evidence directory already exists: {dest}")

        sources = [Path(p) for p in artifacts]
        seen_names: set[str] = set()
        for src in sources:
            if not src.is_file():
                raise FileNotFoundError(f"artifact not found: {src}")
            if src.name in seen_names:
                raise ValueError(f"duplicate artifact filename: {src.name}")
            seen_names.add(src.name)

        dest.mkdir(parents=True)
        art_dir = dest / "artifacts"
        art_dir.mkdir()

        copied = []
        for src in sources:
            dst = art_dir / src.name
            shutil.copy2(src, dst)
            copied.append({"path": f"artifacts/{src.name}", "source": str(src)})

        self._write_json(dest / "report.json", report)
        if extra is not None:
            self._write_json(dest / "extra.json", extra)
        self._write_json(
            dest / "summary.json",
            {
                "schema_version": self.schema_version,
                "created_at": datetime.now(timezone.utc).isoformat(),
                "ok": bool(report.get("ok")),
                "artifacts": copied,
            },
        )
        manifest = {
            "schema_version": self.schema_version,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "files": self._manifest_files(dest),
        }
        self._write_json(dest / "manifest.json", manifest)
        return dest

    @staticmethod
    def verify(package_dir: str | Path) -> dict[str, Any]:
        root = Path(package_dir).resolve()
        manifest_path = root / "manifest.json"
        if not manifest_path.is_file():
            return {"valid": False, "errors": ["manifest.json missing"], "checked_files": 0}
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        errors: list[str] = []
        checked = 0
        for item in manifest.get("files", []):
            rel = Path(item["path"])
            if rel.is_absolute() or ".." in rel.parts:
                errors.append(f"illegal path: {rel}")
                continue
            target = root / rel
            checked += 1
            if not target.is_file():
                errors.append(f"missing file: {rel}")
                continue
            if target.stat().st_size != item["size"]:
                errors.append(f"size mismatch: {rel}")
            if hashlib.sha256(target.read_bytes()).hexdigest() != item["sha256"]:
                errors.append(f"sha256 mismatch: {rel}")
        return {"valid": not errors, "errors": errors, "checked_files": checked}

    @staticmethod
    def _write_json(path: Path, payload: Mapping[str, Any]) -> None:
        path.write_text(json.dumps(dict(payload), ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")

    @staticmethod
    def _manifest_files(root: Path) -> list[dict[str, Any]]:
        out = []
        for path in sorted(p for p in root.rglob("*") if p.is_file() and p.name != "manifest.json"):
            out.append({
                "path": str(path.relative_to(root)).replace("\\", "/"),
                "size": path.stat().st_size,
                "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            })
        return out
