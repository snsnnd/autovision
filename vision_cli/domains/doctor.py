"""Environment diagnostics command."""

from __future__ import annotations

from typing import Any

from ..config import RuntimeConfig
from ..envelope import CommandResult
from .. import xml_store as xs


def doctor(cfg: RuntimeConfig) -> CommandResult:
    checks: list[dict[str, Any]] = []

    def add(name: str, ok: bool, detail: str, required: bool = True) -> None:
        checks.append({"name": name, "ok": bool(ok), "required": required, "detail": detail})

    add("bin_dir", cfg.bin_dir.is_dir(), str(cfg.bin_dir))
    add("mvplatform_exe", cfg.exe_path.is_file(), str(cfg.exe_path))
    add("mvplatform_cfg", cfg.cfg_path.is_file(), str(cfg.cfg_path), required=False)
    add("project_dir", cfg.project_dir.is_dir(), str(cfg.project_dir))
    add("com_dll_dir", cfg.com_dll_dir.is_dir(), str(cfg.com_dll_dir))
    add("log_dir", cfg.log_dir.is_dir(), str(cfg.log_dir), required=False)
    holders = xs.holder_names()
    add("no_holders", not holders, ", ".join(holders) if holders else "none", required=False)

    ok = all(item["ok"] for item in checks if item["required"])
    lines = ["环境自检: " + ("通过" if ok else "失败")]
    for item in checks:
        tag = "OK  " if item["ok"] else ("FAIL" if item["required"] else "WARN")
        lines.append(f"  {tag} {item['name']}: {item['detail']}")
    return CommandResult(
        data={"ok": ok, "checks": checks, "state_dir": str(cfg.state_dir)},
        text="\n".join(lines),
        returncode=0 if ok else 4,
        phase="validation" if not ok else "ok",
    )
