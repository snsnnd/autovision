"""Runtime paths and configuration decoupled from bin_win64."""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
if getattr(sys, "frozen", False):
    HARNESS_ROOT = Path(sys.executable).resolve().parent
    ASSET_ROOT = Path(getattr(sys, "_MEIPASS", HARNESS_ROOT)).resolve()
else:
    HARNESS_ROOT = _REPO_ROOT
    ASSET_ROOT = _REPO_ROOT
DEFAULT_BIN_DIR = Path(r"D:\vision_work\bin_win64")


@dataclass(frozen=True)
class RuntimeConfig:
    """Resolved locations for MVPlatform binaries, projects, and harness state."""

    bin_dir: Path
    project_dir: Path
    state_dir: Path
    com_dll_dir: Path
    log_dir: Path
    exe_path: Path
    cfg_path: Path
    user_def_desc: Path
    backup_dir: Path
    evidence_dir: Path
    jobs_dir: Path

    @classmethod
    def load(
        cls,
        *,
        bin_dir: str | Path | None = None,
        project_dir: str | Path | None = None,
        state_dir: str | Path | None = None,
    ) -> "RuntimeConfig":
        file_cfg = _read_config_file(HARNESS_ROOT / "harness.json")
        resolved_bin = Path(
            bin_dir
            or os.environ.get("VISION_BIN_DIR")
            or file_cfg.get("bin_dir")
            or DEFAULT_BIN_DIR
        ).resolve()
        resolved_proj = Path(
            project_dir
            or os.environ.get("VISION_PROJECT_DIR")
            or file_cfg.get("project_dir")
            or (resolved_bin / "Project")
        ).resolve()
        resolved_state = Path(
            state_dir
            or os.environ.get("VISION_STATE_DIR")
            or file_cfg.get("state_dir")
            or (HARNESS_ROOT / ".state")
        ).resolve()
        return cls(
            bin_dir=resolved_bin,
            project_dir=resolved_proj,
            state_dir=resolved_state,
            com_dll_dir=resolved_bin / "Com_dll",
            log_dir=resolved_bin / "log",
            exe_path=resolved_bin / "MVPlatform.exe",
            cfg_path=resolved_bin / "MVPlatform.cfg",
            user_def_desc=resolved_bin / "Com_dll" / "user_def_com.desc",
            backup_dir=resolved_state / "backups",
            evidence_dir=resolved_state / "evidence",
            jobs_dir=resolved_state / "jobs",
        )

    def resolve_project_file(self, name_or_path: str | Path) -> Path:
        """Resolve a project name or explicit ``.xml`` file path without guessing."""
        raw = str(name_or_path).strip()
        if not raw:
            from .errors import UsageError

            raise UsageError("工程名不能为空")
        candidate = Path(raw)
        if candidate.is_absolute() or any(sep in raw for sep in ("/", "\\")):
            if candidate.suffix.lower() != ".xml":
                candidate = candidate.with_suffix(".xml")
            return candidate.resolve()
        stem = candidate.stem if candidate.suffix.lower() == ".xml" else raw
        return (self.project_dir / f"{stem}.xml").resolve()

    def resolve_template_project_file(self, name_or_path: str | Path) -> Path:
        """Resolve a donor/template project XML, falling back to ``<bin_dir>/Project`` when isolated."""
        primary = self.resolve_project_file(name_or_path)
        if primary.is_file():
            return primary
        raw = str(name_or_path).strip()
        if raw and not Path(raw).is_absolute() and not any(sep in raw for sep in ("/", "\\")):
            stem = Path(raw).stem if Path(raw).suffix.lower() == ".xml" else raw
            fallback = (self.bin_dir / "Project" / f"{stem}.xml").resolve()
            if fallback.is_file():
                return fallback
        return primary


def _read_config_file(path: Path) -> dict[str, str]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}
