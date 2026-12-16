"""Offline TCC C-script inspection and MVPScriptTest compilation/validation commands."""

from __future__ import annotations

import ctypes
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Sequence

from .. import xml_store as xs
from ..config import RuntimeConfig
from ..envelope import CommandResult, read_stdin_text
from ..errors import CliError, RuntimeFailure, UsageError, ValidationError
from ..shm_bundle import DEFAULT_SLOT_BYTES, DEFAULT_SLOT_COUNT, RING_MAGIC, RING_VERSION, SLOT_MAGIC, normalize_shm_name
from ..script_ui import (
    ParamSpec,
    _TYPE_MAP,
    bind_tool_to_main_ui,
    check_user_def_com_desc,
    emit_tool_ui,
    inspect_ui_param_consistency,
    parse_params_json,
    render_c_scaffold,
)

_SKIP_PROJECT_PROPS = {"用户注释", "区域位置", "组件源代码文件"}
_WIN_CMD_LIMIT = 30000
_CALLBACK_RE = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*:\s*(YES|NO)\s*$")
_PROC_RET_RE = re.compile(r"returned:\s*(true|false)\b", re.IGNORECASE)
_WARN_RE = re.compile(r"^\[WARN\]\s*(.+)$")


def _detect_encoding(raw: bytes) -> str:
    if raw.startswith(b"\xef\xbb\xbf"):
        return "utf-8-sig"
    try:
        raw.decode("utf-8")
        return "utf-8"
    except UnicodeDecodeError:
        pass
    try:
        raw.decode("gbk")
        return "gbk"
    except UnicodeDecodeError:
        return "latin-1"


def _decode_bytes(raw: bytes) -> tuple[str, str]:
    cleaned = raw.rstrip(b"\x00")
    enc = _detect_encoding(cleaned)
    return cleaned.decode(enc, errors="replace").rstrip("\x00"), enc


def _decode_mixed_lines(raw: bytes) -> list[str]:
    """Decode MVPScriptTest stdout/stderr safely line-by-line (handles mixed UTF-8/GBK lines)."""
    lines: list[str] = []
    for chunk in raw.splitlines():
        try:
            lines.append(chunk.decode("utf-8"))
        except UnicodeDecodeError:
            try:
                lines.append(chunk.decode("gbk"))
            except UnicodeDecodeError:
                lines.append(chunk.decode("utf-8", errors="replace"))
    return lines


def _resolve_script_path(cfg: RuntimeConfig, script: str, *, project: str | None = None) -> Path:
    raw = script.strip()
    if not raw:
        raise UsageError("脚本路径或文件名不能为空")
    cand = Path(raw)
    candidates: list[Path] = []
    if cand.is_file():
        candidates.append(cand.resolve())
    if project:
        proj_stem = Path(project).stem if project.endswith(".xml") else project
        candidates.append((cfg.project_dir / proj_stem / raw).resolve())
        candidates.append((cfg.bin_dir / "Project" / proj_stem / raw).resolve())
    candidates.extend(
        [
            (cfg.bin_dir / raw).resolve(),
            (cfg.com_dll_dir / raw).resolve(),
        ]
    )
    for item in candidates:
        if item.is_file():
            return item
    raise UsageError(f"脚本文件不存在: {script}")


def _collect_project_attrs(cfg: RuntimeConfig, project: str, script_path: Path) -> tuple[dict[str, str], str | None]:
    """Collect component scalar properties referenced by the script owner in a project XML."""
    proj_file = cfg.resolve_project_file(project)
    comps = xs.top_component_map(xs.read_text(proj_file))
    owner_name: str | None = None
    owner_blk: str | None = None
    target_name = script_path.name.casefold()
    for name, blk in comps.items():
        own = xs.own_text(blk)
        src = (xs.get_prop(own, "组件源代码文件") or "").strip()
        if src and Path(src).name.casefold() == target_name:
            owner_name, owner_blk = name, blk
            break
    if owner_name is None or owner_blk is None:
        # Unbound script pre-test: gather fallback script component attrs instead of failing
        script_made: set[str] = set()
        for fname in ("C语言脚本对象", "C语言脚本组件"):
            if fname in comps:
                script_made.update(xs.get_list(xs.own_text(comps[fname]), "创建的组件"))
        for name, blk in comps.items():
            own = xs.own_text(blk)
            if name in script_made or "<组件源代码文件" in own or name.startswith(("C语言脚本对象-", "C语言脚本组件-")):
                owner_name, owner_blk = name, blk
                break
        if owner_name is None:
            return {}, None

    pairs: dict[str, str] = {}
    visited: set[str] = set()

    def _collect_block(comp_name: str, block: str) -> None:
        if comp_name in visited:
            return
        visited.add(comp_name)
        own = xs.own_text(block)
        for prop_name, val in xs.props_of(own):
            if prop_name in _SKIP_PROJECT_PROPS:
                continue
            one_line = " ".join(val.splitlines()).strip()
            pairs[f"{comp_name}.{prop_name}"] = one_line

    _collect_block(owner_name, owner_blk)
    owner_own = xs.own_text(owner_blk)
    ref_comps: list[str] = list(xs.get_list(owner_own, "工具列表"))
    for ref_key in ("源斑点组件", "源组件"):
        val = (xs.get_prop(owner_own, ref_key) or "").strip()
        if val:
            ref_comps.append(val)
    for src_attr in re.findall(r"<LinkAttr>([^<]+)</LinkAttr>", owner_own):
        if "." in src_attr:
            ref_comps.append(src_attr.split(".", 1)[0].strip())

    for cname in ref_comps:
        if cname in comps:
            _collect_block(cname, comps[cname])
    return pairs, owner_name


def _align_console_cp() -> int | None:
    if sys.platform != "win32":
        return None
    try:
        k32 = ctypes.windll.kernel32
        acp = int(k32.GetACP())
        old = int(k32.GetConsoleCP())
        if old and old != acp and k32.SetConsoleCP(acp):
            return old
    except Exception:
        pass
    return None


def _restore_console_cp(old_cp: int | None) -> None:
    if old_cp is None or sys.platform != "win32":
        return
    try:
        ctypes.windll.kernel32.SetConsoleCP(old_cp)
    except Exception:
        pass


def _parse_mvpscripttest_output(lines: list[str]) -> dict[str, Any]:
    compile_ok = False
    relocate_ok = False
    callbacks: dict[str, bool] = {}
    warnings: list[str] = []
    errors: list[str] = []
    attrs_after_init: dict[str, dict[str, str]] = {"own": {}, "ext": {}}
    on_image_proc_passed: bool | None = None

    section = ""
    for line in lines:
        s = line.strip()
        if s == "[Step 1] Compilation OK":
            compile_ok = True
        elif s == "[Step 2] Relocation OK":
            relocate_ok = True
        elif s.startswith("[Callbacks found]"):
            section = "callbacks"
            continue
        elif s.startswith("[Attribute store after init]"):
            section = "attrs"
            continue
        elif s.startswith("[Step ") or s.startswith("==="):
            section = ""

        if section == "callbacks":
            m = _CALLBACK_RE.match(line)
            if m:
                callbacks[m.group(1)] = m.group(2) == "YES"
        elif section == "attrs":
            m = re.match(r'^\s*\[(own|ext)\]\s+"([^"]+)"\s*=\s*"(.*)"\s*$', line)
            if m:
                attrs_after_init[m.group(1)][m.group(2)] = m.group(3)

        wm = _WARN_RE.match(s)
        if wm:
            warnings.append(wm.group(1))
        if "[ERROR]" in s or "error:" in s.lower() or "Compilation FAILED" in s:
            errors.append(s)

        pm = _PROC_RET_RE.search(s)
        if pm:
            on_image_proc_passed = pm.group(1).lower() == "true"

    return {
        "compile_ok": compile_ok,
        "relocate_ok": relocate_ok,
        "callbacks": callbacks,
        "on_image_proc_passed": on_image_proc_passed,
        "warnings": warnings,
        "errors": errors,
        "attributes_after_init": attrs_after_init,
    }


