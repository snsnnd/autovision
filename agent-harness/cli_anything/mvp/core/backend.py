"""Safe subprocess bridge to the existing VisionCLI command line.

The adapter deliberately calls ``python -m mvpcli`` instead of importing or
reimplementing project-editing code. This keeps the existing backup, holder,
encoding, VerifyFileLen, and --apply safety boundaries authoritative.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Iterable, Optional


class VisionCLIError(RuntimeError):
    """Raised when the adapter cannot locate or invoke VisionCLI."""


READ_ONLY_COMMANDS = {
    ("status",),
    ("mvp", "state"),
    ("mvp", "cat", "list"),
    ("mvp", "cat", "show"),
    ("mvp", "cat", "live"),
    ("mvp", "resources"),
    ("project", "list"),
    ("project", "validate"),
}


APPLY_COMMANDS = {
    ("project", "new"),
    ("mvp", "comp", "add"),
    ("mvp", "comp", "set"),
    ("mvp", "tool", "add"),
    ("mvp", "route", "set"),
}


def _is_mvp_root(path: Path) -> bool:
    return (path / "mvpcli" / "__main__.py").is_file() and (path / "mvpcli" / "cli.py").is_file()


def resolve_root(explicit: Optional[Path] = None) -> Path:
    """Resolve the VisionCLI source root without relying on the CWD."""
    candidates = []
    if explicit:
        candidates.append(Path(explicit))
    for name in ("VISIONCLI_ROOT", "MVPCLI_ROOT"):
        value = os.environ.get(name)
        if value:
            candidates.append(Path(value))
    here = Path(__file__).resolve()
    candidates.extend(here.parents)
    candidates.append(Path.cwd())
    for candidate in candidates:
        candidate = candidate.expanduser().resolve()
        if _is_mvp_root(candidate):
            return candidate
    raise VisionCLIError(
        "找不到 VisionCLI 根目录；请设置 VISIONCLI_ROOT，或把适配器放在 "
        "VisionCLI/agent-harness 下"
    )


def _decode_output(value) -> str:
    """Decode subprocess bytes without losing Chinese diagnostics.

    The Windows host can emit UTF-8 when ``PYTHONIOENCODING`` is honored, but
    older launchers may still use the active GBK code page. Decode strictly and
    choose the first lossless codec instead of accepting replacement characters.
    """
    if isinstance(value, str):
        return value
    if value is None:
        return ""
    raw = bytes(value)
    for encoding in ("utf-8", "gbk", "cp936"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _json_value(stdout: str):
    text = stdout.strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return None


def _envelope(args: Iterable[str], returncode: int, stdout: str, stderr: str, root: Path) -> dict:
    parsed = _json_value(stdout)
    return {
        "ok": returncode == 0,
        "returncode": returncode,
        "command": ["mvpcli", *list(args)],
        "visioncli_root": str(root),
        "result": parsed,
        "stdout": "" if parsed is not None else stdout,
        "stderr": stderr,
    }


def run(
    args: Iterable[str],
    root: Optional[Path] = None,
    timeout: float = 30.0,
    json_output: bool = True,
) -> dict:
    """Run an existing mvpcli command and return a stable adapter envelope.

    Read-only calls request VisionCLI's JSON output. Mutation commands use their
    normal text output because not every write command accepts ``--json``; the
    envelope still preserves that output for diagnostics.
    """
    root = resolve_root(root)
    argv = [str(x) for x in args]
    command_args = [*argv, "--json"] if json_output else list(argv)
    env = os.environ.copy()
    # mvpcli emits UTF-8 JSON; this also avoids the Windows console code page
    # changing Chinese component names before the adapter parses them.
    env["PYTHONIOENCODING"] = "utf-8"
    env.setdefault("PYTHONUTF8", "1")
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "mvpcli", *command_args],
            cwd=str(root),
            env=env,
            capture_output=True,
            text=False,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        return {
            "ok": False,
            "returncode": 5,
            "command": ["mvpcli", *command_args],
            "visioncli_root": str(root),
            "result": None,
            "stdout": _decode_output(exc.stdout),
            "stderr": "VisionCLI 命令超时（%.1f 秒）" % timeout,
        }
    except OSError as exc:
        raise VisionCLIError("无法启动 VisionCLI: %s" % exc) from exc
    return _envelope(command_args, proc.returncode,
                     _decode_output(proc.stdout), _decode_output(proc.stderr), root)


def run_readonly(args: Iterable[str], root: Optional[Path] = None, timeout: float = 30.0) -> dict:
    """Run only the adapter's first-phase, side-effect-free command set."""
    argv = tuple(str(x) for x in args)
    if not any(argv[:len(command)] == command for command in READ_ONLY_COMMANDS):
        raise VisionCLIError("第一阶段适配器只允许只读命令: %s" % " ".join(argv))
    if "--apply" in argv:
        raise VisionCLIError("只读适配器拒绝 --apply")
    return run(argv, root=root, timeout=timeout)


def run_apply(args: Iterable[str], root: Optional[Path] = None, timeout: float = 120.0) -> dict:
    """Run one compiled, allowlisted mutation with VisionCLI's ``--apply`` gate."""
    argv = tuple(str(x) for x in args)
    if not any(argv[:len(command)] == command for command in APPLY_COMMANDS):
        raise VisionCLIError("适配器不允许该写操作: %s" % " ".join(argv))
    if "--apply" in argv:
        raise VisionCLIError("计划编译器负责添加 --apply，计划参数不能自行注入")
    return run([*argv, "--apply"], root=root, timeout=timeout, json_output=False)