def script_list(
    cfg: RuntimeConfig, *, project: str | None = None, compact: bool = False
) -> CommandResult:
    """List C scripts under Com_dll/ and Project/*/."""
    com_scripts: list[dict[str, Any]] = []
    if cfg.com_dll_dir.is_dir():
        for p in sorted(cfg.com_dll_dir.glob("*.c")):
            raw = p.read_bytes()
            text, enc = _decode_bytes(raw)
            com_scripts.append(
                {
                    "name": p.name,
                    "path": str(p),
                    "scope": "com_dll",
                    "encoding": enc,
                    "bytes": len(raw),
                    "lines": len(text.splitlines()),
                }
            )

    proj_scripts: list[dict[str, Any]] = []
    if cfg.project_dir.is_dir():
        proj_dirs = (
            [cfg.project_dir / (Path(project).stem if project.endswith(".xml") else project)]
            if project
            else [d for d in sorted(cfg.project_dir.iterdir()) if d.is_dir()]
        )
        for pdir in proj_dirs:
            if not pdir.is_dir():
                continue
            for p in sorted(pdir.glob("*.c")):
                raw = p.read_bytes()
                text, enc = _decode_bytes(raw)
                proj_scripts.append(
                    {
                        "name": p.name,
                        "project": pdir.name,
                        "path": str(p),
                        "scope": "project",
                        "encoding": enc,
                        "bytes": len(raw),
                        "lines": len(text.splitlines()),
                    }
                )

    all_scripts = proj_scripts + com_scripts
    text_lines = [
        f"{item.get('project', 'Com_dll')}/{item['name']} ({item['encoding']}, {item['lines']}L)"
        for item in all_scripts
    ]
    if compact:
        compact_scripts = [
            {
                "name": item["name"],
                "scope": item["scope"],
                **({"project": item["project"]} if "project" in item else {}),
                "encoding": item["encoding"],
                "lines": item["lines"],
            }
            for item in all_scripts
        ]
        return CommandResult(
            data={
                "compact": True,
                "scripts": compact_scripts,
                "count": len(compact_scripts),
                "project_count": len(proj_scripts),
                "com_dll_count": len(com_scripts),
            },
            text="\n".join(text_lines) if text_lines else "(未发现 .c 脚本)",
        )
    return CommandResult(
        data={
            "scripts": all_scripts,
            "project_scripts": proj_scripts,
            "com_dll_scripts": com_scripts,
            "count": len(all_scripts),
        },
        text="\n".join(text_lines) if text_lines else "(未发现 .c 脚本)",
    )


def script_read(
    cfg: RuntimeConfig,
    script: str,
    *,
    project: str | None = None,
    tail: int = 0,
    head: int = 0,
    line_range: str | None = None,
) -> CommandResult:
    """Read a C script file cleanly across GBK / UTF-8 encodings (supports --head/--tail/--range)."""
    if sum(1 for active in (tail > 0, head > 0, bool(line_range)) if active) > 1:
        raise UsageError("--head、--tail 与 --range 不能同时指定")

    path = _resolve_script_path(cfg, script, project=project)
    raw = path.read_bytes()
    text, enc = _decode_bytes(raw)
    lines = text.splitlines()
    total = len(lines)
    start_idx = 0
    end_idx = total

    if line_range:
        m = re.fullmatch(r"\s*(\d+)\s*:\s*(\d+)\s*", line_range)
        if not m:
            raise UsageError(f"--range 格式应为 START:END（1-based 闭区间），收到: {line_range}")
        s_num, e_num = int(m.group(1)), int(m.group(2))
        if s_num < 1 or e_num < s_num:
            raise UsageError(f"非法行号区间 {line_range}（要求 1 <= start <= end）")
        start_idx = min(s_num - 1, total)
        end_idx = min(e_num, total)
    elif head > 0:
        end_idx = min(head, total)
    elif tail > 0:
        start_idx = max(0, total - tail)

    shown = lines[start_idx:end_idx]
    return CommandResult(
        data={
            "path": str(path),
            "encoding": enc,
            "bytes": len(raw),
            "total_lines": total,
            "line_start": (start_idx + 1) if shown else 0,
            "line_end": (start_idx + len(shown)) if shown else 0,
            "truncated": len(shown) < total,
            "lines": shown,
        },
        text="\n".join(shown),
    )


def _patch_main_defaults_for_test(
    script_path: Path,
    attr_args: list[str],
    tmp_dir: Path,
) -> tuple[Path, list[str]]:
    """Patch unconditional SET_ATTR_* defaults inside main() on an isolated temp copy so --attr overrides take effect."""
    if not attr_args or not script_path.is_file():
        return script_path, []
    overrides: dict[str, str] = {}
    for pair in attr_args:
        if "=" in pair:
            k, v = pair.split("=", 1)
            if k:
                overrides[k] = v
    if not overrides:
        return script_path, []

    raw_bytes = script_path.read_bytes()
    src_text, src_enc = _decode_bytes(raw_bytes)
    main_m = re.search(r"\bvoid\s+main\s*\([^)]*\)\s*\{", src_text)
    if not main_m:
        return script_path, []

    # Find matching closing brace of main() respecting strings and comments cleanly.
    i = main_m.end()
    depth = 1
    n = len(src_text)
    in_str = False
    in_line_cmt = False
    in_blk_cmt = False
    while i < n and depth > 0:
        ch = src_text[i]
        nxt = src_text[i + 1] if i + 1 < n else ""
        if in_line_cmt:
            if ch == "\n":
                in_line_cmt = False
        elif in_blk_cmt:
            if ch == "*" and nxt == "/":
                in_blk_cmt = False
                i += 1
        elif in_str:
            if ch == "\\":
                i += 1
            elif ch == '"':
                in_str = False
        else:
            if ch == "/" and nxt == "/":
                in_line_cmt = True
                i += 1
            elif ch == "/" and nxt == "*":
                in_blk_cmt = True
                i += 1
            elif ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    break
        i += 1

    main_start = main_m.start()
    main_end = min(i + 1, n)
    main_body = src_text[main_start:main_end]
    patched_keys: list[str] = []

    def _repl_set(m: re.Match[str]) -> str:
        kind, attr_name, _orig = m.group(1), m.group(2), m.group(3)
        if attr_name not in overrides:
            return m.group(0)
        val = overrides[attr_name]
        if attr_name not in patched_keys:
            patched_keys.append(attr_name)
        escaped_name = attr_name.replace('"', '\\"')
        if kind == "INT":
            try:
                num = int(float(val))
            except ValueError:
                return f'SET_ATTR_VAL("{escaped_name}", "{_c_escape_local(val)}")'
            return f'SET_ATTR_INT("{escaped_name}", {num})'
        if kind == "FLOAT":
            try:
                fnum = float(val)
            except ValueError:
                return f'SET_ATTR_VAL("{escaped_name}", "{_c_escape_local(val)}")'
            return f'SET_ATTR_FLOAT("{escaped_name}", {fnum:.6g})'
        if kind == "BOOL":
            b = "true" if val.strip().lower() not in ("0", "false", "no", "off", "") else "false"
            return f'SET_ATTR_BOOL("{escaped_name}", {b})'
        return f'SET_ATTR_VAL("{escaped_name}", "{_c_escape_local(val)}")'

    def _c_escape_local(s: str) -> str:
        return s.replace("\\", "\\\\").replace('"', '\\"').replace("\r", "\\r").replace("\n", "\\n")

    new_main = re.sub(
        r'SET_ATTR_(INT|FLOAT|BOOL|VAL)\s*\(\s*"([^"]+)"\s*,\s*((?:"(?:\\.|[^"])*"|[^();])+)\s*\)',
        _repl_set,
        main_body,
    )
    if not patched_keys:
        return script_path, []

    patched_text = src_text[:main_start] + new_main + src_text[main_end:]
    write_enc = src_enc if src_enc in ("gbk", "utf-8", "utf-8-sig") else "gbk"
    out_file = tmp_dir / script_path.name
    try:
        out_file.write_bytes(patched_text.encode(write_enc))
    except UnicodeEncodeError:
        out_file.write_bytes(patched_text.encode("gbk", errors="replace"))
    return out_file, patched_keys


def _run_mvpscripttest(
    cfg: RuntimeConfig,
    exe: Path,
    script_path: Path,
    attr_args: list[str],
    *,
    timeout: float,
) -> tuple[int, list[str], dict[str, Any]]:
    with tempfile.TemporaryDirectory() as run_tmp:
        run_script, patched_keys = _patch_main_defaults_for_test(script_path, attr_args, Path(run_tmp))
        cmd = [str(exe), str(run_script)]
        for item in attr_args:
            cmd.extend(["--attr", item])

        old_cp = _align_console_cp()
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(cfg.bin_dir),
                capture_output=True,
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeFailure(
                f"MVPScriptTest 执行超时（{timeout}s）",
                phase="timeout",
                details={"script": str(script_path), "exe": str(exe), "timeout": timeout},
            ) from exc
        finally:
            _restore_console_cp(old_cp)

        stdout_lines = _decode_mixed_lines(proc.stdout or b"")
        stderr_lines = _decode_mixed_lines(proc.stderr or b"")
        all_lines = stdout_lines + stderr_lines
        parsed = _parse_mvpscripttest_output(all_lines)
        if patched_keys:
            parsed["overridden_main_defaults"] = patched_keys
        return proc.returncode, all_lines, parsed


def extract_c_script_attrs(script_path: Path) -> list[dict[str, Any]]:
    """Statically parse ADD_ATTR* and initial SET_ATTR_* defaults from a .c script."""
    if not script_path.is_file():
        return []
    text, _enc = _decode_bytes(script_path.read_bytes())
    # Restrict parsing to main(...) body when present so runtime SET_ATTR_* outputs don't overwrite init defaults.
    main_match = re.search(r"\bvoid\s+main\s*\([^)]*\)\s*\{", text)
    scan_text = text[main_match.start() :] if main_match else text
    next_cb = re.search(r"\nbool\s+On[A-Za-z0-9_]+\s*\(", scan_text)
    if next_cb:
        scan_text = scan_text[: next_cb.start()]

    attrs: list[dict[str, Any]] = []
    by_name: dict[str, dict[str, Any]] = {}

    for m in re.finditer(
        r'ADD_ATTR(?:_IN_GROUP)?\s*\(\s*"([^"]+)"\s*,\s*([A-Za-z0-9_]+)(?:\s*,\s*"([^"]*)")?\s*\)',
        scan_text,
    ):
        name, atype, grp = m.group(1), m.group(2), m.group(3) or ""
        if name not in by_name:
            entry: dict[str, Any] = {"name": name, "type": atype, "group": grp, "default": None, "readonly": False}
            by_name[name] = entry
            attrs.append(entry)

    for m in re.finditer(r'SET_ATTR_PROP\s*\(\s*"([^"]+)"\s*,\s*([^)]+)\)', scan_text):
        entry = by_name.get(m.group(1))
        if entry is not None and "ATTR_PROP_READONLY" in m.group(2):
            entry["readonly"] = True

    for m in re.finditer(
        r'SET_ATTR_(?:VAL|INT|FLOAT|BOOL)\s*\(\s*"([^"]+)"\s*,\s*("[^"]*"|[^)]+)\s*\)',
        scan_text,
    ):
        entry = by_name.get(m.group(1))
        if entry is not None and entry["default"] is None:
            raw_val = m.group(2).strip()
            if len(raw_val) >= 2 and raw_val[0] == '"' and raw_val[-1] == '"':
                raw_val = raw_val[1:-1]
            entry["default"] = raw_val
    return attrs


def script_test(
    cfg: RuntimeConfig,
    script: str,
    *,
    project: str | None = None,
    attrs: list[str] | None = None,
    timeout: float = 15.0,
    compact: bool = False,
) -> CommandResult:
    """Compile and mock-run a C script using MVPScriptTest.exe from cfg.bin_dir."""
    if timeout <= 0:
        raise UsageError("timeout 必须大于 0")
    exe = cfg.bin_dir / "MVPScriptTest.exe"
    if not exe.is_file():
        raise UsageError(f"未找到离线脚本测试工具: {exe}")

    script_path = _resolve_script_path(cfg, script, project=project)
    merged: dict[str, str] = {}
    owner_name: str | None = None
    project_attr_count = 0
    if project:
        merged, owner_name = _collect_project_attrs(cfg, project, script_path)
        project_attr_count = len(merged)

    for raw_pair in attrs or []:
        if "=" not in raw_pair:
            raise UsageError(f"--attr 格式应为 键=值，收到: {raw_pair}")
        k, v = raw_pair.split("=", 1)
        if not k.strip():
            raise UsageError(f"--attr 属性名不能为空: {raw_pair}")
        merged[k] = v

    attr_args = [f"{k}={v}" for k, v in merged.items()]
    arg_budget = sum(len(x) + 8 for x in attr_args)
    if arg_budget > _WIN_CMD_LIMIT:
        raise UsageError(f"预置 --attr 总长度过大（{arg_budget} 字符 > {_WIN_CMD_LIMIT}），请改用显式 --attr")

    rc, all_lines, parsed = _run_mvpscripttest(cfg, exe, script_path, attr_args, timeout=timeout)
    mvp_logs = [ln for ln in all_lines if ln.lstrip().startswith("[MVP]")]
    ok_exec = rc == 0 and parsed["compile_ok"] and parsed["relocate_ok"]

    data: dict[str, Any] = {
        "script": str(script_path),
        "exe": str(exe),
        "cwd": str(cfg.bin_dir),
        "project": (Path(project).stem if project else None),
        "owner_component": owner_name,
        "project_attr_count": project_attr_count,
        "explicit_attr_count": len(attrs or []),
        "exit_code": rc,
        **parsed,
        "mvp_logs": mvp_logs,
    }
    if not compact or not ok_exec:
        data["output_lines"] = all_lines
    else:
        data.pop("attributes_after_init", None)

    text_out = (
        f"compile_ok={parsed['compile_ok']} relocate_ok={parsed['relocate_ok']} "
        f"on_image_proc={parsed['on_image_proc_passed']} warnings={len(parsed['warnings'])}"
        + (("\n" + "\n".join(mvp_logs)) if mvp_logs else "")
        if compact and ok_exec
        else "\n".join(all_lines)
    )
    if not ok_exec:
        err_msg = (
            parsed["errors"][0]
            if parsed["errors"]
            else f"MVPScriptTest 编译或执行失败 (exit_code={rc})"
        )
        return CommandResult(
            data=data,
            text=text_out or err_msg,
            returncode=(rc if rc != 0 else 1),
            phase="runtime",
            error=err_msg,
        )
    return CommandResult(data=data, text=text_out)


def script_write(
    cfg: RuntimeConfig,
    project: str,
    filename: str,
    *,
    content: str | None = None,
    from_file: str | None = None,
    from_stdin: bool = False,
    encoding: str = "gbk",
    verify: bool = True,
    attrs: list[str] | None = None,
    timeout: float = 15.0,
    apply: bool = False,
    live: bool = False,
    live_comp: str | None = None,
    live_expect: list[str] | None = None,
    live_timeout: float = 10.0,
) -> CommandResult:
    """Safely write a C script inside Project/<project>/ with GBK encoding, backup, and pre-write compile check.

    ``--live`` additionally writes through the running native kernel and re-sets
    ``组件源代码文件`` (the vendor reload/compile trigger). It never reports a
    frame-level runtime effect; that requires a follow-up snap/sample.
    """
    modes = sum([content is not None, bool(from_file), bool(from_stdin)])
    if modes == 0:
        raise UsageError("必须提供 --content、--from-file 或 --from-stdin（或 --from-file -）")
    if modes > 1:
        raise UsageError("--content、--from-file、--from-stdin 不能同时传入")

    enc_norm = encoding.strip().lower()
    if enc_norm not in ("gbk", "utf-8", "utf-8-sig"):
        raise UsageError(f"不支持的脚本编码: {encoding}（可选 gbk / utf-8 / utf-8-sig）")

    fname = filename.strip()
    if not fname or "/" in fname or "\\" in fname or fname in (".", ".."):
        raise UsageError(f"非法脚本文件名（仅允许单层文件名）: {filename!r}")
    if Path(fname).suffix.lower() not in (".c", ".h"):
        raise UsageError(f"仅允许写入 .c 或 .h 脚本文件，收到: {fname}")

    proj_file = cfg.resolve_project_file(project)
    if not proj_file.is_file():
        raise UsageError(f"目标工程不存在（请先用 project new 创建）: {proj_file}")
    proj_dir = (cfg.project_dir / proj_file.stem).resolve()
    target_path = (proj_dir / fname).resolve()
    if target_path.parent != proj_dir:
        raise UsageError(f"目标脚本路径越出工程子目录作用域: {target_path}")

    if from_stdin or from_file == "-":
        source_text = read_stdin_text("C 脚本源码")
    elif from_file:
        src_p = Path(from_file).resolve()
        if not src_p.is_file():
            raise UsageError(f"源文件不存在: {from_file}")
        source_text, _ = _decode_bytes(src_p.read_bytes())
    else:
        source_text = content or ""

    try:
        encoded = source_text.encode(enc_norm)
    except UnicodeEncodeError as exc:
        raise UsageError(f"脚本内容无法按 {enc_norm} 编码: {exc}") from exc

    compile_check: dict[str, Any] | None = None
    exe = cfg.bin_dir / "MVPScriptTest.exe"
    if verify and target_path.suffix.lower() == ".c":
        if not exe.is_file():
            raise UsageError(f"启用 --verify 但未找到 MVPScriptTest.exe: {exe}")
        for raw_pair in attrs or []:
            if "=" not in raw_pair or not raw_pair.split("=", 1)[0].strip():
                raise UsageError(f"--attr 格式应为 键=值，收到: {raw_pair}")
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_script = Path(tmp_dir) / fname
            tmp_script.write_bytes(encoded)
            rc, _lines, parsed = _run_mvpscripttest(
                cfg,
                exe,
                tmp_script,
                list(attrs or []),
                timeout=timeout,
            )
        compile_check = {
            "compile_ok": parsed["compile_ok"],
            "relocate_ok": parsed["relocate_ok"],
            "on_image_proc_passed": parsed["on_image_proc_passed"],
            "warnings": parsed["warnings"],
            "errors": parsed["errors"],
            "exit_code": rc,
        }
        if rc != 0 or not parsed["compile_ok"] or not parsed["relocate_ok"]:
            err_msg = parsed["errors"][0] if parsed["errors"] else f"脚本预编译检查失败 (exit_code={rc})"
            return CommandResult(
                data={
                    "applied": False,
                    "effect_tier": "rejected_compile_failed",
                    "path": str(target_path),
                    "encoding": enc_norm,
                    "bytes": len(encoded),
                    "compile_check": compile_check,
                },
                text=err_msg,
                returncode=rc if rc != 0 else 1,
                phase="validation",
                error=err_msg,
            )

    if live:
        from .. import host_client as hc
        from .. import native_client as nc
        from ..errors import ConflictError

        if not apply:
            raise UsageError("--live 必须与 --apply 同时使用（文件写入仍要求显式确认）")
        if not live_comp:
            raise UsageError("--live 需要 --live-comp 指定脚本所属组件（如 图像检测器-3:工具-1 或 组件名）")
        if enc_norm != "gbk":
            raise UsageError("--live 内核脚本写入仅支持 GBK；请使用 --encoding gbk")
        base = hc.discover_base(cfg.exe_path)
        if not nc.is_native_url(base):
            raise RuntimeFailure("--live 需要运行中的 native 18066 宿主（未检测到原生通道）")
        host = nc.parse_native_host(base)
        actual = nc.get_attr_values(cfg, ["组件管理器.当前工程名称"], host=host)["values"].get(
            "组件管理器.当前工程名称"
        )
        actual_stem = Path(str(actual or "")).stem
        if actual_stem != proj_file.stem:
            raise ConflictError(
                f"运行中宿主的工程与目标不一致: host={actual!r}, target={proj_file.stem!r}",
                details={"host_project": actual, "target_project": proj_file.stem},
            )
        old_source: str | None = None
        old_size = 0
        try:
            old_data = nc.script_read(cfg, proj_dir, fname, host=host)
            old_source = str(old_data.get("text") or "")
            old_size = len(old_source.encode("gbk", errors="replace"))
        except RuntimeFailure:
            old_source = None
        live_backup: str | None = None
        if target_path.is_file():
            cfg.backup_dir.mkdir(parents=True, exist_ok=True)
            import shutil
            import time as _time

            bdir = cfg.backup_dir / "live_scripts"
            bdir.mkdir(parents=True, exist_ok=True)
            bdest = bdir / f"{proj_file.stem}_{fname}.{_time.strftime('%Y%m%d_%H%M%S')}.bak"
            shutil.copy2(target_path, bdest)
            live_backup = str(bdest)
        write_res = nc.script_write(cfg, proj_dir, fname, content=source_text, host=host, timeout=timeout)
        reload_error: str | None = None
        rollback_state = "not_needed"
        event_sess: Any = None
        event_join: dict[str, Any] = {
            "supported": False,
            "matched": False,
            "attribute_events": [],
            "events_seen": 0,
        }
        try:
            from ..native_session import NativeSession

            if nc.find_native_bridge(cfg) is not None:
                event_sess = NativeSession(cfg, local=False, host=host, serve_supported=True, timeout=5.0)
                event_sess.open()
                event_sess.request("events.poll", max_events=64, timeout=1.0)
                event_join["supported"] = True
        except Exception:
            if event_sess is not None:
                try:
                    event_sess.close()
                except Exception:
                    pass
                event_sess = None

        try:
            reload_res = nc.reload_script(cfg, live_comp, fname, host=host, timeout=timeout)
        except RuntimeFailure as exc:
            if event_sess is not None:
                try:
                    event_sess.close()
                except Exception:
                    pass
                event_sess = None
            reload_error = str(exc)
            if old_source is not None:
                try:
                    nc.script_write(cfg, proj_dir, fname, content=old_source, host=host, timeout=timeout)
                    nc.reload_script(cfg, live_comp, fname, host=host, timeout=timeout)
                    rollback_state = "restored_previous_source"
                except RuntimeFailure as rollback_exc:
                    rollback_state = f"rollback_failed: {rollback_exc}"
            else:
                rollback_state = "no_previous_source"
            raise RuntimeFailure(
                "脚本已写入但重载失败；已尝试回滚",
                details={
                    "code": "MVP_RELOAD_FAILED",
                    "path": str(target_path),
                    "write": write_res,
                    "reload_error": reload_error,
                    "rollback": rollback_state,
                },
            ) from exc

        if event_sess is not None:
            try:
                import time as _time

                ev_deadline = _time.monotonic() + min(1.5, max(0.3, live_timeout))
                comp_candidates = {live_comp, live_comp.split(":", 1)[0], ""}
                collected_attr_evs: list[dict[str, Any]] = []
                total_evs = 0
                while _time.monotonic() < ev_deadline:
                    poll_resp = event_sess.request("events.poll", max_events=64, timeout=1.0)
                    evs = list((poll_resp.get("data") or {}).get("events") or [])
                    total_evs += len(evs)
                    for ev in evs:
                        if int(ev.get("major") or 0) == 6:
                            ev_comp = str(ev.get("component") or "")
                            if ev_comp in comp_candidates or live_comp in ev_comp:
                                collected_attr_evs.append(dict(ev))
                    if collected_attr_evs:
                        break
                    _time.sleep(0.05)
                event_join = {
                    "supported": True,
                    "matched": bool(collected_attr_evs),
                    "attribute_events": collected_attr_evs[:16],
                    "events_seen": total_evs,
                }
            except Exception as ev_exc:
                event_join["error"] = str(ev_exc)
            finally:
                try:
                    event_sess.close()
                except Exception:
                    pass
                event_sess = None

        runtime_verified = False
        expected: dict[str, str] = {}
        for raw_expect in live_expect or []:
            if "=" not in raw_expect or "." not in raw_expect.split("=", 1)[0]:
                raise UsageError(f"--live-expect 格式应为 组件.属性=期望值，收到: {raw_expect}")
            key, value = raw_expect.split("=", 1)
            expected[key.strip()] = value
        if expected:
            import time as _time

            deadline = _time.monotonic() + max(0.5, live_timeout)
            last_values: dict[str, Any] = {}
            while _time.monotonic() < deadline:
                last_values = nc.get_attr_values(cfg, list(expected), host=host)["values"]
                if all(hc.values_equal(value, last_values.get(key)) for key, value in expected.items()):
                    runtime_verified = True
                    break
                _time.sleep(0.2)
            if not runtime_verified:
                rollback_state = "not_attempted"
                if old_source is not None:
                    try:
                        nc.script_write(cfg, proj_dir, fname, content=old_source, host=host, timeout=timeout)
                        nc.reload_script(cfg, live_comp, fname, host=host, timeout=timeout)
                        rollback_state = "restored_previous_source"
                    except RuntimeFailure as rollback_exc:
                        rollback_state = f"rollback_failed: {rollback_exc}"
                raise RuntimeFailure(
                    "脚本已重载但运行态期望值未达成；已尝试回滚",
                    details={
                        "code": "MVP_SCRIPT_RUNTIME_VERIFY_FAILED",
                        "expected": expected,
                        "readback": last_values,
                        "event_join": event_join,
                        "rollback": rollback_state,
                    },
                )
        return CommandResult(
            data={
                "applied": True,
                "effect_tier": (
                    "runtime_verified" if runtime_verified
                    else "applied_to_host_runtime"
                ),
                "scope_states": {
                    "disk": "verified",
                    "runtime": "verified" if runtime_verified else "unknown",
                },
                "persistence_mode": "native_kernel_file",
                "runtime_effect_verified": runtime_verified,
                "runtime_expectations": expected,
                "event_join": event_join,
                "note": (
                    "写入、重载与运行态期望值读回均已确认" if runtime_verified
                    else "文件写入与重载触发已确认；帧级运行效果需后续 snap/attr sample 验证"
                ),
                "project": proj_file.stem,
                "component": live_comp,
                "path": str(target_path),
                "existed": bool(old_source is not None or old_size),
                "encoding": "gbk",
                "bytes": len(source_text.encode("gbk", errors="replace")),
                "lines": len(source_text.splitlines()),
                "backup_dir": live_backup,
                "write": write_res,
                "reload": reload_res,
                "compile_check": compile_check,
            },
            text=(
                f"已通过原生内核写入 {target_path} 并请求重载 {live_comp}.组件源代码文件={fname}；"
                "运行效果需后续帧验证"
            ),
        )

    existed = target_path.is_file()
    backup_dir: str | None = None
    if apply:
        xs.assert_no_holders()
        if existed:
            bak_path, _fp = xs.backup_file(target_path, cfg.backup_dir, f"{proj_file.stem}_{target_path.stem}")
            backup_dir = str(bak_path)
        xs.atomic_write_bytes(target_path, encoded)

    data = {
        "applied": bool(apply),
        "effect_tier": "applied_to_disk" if apply else "previewed",
        "scope_states": {"disk": "verified" if apply else "unchanged"},
        "persisted_to_disk": bool(apply),
        "project": proj_file.stem,
        "path": str(target_path),
        "existed": existed,
        "encoding": enc_norm,
        "bytes": len(encoded),
        "lines": len(source_text.splitlines()),
        "backup_dir": backup_dir,
        "compile_check": compile_check,
        "unverified": not verify,
    }
    text_msg = (
        f"{'已写入' if apply else '预览写入'} {target_path} ({enc_norm}, {len(encoded)} bytes)"
        + (f", compile_ok={compile_check['compile_ok']}" if compile_check else "")
    )
    if not verify:
        data["warning"] = "脚本未经 MVPScriptTest 预编译验证（unverified write）"
        text_msg += "\nWARN: " + data["warning"]
    return CommandResult(data=data, text=text_msg)


_IMAGE_SCAFFOLD_TEMPLATE = """// 注意: 保存为 GBK/ANSI 编码以正确支持中文属性名
#include "mvp.h"

void main(MVP_HANDLE hOwner)
{
    ADD_ATTR_IN_GROUP("二值阈值", ATTRIBUT_TYPE_INT, "参数配置");
    SET_ATTR_INT("二值阈值", 128);
    ADD_ATTR_IN_GROUP("判定结果", ATTRIBUT_TYPE_STRING, "输出结果");
    SET_ATTR_PROP("判定结果", ATTR_PROP_OUTPUT | ATTR_PROP_READONLY);
    SET_ATTR_VAL("判定结果", "未运行");
}

bool OnImageProc(MVP_HANDLE hOwner, unsigned char* ROIBuff, REGION_HANDLE hRegion)
{
    int thresh = GET_ATTR_INT("二值阈值");
    (void)ROIBuff;
    (void)hRegion;
    // 如需操作 ROIBuff 像素，请先通过 `script read 通用数字OCR.c --head 80` 确认 REGION_HANDLE 尺寸结构
    SET_ATTR_VAL("判定结果", thresh > 0 ? "合格" : "不合格");
    MVP_Printf("[scaffold] OnImageProc thresh=%d", thresh);
    return true;
}
"""

_FLOW_SCAFFOLD_TEMPLATE = """// 注意: 保存为 GBK/ANSI 编码以正确支持中文属性名
#include "mvp.h"

void main(MVP_HANDLE hOwner)
{
    ADD_ATTR("累计次数", ATTRIBUT_TYPE_INT);
    SET_ATTR_INT("累计次数", 0);
    ADD_RECV_SLOT("输入触发", SLOT_TYPE_TRIGGER);
    ADD_SEND_SLOT("输出触发", SLOT_TYPE_TRIGGER);
}

void OnRecvData(MVP_HANDLE hOwner, char *szSlotName, void *hMVPData)
{
    int cnt = GET_ATTR_INT("累计次数") + 1;
    SET_ATTR_INT("累计次数", cnt);
    RELEASE_MVPDATA(hMVPData);
}
"""


def _c_str_escape(val: str) -> str:
    return (
        val.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\r", "")
        .replace("\n", "\\n")
    )


def _render_atomic_shm_script(
    shm_name: str,
    *,
    link_attrs: Sequence[str] = (),
    extra_params: Sequence[ParamSpec] = (),
    slot_count: int = DEFAULT_SLOT_COUNT,
    slot_bytes: int = DEFAULT_SLOT_BYTES,
) -> str:
    """Render an MVPlatform C script that atomically bundles AOIBuff + attrs into Win32 SPSC SHM Ring."""
    escaped_shm = _c_str_escape(shm_name)

    declared_names = {"SHM名称", "帧序号"}
    attr_decls: list[str] = [
        '    ADD_ATTR("SHM名称", ATTRIBUT_TYPE_STRING);',
        f'    SET_ATTR_VAL("SHM名称", "{escaped_shm}");',
        '    ADD_ATTR("帧序号", ATTRIBUT_TYPE_INT);',
        '    SET_ATTR_PROP("帧序号", ATTR_PROP_OUTPUT | ATTR_PROP_READONLY | ATTR_PROP_SHOW);',
    ]

    for p in extra_params:
        if p.name in declared_names:
            continue
        declared_names.add(p.name)
        ename = _c_str_escape(p.name)
        grp = _c_str_escape(p.group or "自定义参数")
        attr_decls.append(f'    ADD_ATTR_IN_GROUP("{ename}", {p.c_type}, "{grp}");')
        if p.ptype == "enum" and p.choices:
            opts = _c_str_escape(";".join(p.choices))
            attr_decls.append(f'    SET_ENUM_ELEMENT("{ename}", "{opts}");')
        default_lit = _c_str_escape(
            "true" if p.ptype == "bool" and p.default else ("false" if p.ptype == "bool" else str(p.default))
        )
        attr_decls.append(f'    SET_ATTR_VAL("{ename}", "{default_lit}");')
        props: list[str] = ["ATTR_PROP_SHOW"]
        if p.output:
            props.append("ATTR_PROP_OUTPUT")
        if p.readonly:
            props.append("ATTR_PROP_READONLY")
        attr_decls.append(f'    SET_ATTR_PROP("{ename}", {" | ".join(props)});')

    collect_keys: list[str] = []
    seen_collect: set[str] = set()
    for p in extra_params:
        if p.name not in seen_collect:
            seen_collect.add(p.name)
            collect_keys.append(p.name)
    for raw_attr in link_attrs:
        aname = str(raw_attr or "").strip()
        if not aname:
            continue
        if "." not in aname and aname not in declared_names:
            declared_names.add(aname)
            ename = _c_str_escape(aname)
            attr_decls.append(f'    ADD_ATTR("{ename}", ATTRIBUT_TYPE_STRING);')
            attr_decls.append(f'    SET_ATTR_PROP("{ename}", ATTR_PROP_SHOW);')
        if aname not in seen_collect:
            seen_collect.add(aname)
            collect_keys.append(aname)
    if not collect_keys:
        if "是否合格" not in declared_names:
            declared_names.add("是否合格")
            attr_decls.append('    ADD_ATTR("是否合格", ATTRIBUT_TYPE_BOOL);')
            attr_decls.append('    SET_ATTR_VAL("是否合格", "true");')
            attr_decls.append('    SET_ATTR_PROP("是否合格", ATTR_PROP_SHOW);')
        collect_keys.append("是否合格")

    json_emit_lines: list[str] = []
    for k in collect_keys:
        ek = _c_str_escape(k)
        json_emit_lines.append(
            f'    vcli_json_append_attr(hOwner, json_buf, sizeof(json_buf), &jpos, &jfirst, "{ek}");'
        )

    decls_block = "\n".join(attr_decls)
    json_block = "\n".join(json_emit_lines)
    return f'''#include <windows.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include "mvp.h"

#define VCLI_RING_MAGIC   0x{RING_MAGIC:08X}u
#define VCLI_SLOT_MAGIC   0x{SLOT_MAGIC:08X}u
#define VCLI_RING_VERSION {int(RING_VERSION)}u
#define VCLI_SLOT_COUNT   {int(slot_count)}u
#define VCLI_SLOT_BYTES   {int(slot_bytes)}u
#define VCLI_COMPILER_BARRIER() __asm__ __volatile__("" ::: "memory")

#pragma pack(push, 1)
typedef struct {{
    uint32_t magic;
    uint32_t version;
    uint32_t slot_count;
    uint32_t slot_bytes;
    uint64_t write_cursor;
    uint64_t reserved;
}} VcliShmRingHdr;

typedef struct {{
    uint64_t seq;
    uint64_t inspection_id;
    uint64_t timestamp_us;
    uint32_t slot_magic;
    uint32_t width;
    uint32_t height;
    uint32_t bpp;
    uint32_t img_bytes;
    uint32_t json_bytes;
    uint32_t flags;
    uint32_t reserved;
}} VcliShmSlotHdr;
#pragma pack(pop)

static HANDLE g_hShm = NULL;
static unsigned char *g_pShm = NULL;
static uint64_t g_inspection_id = 0;

static bool vcli_ensure_shm(const char *shm_name) {{
    uint32_t total_bytes;
    BOOL already_exists;
    VcliShmRingHdr *hdr;
    uint32_t i;
    uint64_t max_id;

    if (g_pShm != NULL) {{
        return true;
    }}
    if (shm_name == NULL || shm_name[0] == '\\0') {{
        shm_name = "{escaped_shm}";
    }}
    total_bytes = (uint32_t)sizeof(VcliShmRingHdr) + VCLI_SLOT_COUNT * VCLI_SLOT_BYTES;
    g_hShm = CreateFileMappingA(INVALID_HANDLE_VALUE, NULL, PAGE_READWRITE, 0, total_bytes, shm_name);
    if (g_hShm == NULL) {{
        MVP_Printf("vcli atomic-shm: CreateFileMappingA failed (%lu)\\n", (unsigned long)GetLastError());
        return false;
    }}
    already_exists = (GetLastError() == ERROR_ALREADY_EXISTS);
    g_pShm = (unsigned char *)MapViewOfFile(g_hShm, FILE_MAP_ALL_ACCESS, 0, 0, total_bytes);
    if (g_pShm == NULL) {{
        MVP_Printf("vcli atomic-shm: MapViewOfFile failed (%lu)\\n", (unsigned long)GetLastError());
        CloseHandle(g_hShm);
        g_hShm = NULL;
        return false;
    }}

    hdr = (VcliShmRingHdr *)g_pShm;
    if (!already_exists ||
        hdr->magic != VCLI_RING_MAGIC ||
        hdr->version != VCLI_RING_VERSION ||
        hdr->slot_count != VCLI_SLOT_COUNT ||
        hdr->slot_bytes != VCLI_SLOT_BYTES) {{
        for (i = 0; i < VCLI_SLOT_COUNT; ++i) {{
            memset(g_pShm + sizeof(VcliShmRingHdr) + (size_t)i * VCLI_SLOT_BYTES, 0, sizeof(VcliShmSlotHdr));
        }}
        hdr->magic = VCLI_RING_MAGIC;
        hdr->version = VCLI_RING_VERSION;
        hdr->slot_count = VCLI_SLOT_COUNT;
        hdr->slot_bytes = VCLI_SLOT_BYTES;
        hdr->write_cursor = 0ULL;
        hdr->reserved = 0ULL;
        VCLI_COMPILER_BARRIER();
        g_inspection_id = 0ULL;
    }} else {{
        max_id = 0ULL;
        for (i = 0; i < VCLI_SLOT_COUNT; ++i) {{
            VcliShmSlotHdr *sh = (VcliShmSlotHdr *)(g_pShm + sizeof(VcliShmRingHdr) + (size_t)i * VCLI_SLOT_BYTES);
            if (sh->slot_magic == VCLI_SLOT_MAGIC && sh->inspection_id > max_id) {{
                max_id = sh->inspection_id;
            }}
        }}
        g_inspection_id = max_id;
    }}
    return true;
}}

static void vcli_json_append_char(char *buf, int cap, int *pos, char c) {{
    if (*pos < cap - 1) {{
        buf[*pos] = c;
        (*pos)++;
        buf[*pos] = '\\0';
    }}
}}

static void vcli_json_append_raw(char *buf, int cap, int *pos, const char *s) {{
    while (s != NULL && *s != '\\0' && *pos < cap - 1) {{
        buf[*pos] = *s;
        (*pos)++;
        s++;
    }}
    buf[*pos] = '\\0';
}}

static void vcli_json_append_str(char *buf, int cap, int *pos, const char *s) {{
    const unsigned char *p = (const unsigned char *)s;
    vcli_json_append_char(buf, cap, pos, '"');
    while (p != NULL && *p != '\\0') {{
        unsigned char c = *p++;
        if (c == '"') {{
            vcli_json_append_raw(buf, cap, pos, "\\\\\\"");
        }} else if (c == '\\\\') {{
            vcli_json_append_raw(buf, cap, pos, "\\\\\\\\");
        }} else if (c == '\\n') {{
            vcli_json_append_raw(buf, cap, pos, "\\\\n");
        }} else if (c == '\\r') {{
            vcli_json_append_raw(buf, cap, pos, "\\\\r");
        }} else if (c == '\\t') {{
            vcli_json_append_raw(buf, cap, pos, "\\\\t");
        }} else if (c >= 0x20u) {{
            vcli_json_append_char(buf, cap, pos, (char)c);
        }}
    }}
    vcli_json_append_char(buf, cap, pos, '"');
}}

static void vcli_json_append_attr(MVP_HANDLE hOwner, char *buf, int cap, int *pos, int *first, const char *attr_name) {{
    const char *val = GetAttrVal(hOwner, (char *)attr_name);
    if (val == NULL) {{
        val = "";
    }}
    if (!(*first)) {{
        vcli_json_append_char(buf, cap, pos, ',');
    }}
    *first = 0;
    vcli_json_append_str(buf, cap, pos, attr_name);
    vcli_json_append_char(buf, cap, pos, ':');
    vcli_json_append_str(buf, cap, pos, val);
}}

void main(MVP_HANDLE hOwner)
{{
    const char *shm_name;
{decls_block}
    shm_name = GET_ATTR_VAL("SHM名称");
    vcli_ensure_shm(shm_name);
}}

bool OnImageProc(MVP_HANDLE hOwner, unsigned char *AOIBuff, int Width, int Height)
{{
    const char *shm_name;
    VcliShmRingHdr *hdr;
    uint32_t slot_idx;
    unsigned char *slot_base;
    VcliShmSlotHdr *slot;
    uint64_t cur_seq;
    uint64_t busy_seq;
    uint64_t commit_seq;
    uint32_t img_bytes;
    char json_buf[8192];
    int jpos;
    int jfirst;
    uint32_t json_len;
    unsigned char *payload;

    if (AOIBuff == NULL || Width <= 0 || Height <= 0) {{
        return false;
    }}
    shm_name = GET_ATTR_VAL("SHM名称");
    if (!vcli_ensure_shm(shm_name)) {{
        return false;
    }}

    g_inspection_id++;
    SET_ATTR_INT("帧序号", (int)g_inspection_id);

    json_buf[0] = '{{';
    json_buf[1] = '\\0';
    jpos = 1;
    jfirst = 1;
{json_block}
    vcli_json_append_char(json_buf, (int)sizeof(json_buf), &jpos, '}}');
    json_len = (uint32_t)jpos;

    img_bytes = (uint32_t)Width * (uint32_t)Height;
    if ((uint64_t)sizeof(VcliShmSlotHdr) + (uint64_t)img_bytes + (uint64_t)json_len > (uint64_t)VCLI_SLOT_BYTES) {{
        MVP_Printf("vcli atomic-shm: frame too large (%ux%u + %u json)\\n", (unsigned)Width, (unsigned)Height, (unsigned)json_len);
        return true;
    }}

    hdr = (VcliShmRingHdr *)g_pShm;
    slot_idx = (uint32_t)(hdr->write_cursor % hdr->slot_count);
    slot_base = g_pShm + sizeof(VcliShmRingHdr) + (size_t)slot_idx * hdr->slot_bytes;
    slot = (VcliShmSlotHdr *)slot_base;
    payload = slot_base + sizeof(VcliShmSlotHdr);

    cur_seq = slot->seq;
    if (cur_seq & 1ULL) {{
        cur_seq++;
    }}
    busy_seq = cur_seq + 1ULL;
    commit_seq = cur_seq + 2ULL;

    /* seq-lock begin (odd) */
    slot->seq = busy_seq;
    VCLI_COMPILER_BARRIER();

    slot->inspection_id = g_inspection_id;
    slot->timestamp_us = (uint64_t)MVP_GetTimeStamp_us();
    slot->slot_magic = VCLI_SLOT_MAGIC;
    slot->width = (uint32_t)Width;
    slot->height = (uint32_t)Height;
    slot->bpp = 1u;
    slot->img_bytes = img_bytes;
    slot->json_bytes = json_len;
    slot->flags = 0u;
    slot->reserved = 0u;

    memcpy(payload, AOIBuff, img_bytes);
    if (json_len > 0u) {{
        memcpy(payload + img_bytes, json_buf, json_len);
    }}

    /* seq-lock commit (even) */
    VCLI_COMPILER_BARRIER();
    slot->seq = commit_seq;
    VCLI_COMPILER_BARRIER();
    hdr->write_cursor = hdr->write_cursor + 1ULL;

    return true;
}}
'''


def script_scaffold(
    cfg: RuntimeConfig,
    project: str,
    name: str,
    *,
    mode: str = "image",
    shm: str | None = None,
    link_attrs: list[str] | tuple[str, ...] | None = None,
    params_json: str | None = None,
    with_ui: bool = False,
    factory: str | None = None,
    ui_dir: str | None = None,
    main_ui: str | None = None,
    bootstrap_ui: bool = False,
    apply: bool = False,
    timeout: float = 15.0,
) -> CommandResult:
    """Generate a verified GBK C script starter (optionally declarative with Qt .ui & f_mainFrame.ui bind)."""
    mode_map = {
        "image": "image",
        "tool": "image",
        "flow": "flow",
        "component": "flow",
        "atomic-shm": "atomic-shm",
        "shm": "atomic-shm",
    }
    norm_mode = mode_map.get((mode or "").strip().lower())
    if norm_mode is None:
        raise UsageError(f"mode 必须为 image|tool、flow|component 或 atomic-shm，收到: {mode}")

    factory_name = (factory or Path(name).stem).strip()
    declarative = bool(params_json is not None or with_ui or ui_dir or main_ui)
    parsed_params: list[ParamSpec] = []
    shm_name: str | None = None
    clean_link_attrs = [str(a).strip() for a in (link_attrs or []) if str(a).strip()]
    if norm_mode == "atomic-shm":
        shm_name = normalize_shm_name(shm or Path(name).stem)
        if params_json is not None:
            parsed_params = parse_params_json(params_json, mode="image")
        source = _render_atomic_shm_script(
            shm_name,
            link_attrs=clean_link_attrs,
            extra_params=parsed_params,
        )
    elif declarative:
        parsed_params = parse_params_json(params_json, mode=norm_mode)
        source = render_c_scaffold(parsed_params, mode=norm_mode, factory_name=factory_name)
    else:
        source = _IMAGE_SCAFFOLD_TEMPLATE if norm_mode == "image" else _FLOW_SCAFFOLD_TEMPLATE

    res = script_write(
        cfg,
        project,
        name,
        content=source,
        encoding="gbk",
        verify=True,
        apply=apply,
        timeout=timeout,
    )
    target_type = "C语言脚本组件" if norm_mode == "flow" else "C语言脚本对象"
    attach_hint = (
        f"python -m vision_cli comp add {project} C语言脚本组件 --apply --json"
        if norm_mode == "flow"
        else f"python -m vision_cli tool add {project} <图像检测器-N> C语言脚本对象 --apply --json"
    )
    data = dict(res.data)
    data["scaffold_mode"] = norm_mode
    data["target_type"] = target_type
    data["next_attach_cmd"] = attach_hint
    data["factory"] = factory_name
    if shm_name is not None:
        data["shm_name"] = shm_name
        data["link_attrs"] = clean_link_attrs
    if parsed_params:
        data["declared_params"] = [
            {
                "name": p.name,
                "type": p.ptype,
                "default": p.default,
                "group": p.group,
                "readonly": p.readonly,
                "output": p.output,
            }
            for p in parsed_params
        ]

    ui_summary_lines: list[str] = []
    compile_ok = res.returncode == 0
    eff_ui_dir = ui_dir or (str(Path(main_ui).resolve().parent) if main_ui else None)
    if compile_ok and (with_ui or eff_ui_dir or main_ui):
        ui_info, _ui_xml = emit_tool_ui(
            cfg,
            project,
            factory_name,
            parsed_params,
            ui_dir=eff_ui_dir,
            apply=apply,
        )
        data["ui"] = ui_info
        ui_summary_lines.append(
            f"属性页UI({'已落盘' if ui_info['applied'] else '预览'}): {ui_info['ui_path']} ({len(parsed_params)} 个 whatsThis)"
        )

        if main_ui:
            if norm_mode == "flow":
                data["main_ui_bind"] = {
                    "skipped": True,
                    "reason": "flow/component 模式对应画布顶层组件（user_def_com.desc），不挂载 f_ImgObjToolBar",
                }
                ui_summary_lines.append("主界面工具栏: flow/component 模式跳过 f_ImgObjToolBar 挂载")
            else:
                bind_info = bind_tool_to_main_ui(
                    cfg,
                    factory_name,
                    Path(main_ui),
                    bootstrap_ui=bootstrap_ui,
                    apply=apply,
                )
                data["main_ui_bind"] = bind_info
                if bind_info["already_bound"]:
                    ui_summary_lines.append(f"主界面工具栏: 已存在按钮 `{factory_name}`（幂等跳过）")
                else:
                    ui_summary_lines.append(
                        f"主界面工具栏({'已绑定' if bind_info['applied'] else '预览'}): row={bind_info['inserted_row']} -> {bind_info['main_ui_path']}"
                    )

        desc_info = check_user_def_com_desc(
            cfg,
            factory_name,
            extra_search_dirs=[Path(ui_dir).resolve().parent] if ui_dir else None,
        )
        data["user_def_com_desc"] = desc_info
        if desc_info["found_file"] and not desc_info["registered"]:
            ui_summary_lines.append(f"提示: `{desc_info['path']}` 尚未登记 `{factory_name}`")

    text_parts = [res.text, f"适用类型: {target_type} | 下一步挂载: {attach_hint}", *ui_summary_lines]
    return CommandResult(
        data=data,
        text="\n".join(text_parts),
        returncode=res.returncode,
        phase=res.phase,
        error=res.error,
    )


_C_TYPE_REV = {
    "ATTRIBUT_TYPE_INT": "int",
    "ATTRIBUT_TYPE_DWORD": "dword",
    "ATTRIBUT_TYPE_FLOAT": "float",
    "ATTRIBUT_TYPE_ENUM": "enum",
    "ATTRIBUT_TYPE_BOOL": "bool",
    "ATTRIBUT_TYPE_STRING": "string",
}


def _params_from_c_file(cpath: Path) -> list[ParamSpec]:
    """Convert existing C script ADD_ATTR* declarations into ParamSpec items cleanly."""
    raw_attrs = extract_c_script_attrs(cpath)
    src_text, _enc = _decode_bytes(cpath.read_bytes()) if cpath.is_file() else ("", "utf-8")
    params: list[ParamSpec] = []
    for item in raw_attrs:
        name = item["name"]
        ptype = _C_TYPE_REV.get(item["type"], "string")
        choices: tuple[str, ...] = ()
        if ptype == "enum":
            m_enum = re.search(
                rf'(?:SET_ENUM_ELEMENT|SetEnumElement)\s*\([^)]*"{re.escape(name)}"\s*,\s*"([^"]+)"',
                src_text,
            )
            choices = tuple(x.strip() for x in m_enum.group(1).split(";") if x.strip()) if m_enum else ("默认",)
        output = bool(re.search(rf'SET_ATTR_PROP\s*\(\s*"{re.escape(name)}"[^;]*ATTR_PROP_OUTPUT', src_text))
        default_val: Any = item.get("default")
        if default_val is None:
            default_val = 0 if ptype in ("int", "dword") else (0.0 if ptype == "float" else (False if ptype == "bool" else (choices[0] if choices else "")))
        elif ptype in ("int", "dword"):
            try:
                default_val = int(default_val)
            except ValueError:
                default_val = 0
        elif ptype == "float":
            try:
                default_val = float(default_val)
            except ValueError:
                default_val = 0.0
        elif ptype == "bool":
            default_val = str(default_val).strip().lower() not in ("false", "0", "")
        params.append(
            ParamSpec(
                name=name,
                ptype=ptype,
                c_type=_TYPE_MAP[ptype][1],
                default=default_val,
                group=item.get("group") or "",
                choices=choices,
                readonly=bool(item.get("readonly")),
                output=output,
            )
        )
    return params


def script_ui_bind(
    cfg: RuntimeConfig,
    project: str,
    factory: str,
    *,
    script: str | None = None,
    params_json: str | None = None,
    ui_file: str | None = None,
    ui_dir: str | None = None,
    main_ui: str | None = None,
    bootstrap_ui: bool = False,
    apply: bool = False,
) -> CommandResult:
    """Generate/verify <factory>.ui whatsThis bindings and bind toolbar button into f_mainFrame.ui."""
    factory_name = (factory or "").strip()
    if not factory_name:
        raise UsageError("请指定 --factory 或位置参数 <工厂名>")

    params: list[ParamSpec] = []
    source_label = ""
    if params_json:
        params = parse_params_json(params_json, mode="image")
        source_label = "params_json"
    elif script:
        cpath = _resolve_script_path(cfg, script, project=project)
        params = _params_from_c_file(cpath)
        source_label = str(cpath)

    result_data: dict[str, Any] = {
        "project": project,
        "factory": factory_name,
        "source": source_label or None,
        "param_names": [p.name for p in params],
    }
    lines: list[str] = [f"UI 双件套绑定 [{factory_name}] (apply={apply})"]

    if ui_file:
        ui_path = Path(ui_file).resolve()
        if not ui_path.is_file():
            raise UsageError(f"指定的 .ui 文件不存在: {ui_path}")
        ui_xml = ui_path.read_text(encoding="utf-8-sig")
        if params:
            cons = inspect_ui_param_consistency([p.name for p in params], ui_xml)
            result_data["ui_check"] = {"path": str(ui_path), **cons}
            lines.append(
                f"属性页校验: {ui_path} | matched={cons['ok']} missing={cons['missing_in_ui']} extra={cons['extra_in_ui']}"
            )
        else:
            cons = inspect_ui_param_consistency([], ui_xml)
            result_data["ui_check"] = {"path": str(ui_path), **cons}
            lines.append(f"属性页扫描: {ui_path} | whatsThis={len(cons['bound_whatsthis'])} 项")
    elif params:
        eff_ui_dir = ui_dir or (str(Path(main_ui).resolve().parent) if main_ui else None)
        ui_info, _ui_xml = emit_tool_ui(
            cfg,
            project,
            factory_name,
            params,
            ui_dir=eff_ui_dir,
            apply=apply,
        )
        result_data["ui"] = ui_info
        lines.append(
            f"属性页UI({'已落盘' if ui_info['applied'] else '预览'}): {ui_info['ui_path']} ({len(params)} 个 whatsThis)"
        )

    if main_ui:
        bind_info = bind_tool_to_main_ui(
            cfg,
            factory_name,
            Path(main_ui),
            bootstrap_ui=bootstrap_ui,
            apply=apply,
        )
        result_data["main_ui_bind"] = bind_info
        if bind_info["already_bound"]:
            lines.append(f"主界面工具栏: `{factory_name}` 已存在（幂等）")
        else:
            lines.append(
                f"主界面工具栏({'已绑定' if bind_info['applied'] else '预览'}): row={bind_info['inserted_row']} -> {bind_info['main_ui_path']}"
            )

    if not params and not ui_file and not main_ui:
        raise UsageError("请至少提供 --script、--params-json、--ui-file 或 --main-ui 之一")

    desc_info = check_user_def_com_desc(cfg, factory_name)
    result_data["user_def_com_desc"] = desc_info
    if desc_info["found_file"] and not desc_info["registered"]:
        lines.append(f"提示: `{desc_info['path']}` 尚未包含 `{factory_name}`")

    cons_ok = result_data.get("ui_check", {}).get("ok", True)
    return CommandResult(
        data=result_data,
        text="\n".join(lines),
        returncode=0 if cons_ok else 1,
        phase="ok" if cons_ok else "check",
        error=None if cons_ok else "UI whatsThis 与 C 脚本 ADD_ATTR 参数存在缺失",
    )


def script_bench(
    cfg: RuntimeConfig,
    script: str,
    *,
    project: str | None = None,
    cases_file: str | None = None,
    sweep: str | None = None,
    buffer_project: str | None = None,
    buffer_image_attr: str | None = None,
    status: str | None = None,
    limit: int = 8,
    timeout: float = 15.0,
) -> CommandResult:
    """Offline compile/mock-run per case; buffered paths are attributes, not real image inputs."""
    from ..buffer_store import RingBufferStore

    if limit <= 0:
        raise UsageError("limit 必须大于 0")

    execution_note = "MVPScriptTest 离线编译/属性仿真，不执行真实图像逐帧处理或运行中宿主写入。"
    cases: list[Any] = []
    if cases_file:
        p = Path(cases_file)
        if not p.is_file():
            raise UsageError(f"cases 文件不存在: {p}")
        try:
            raw = json.loads(p.read_text(encoding="utf-8-sig"))
        except (json.JSONDecodeError, UnicodeError) as exc:
            raise UsageError(f"cases 文件必须是有效的 UTF-8 JSON: {p}") from exc
        if not isinstance(raw, list):
            raise UsageError("cases JSON 必须是对象数组")
        cases = raw
    elif sweep:
        if "=" not in sweep:
            raise UsageError("--sweep 格式应为 属性名=值1,值2,...")
        key, raw_vals = sweep.split("=", 1)
        vals = [v.strip() for v in raw_vals.split(",") if v.strip()]
        if not key.strip() or not vals:
            raise UsageError("--sweep 必须包含属性名与至少一个候选值")
        cases = [{key.strip(): val} for val in vals]
    elif buffer_project:
        if not buffer_image_attr or not buffer_image_attr.strip():
            raise UsageError("使用 --buffer-project 时需要指定 --image-attr <脚本图像路径属性名>")
        execution_note += " --buffer-project 仅将缓存图像路径作为脚本属性传入，不加载图像进行逐图处理。"
        listed = RingBufferStore(cfg, buffer_project).list_records(status=status, limit=limit)
        cases = [
            {buffer_image_attr: str(r["image_path"])}
            for r in listed["records"]
            if r.get("image_path") and Path(str(r["image_path"])).is_file()
        ]
    else:
        raise UsageError("script bench 需要指定 --cases、--sweep 或 --buffer-project + --image-attr")

    if not cases:
        raise ValidationError(
            "script bench 未生成任何可执行的测试用例",
            details={"execution_mode": "offline_compile", "execution_note": execution_note},
        )

    results: list[dict[str, Any]] = []
    passed = 0
    for idx, case in enumerate(cases[:limit], start=1):
        attr_map = case
        error_details: dict[str, Any] | None = None
        try:
            if not isinstance(case, dict):
                raise UsageError("case 必须是属性对象")
            if any(not k.strip() or "=" in k for k in case):
                raise UsageError("case 属性名不能为空或包含 '='")
            if any(isinstance(v, (dict, list)) for v in case.values()):
                raise UsageError("case 属性值必须是标量")
            attr_map = {str(k): str(v) for k, v in case.items()}
            pairs = [f"{k}={v}" for k, v in attr_map.items()]
            res = script_test(cfg, script, project=project, attrs=pairs, timeout=timeout, compact=True)
        except CliError as exc:
            error_details = exc.details
            res = CommandResult(data={}, returncode=exc.returncode, phase=exc.phase, error=str(exc))
        except Exception as exc:
            # Match envelope error codes, but keep earlier results and continue the batch.
            error_details = {"exception_type": type(exc).__name__}
            res = CommandResult(
                data={}, returncode=5,
                phase="runtime" if isinstance(exc, OSError) else "internal",
                error=f"{type(exc).__name__}: {exc}",
            )
        ok = res.returncode == 0
        if ok:
            passed += 1
        results.append({
            "case": idx,
            "ok": ok,
            "returncode": res.returncode,
            "phase": res.phase,
            "input_attrs": attr_map,
            "error": res.error,
            **({"error_details": error_details} if error_details is not None else {}),
            "metrics": res.data.get("metrics"),
            "mvp_logs": res.data.get("mvp_logs"),
        })

    all_ok = passed == len(results)
    return CommandResult(
        data={
            "script": script,
            "project": project,
            "execution_mode": "offline_compile",
            "execution_note": execution_note,
            "total_cases": len(results),
            "passed_count": passed,
            "failed_count": len(results) - passed,
            "results": results,
        },
        text=f"script bench [{script}]: {passed}/{len(results)} 组用例通过 (execution_mode=offline_compile)\n{execution_note}",
        returncode=0 if all_ok else 1,
        phase="ok" if all_ok else "check",
        error=None if all_ok else f"{len(results) - passed} 组离线仿真用例未通过",
    )
