"""Project-level offline commands: list, new, info, validate, resources, sync."""

from __future__ import annotations

import contextlib
import json
import re
import shutil
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from .. import catalog
from ..config import RuntimeConfig
from ..envelope import CommandResult, read_stdin_text
from ..errors import UsageError, ValidationError
from .. import xml_store as xs

_NO_FILE_TYPES = {"WebApi服务", "图像检测器", "检测结果综合", "颜色统计工具", "槽位连接线", "定时触发器"}
_FILE_PROPS = {"组件源代码文件": "script", "组件描述文件": "description", "配置规则描述文件": "configuration-rule"}
_IMAGE_SUFFIXES = {".bmp", ".jpg", ".jpeg", ".png"}
_PARA_REQUIRED_KEYS: tuple[str, ...] = ("图像宽度", "图像高度", "图像格式", "触发模式", "触发源")


def _para_xml_tags(path: Path) -> tuple[set[str] | None, str | None]:
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        return None, str(exc)
    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        return None, str(exc)
    return {element.tag for element in root}, None


def _inspect_para_file(bin_dir: Path, raw: str) -> dict[str, Any]:
    """Statically check one referenced para file without opening a camera."""
    candidate = Path(raw)
    if not candidate.is_absolute():
        candidate = bin_dir / candidate
    warnings: list[str] = []
    missing_keys: list[str] = []
    exists = candidate.is_file()
    if not exists:
        warnings.append(f"相机参数文件缺失: {candidate}")
    else:
        tags, error = _para_xml_tags(candidate)
        if error is not None:
            warnings.append(f"相机参数文件无法解析: {candidate.name}: {error}")
        else:
            assert tags is not None
            missing_keys = [key for key in _PARA_REQUIRED_KEYS if key not in tags]
            if missing_keys:
                warnings.append(
                    f"相机参数文件缺少必需键: {candidate.name}: {', '.join(missing_keys)}"
                )
    return {
        "para_file": raw,
        "path": str(candidate),
        "exists": exists,
        "required_keys": list(_PARA_REQUIRED_KEYS),
        "missing_keys": missing_keys,
        "ok": not warnings,
        "warnings": warnings,
    }


def _para_preflight(cfg: RuntimeConfig, para_file: str) -> dict[str, Any]:
    if not para_file:
        return {
            "skipped": True,
            "reason": "未指定参数描述文件（generic 模式）",
            "para_file": None,
            "path": None,
            "exists": False,
            "required_keys": list(_PARA_REQUIRED_KEYS),
            "missing_keys": [],
            "ok": True,
            "warnings": [],
        }
    result = _inspect_para_file(cfg.bin_dir, para_file)
    result["skipped"] = False
    return result


def _inspect_camera_para(
    cfg: RuntimeConfig, comps: dict[str, str], *, bin_dir: str | Path | None = None
) -> dict[str, Any]:
    """Check every camera component's referenced para file (all components, no early stop)."""
    root = Path(bin_dir).resolve() if bin_dir is not None else cfg.bin_dir
    components: list[dict[str, Any]] = []
    files: dict[str, dict[str, Any]] = {}
    for name, block in comps.items():
        own = xs.own_text(block)
        if "<参数描述文件" not in own:
            continue
        raw = (xs.get_prop(own, "参数描述文件") or "").strip()
        if not raw:
            continue
        entry = _inspect_para_file(root, raw)
        entry["component"] = name
        components.append(entry)
        file_entry = files.setdefault(entry["path"], {
            "path": entry["path"],
            "para_file": raw,
            "exists": entry["exists"],
            "missing_keys": list(entry["missing_keys"]),
            "ok": entry["ok"],
            "warnings": list(entry["warnings"]),
            "components": [],
        })
        file_entry["components"].append(name)
    warnings = [warning for entry in components for warning in entry["warnings"]]
    return {
        "ok": not warnings,
        "components": components,
        "files": list(files.values()),
        "warnings": warnings,
    }


def project_list(cfg: RuntimeConfig) -> CommandResult:
    if not cfg.project_dir.is_dir():
        raise UsageError(f"工程目录不存在: {cfg.project_dir}")
    rows: list[dict[str, Any]] = []
    for path in sorted(cfg.project_dir.glob("*.xml")):
        try:
            text = xs.read_text(path)
            report = xs.validate_text(text, strict=False)
            rows.append({
                "name": path.stem,
                "path": str(path),
                "size": path.stat().st_size,
                "verify_ok": report.ok,
                "components": report.stats["components"],
            })
        except Exception as exc:
            rows.append({
                "name": path.stem,
                "path": str(path),
                "size": path.stat().st_size,
                "verify_ok": False,
                "error": str(exc),
            })
    lines = [f"{r['name']:24s} verify={'OK' if r['verify_ok'] else 'FAIL':4s} comps={r.get('components', '-')}" for r in rows]
    return CommandResult(data={"project_dir": str(cfg.project_dir), "projects": rows}, text="\n".join(lines))


def _ensure_manager_libraries(doc: xs.ProjectDocument, libraries: list[str]) -> None:
    mgr = doc._comps()["组件管理器"]
    current = xs.get_list(mgr, "已使用的库文件")
    added = [lib for lib in libraries if lib not in current]
    if added:
        doc._replace_block("组件管理器", xs.set_list(mgr, "已使用的库文件", current + added))
        doc.actions.append(f"追加库文件: {', '.join(added)}")


def _add_camera_scaffold(
    doc: xs.ProjectDocument,
    *,
    mode: str,
    camera_name: str = "",
    with_detector: bool = False,
) -> str:
    """Append the minimal camera (and optional detector/blob) pipeline to a new project."""
    from .. import component_templates as ct

    para_file = ct.CAMERA_PARA_FILES[mode]
    camera = doc.add_component(
        ct.CAMERA_TYPE,
        from_text=ct.template_text(
            ct.CAMERA_TYPE,
            camera_device=camera_name,
            camera_para_file=para_file,
            camera_connect=False,
        ),
        canvas=True,
    )
    _ensure_manager_libraries(doc, ["HKDriver", "DHDriver"])
    doc.actions.append(
        f"附加相机脚手架: {camera} (para={para_file or '(未指定)'}, 连接相机=false)"
    )

    if with_detector:
        detector = doc.add_component(
            ct.DETECTOR_TYPE, from_text=ct.template_text(ct.DETECTOR_TYPE), canvas=True
        )
        blob = doc.add_tool(detector, ct.BLOB_TYPE, from_text=ct.template_text(ct.BLOB_TYPE))
        doc.set_route(
            f"{camera}:图像发送槽",
            [f"{detector}:图像接收槽"],
            line=True,
            line_factory_from=ct.line_factory_text(),
        )
        doc.actions.append(f"附加检测链路: {camera}:图像发送槽 -> {detector}:图像接收槽 ({blob})")
    return camera


def project_new(
    cfg: RuntimeConfig,
    name: str,
    *,
    from_project: str | None = None,
    with_webapi: bool = False,
    port: int = 8090,
    with_camera: str | None = None,
    with_detector: bool = False,
    camera_name: str = "",
    apply: bool = False,
) -> CommandResult:
    dst = cfg.resolve_project_file(name)
    if from_project:
        src_path = cfg.resolve_template_project_file(from_project)
        src_text = xs.read_text(src_path)
        if dst.exists():
            raise UsageError(f"目标工程已存在: {dst}")
        doc = xs.ProjectDocument(path=dst, text=src_text, baseline=None, is_new=True, actions=[f"从模板工程复制: {src_path.name}"])
    else:
        doc = xs.ProjectDocument.blank(dst)

    para_preflight: dict[str, Any] | None = None
    if with_camera:
        mode = with_camera.strip().lower()
        from .. import component_templates as ct

        if mode not in ct.CAMERA_PARA_FILES:
            raise UsageError(
                f"--with-camera 仅支持 {'/'.join(sorted(ct.CAMERA_PARA_FILES))}，收到: {with_camera}"
            )
        para_preflight = _para_preflight(cfg, ct.CAMERA_PARA_FILES[mode])
        _add_camera_scaffold(
            doc,
            mode=mode,
            camera_name=camera_name.strip(),
            with_detector=with_detector,
        )
    elif with_detector:
        from .. import component_templates as ct

        # Detector-only scaffold remains useful for replay/virtual-camera projects.
        detector = doc.add_component(
            ct.DETECTOR_TYPE, from_text=ct.template_text(ct.DETECTOR_TYPE), canvas=True
        )
        blob = doc.add_tool(detector, ct.BLOB_TYPE, from_text=ct.template_text(ct.BLOB_TYPE))
        doc.actions.append(f"附加检测链路: {detector} + {blob}（未指定相机，未建立路由）")

    if with_webapi and not any(re.fullmatch(r"WebApi服务-\d+", n) for n, _ in xs.top_components(doc.text)):
        tpl = catalog.find_webapi_template(cfg)
        if tpl is None:
            raise ValidationError("找不到可用的 WebApi服务 模板工程（可用 --no-webapi 跳过）")
        doc.ensure_webapi(tpl, port=port)

    outcome = doc.commit(apply=apply, backup_root=cfg.backup_dir, strict=True)
    if para_preflight is not None:
        outcome["para_preflight"] = para_preflight
        if para_preflight.get("warnings"):
            outcome["warnings"] = list(para_preflight["warnings"])
    text = f"{'已创建' if apply else '预览创建'}工程: {dst}\n  " + "\n  ".join(outcome["actions"])
    if para_preflight is not None and para_preflight.get("warnings"):
        text += "\n  WARN: " + "\n  WARN: ".join(para_preflight["warnings"])
    return CommandResult(data=outcome, text=text)


def project_info(cfg: RuntimeConfig, project: str, *, compact: bool = False) -> CommandResult:
    path = cfg.resolve_project_file(project)
    text = xs.read_text(path)
    comps = xs.top_component_map(text)
    mgr = comps.get("组件管理器", "")
    libs = xs.get_list(mgr, "已使用的库文件") if mgr else []
    canvas = xs.get_list(mgr, "工程界面的组件") if mgr else []
    factories = {
        n: xs.get_list(xs.own_text(b), "创建的组件")
        for n, b in comps.items()
        if "<创建的组件" in xs.own_text(b)
    }
    routes: list[dict[str, str]] = []
    for n, b in comps.items():
        for sn, sb in xs.child_blocks(b):
            for recv in xs.get_list(xs.own_text(sb), "接收槽位列表"):
                routes.append({"from": f"{n}:{sn}", "to": recv})
    report = xs.validate_text(text, strict=True)
    data = {
        "name": path.stem,
        "path": str(path),
        "libraries": libs,
        "canvas_components": canvas,
        "factories": factories,
        "routes": routes,
        "validation": {"ok": report.ok, "errors": list(report.errors), "warnings": list(report.warnings)},
    }
    if compact:
        # Keep locating evidence (names/counts) without dumping every route or
        # factory child list.
        data["factory_count"] = len(factories)
        data["route_count"] = len(routes)
        data.pop("factories", None)
        data.pop("routes", None)
    lines = [
        f"工程: {path.name}",
        f"库  : {'; '.join(libs) or '(无)'}",
        f"画布: {'; '.join(canvas) or '(空)'}",
        f"路由: {len(routes)} 条",
        f"校验: {'OK' if report.ok else 'FAIL'}",
    ]
    return CommandResult(data=data, text="\n".join(lines))


def _inspect_resource_entries(
    cfg: RuntimeConfig, path: Path, comps: dict[str, str], *, workspace: str | Path | None = None,
) -> tuple[bool, list[dict[str, Any]]]:
    # An assembled workspace is the static runtime root, not an additional
    # fallback to the machine installation. Never rebase absolute XML values or
    # mutate cfg: migration scanning and optional live probes keep their context.
    bin_dir = Path(workspace).resolve() if workspace is not None else cfg.bin_dir
    com_dll_dir = bin_dir / "Com_dll" if workspace is not None else cfg.com_dll_dir
    entries: list[dict[str, Any]] = []

    def add_entry(comp: str, prop: str | None, target: Any, kind: str, status: str, reason: str) -> None:
        entries.append({
            "component": comp,
            "property": prop,
            "path": str(target) if target is not None else None,
            "kind": kind,
            "status": status,
            "reason": reason,
        })

    mgr = comps.get("组件管理器", "")
    for lib in xs.get_list(mgr, "已使用的库文件"):
        fname = lib if lib.lower().endswith(".dll") else f"{lib}.dll"
        dll = com_dll_dir / fname
        ok_dll = catalog.com_dll_exists(com_dll_dir, lib)
        # HTTP WebApi is a compatibility fallback, not a native-first
        # prerequisite: a missing WebApi.dll must not fail resource validation.
        optional = Path(fname).stem.casefold() == "webapi"
        add_entry(
            "组件管理器",
            "已使用的库文件",
            dll,
            "library",
            "ok" if ok_dll else ("optional-missing" if optional else "required-missing"),
            "DLL 存在" if ok_dll else (
                "DLL 缺失（WebApi 仅兼容回退，可 native-only 运行）" if optional else "DLL 缺失"
            ),
        )

    for name, blk in comps.items():
        own = xs.own_text(blk)
        if name == "组件管理器" or "<创建的组件" in own:
            continue
        if name.startswith("虚拟相机设备-"):
            folder = (xs.get_prop(own, "图像文件夹路径") or "").strip()
            if not folder:
                add_entry(name, "图像文件夹路径", None, "image-directory", "required-missing", "目录为空")
            else:
                p = Path(folder) if Path(folder).is_absolute() else (bin_dir / folder)
                if not p.is_dir():
                    add_entry(name, "图像文件夹路径", p, "image-directory", "required-missing", "目录不存在")
                else:
                    imgs = [f for f in p.iterdir() if f.is_file() and f.suffix.lower() in _IMAGE_SUFFIXES]
                    add_entry(
                        name,
                        "图像文件夹路径",
                        p,
                        "image-directory",
                        "ok" if imgs else "required-missing",
                        f"发现 {len(imgs)} 张图像" if imgs else "目录中无图像文件",
                    )
        for prop, kind in _FILE_PROPS.items():
            if f"<{prop}" not in own:
                continue
            val = (xs.get_prop(own, prop) or "").strip()
            if not val:
                add_entry(name, prop, None, kind, "required-missing", "文件配置为空")
                continue
            p = Path(val)
            cands = [p] if p.is_absolute() else [path.with_suffix("") / p, bin_dir / p, com_dll_dir / p]
            hit = next((c for c in cands if c.is_file()), None)
            add_entry(
                name,
                prop,
                hit or cands[0],
                kind,
                "ok" if hit else "required-missing",
                "文件存在" if hit else "文件缺失",
            )

    ok = not any(e["status"] == "required-missing" for e in entries)
    return ok, entries


_COMPANION_KINDS = {".c": "c-source", ".mem": "template-mem", ".ui": "ui-schema"}
_COMPANION_REQUIRED_PROPS = {"组件源代码文件"}


def _companion_candidates(
    companion_dir: Path, bin_dir: Path, com_dll_dir: Path, raw: str,
) -> list[Path]:
    p = Path(raw.strip())
    if p.is_absolute():
        return [p]
    cands = [companion_dir / p, bin_dir / p, com_dll_dir / p]
    if p.suffix.lower() == ".ui":
        cands.extend([companion_dir / "ui" / p, bin_dir / "UITemplate" / "template_ui" / p])
    return cands


def _inspect_companion_entries(
    cfg: RuntimeConfig,
    path: Path,
    comps: dict[str, str],
    *,
    bin_dir: str | Path | None = None,
    com_dll_dir: str | Path | None = None,
) -> tuple[bool, list[dict[str, Any]], list[str], list[str]]:
    """Resolve ``.c``/``.mem``/``.ui`` references without rewriting the project XML.

    Missing ``组件源代码文件`` remains a required resource (same as
    ``project resources``); template ``.mem`` and ``.ui`` companions are reported
    as warnings because template payloads may legitimately live inside the XML
    ``<Val>`` and property-page ``.ui`` files are often generated at build time.
    """
    root = Path(bin_dir).resolve() if bin_dir is not None else cfg.bin_dir
    dll_root = Path(com_dll_dir).resolve() if com_dll_dir is not None else cfg.com_dll_dir
    companion_dir = _companion_script_dir(path)
    entries: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()

    def add(
        comp: str, prop: str | None, raw: str | None, kind: str, status: str,
        target: Path | None, reason: str,
    ) -> None:
        key = (comp, prop or "", str(target) if target is not None else "")
        if key in seen:
            return
        seen.add(key)
        entries.append({
            "component": comp,
            "property": prop,
            "value": raw,
            "path": str(target) if target is not None else None,
            "kind": kind,
            "status": status,
            "reason": reason,
        })

    for name, blk in comps.items():
        own = xs.own_text(blk)
        for prop, value in xs.props_of(own):
            for raw in re.split(r"[;\r\n]+", value or ""):
                raw = raw.strip()
                if not raw:
                    continue
                suffix = Path(raw).suffix.lower()
                if suffix not in _COMPANION_KINDS:
                    continue
                cands = _companion_candidates(companion_dir, root, dll_root, raw)
                hit = next((c for c in cands if c.is_file()), None)
                target = hit or cands[0]
                required = suffix == ".c" and prop in _COMPANION_REQUIRED_PROPS
                add(
                    name,
                    prop,
                    raw,
                    _COMPANION_KINDS[suffix],
                    "ok" if hit else ("required-missing" if required else "warning-missing"),
                    target,
                    "文件存在" if hit else (
                        "伴生脚本缺失" if required
                        else "伴生文件缺失（可能内嵌于 XML Val 或仅运行期生成）"
                    ),
                )

        # Conventional .mem companion naming: <component>-<slot>.mem
        slots: list[str] = []
        if "<模板列表" in own:
            slots.extend(xs.get_list(own, "模板列表"))
        for prop, _value in xs.props_of(own):
            if prop == "Pt0-模板图像" or prop.endswith("模板图像"):
                slots.append(prop)
        for slot in dict.fromkeys(s for s in slots if s):
            expected = companion_dir / f"{name}-{slot}.mem"
            cands = [expected, root / expected.name]
            hit = next((c for c in cands if c.is_file()), None)
            add(
                name,
                slot,
                expected.name,
                "template-mem",
                "ok" if hit else "warning-missing",
                hit or expected,
                "伴生 .mem 存在" if hit else "伴生 .mem 缺失（模板数据可能已内嵌于 XML <Val>）",
            )

    missing = [
        f"{e['component']}.{e['property'] or ''}: {Path(e['path']).name if e.get('path') else e['reason']}"
        for e in entries
        if e["status"] == "required-missing"
    ]
    warnings = [
        f"伴生文件缺失: {e['component']}.{e['property'] or ''} -> {Path(e['path']).name if e.get('path') else e['reason']}"
        for e in entries
        if e["status"] == "warning-missing"
    ]
    return not missing, entries, missing, warnings


_WINDOWS_ABS_RE = re.compile(
    r"(?i)(?:[a-z]:[\\/][^<>\"\r\n;]*|\\\\[^\\/\s<>\"\r\n]+[\\/][^<>\"\r\n;]*)"
)


def _property_name_at(text: str, position: int) -> str | None:
    """Return the MVPlatform property tag owning the ``<Val>`` that contains ``position``."""
    val_open = text.rfind("<Val>", 0, position)
    if val_open < 0:
        return None
    match = re.search(r"<([^<>/\s]+)(?:\s[^<>]*)?>\s*$", text[:val_open])
    return match.group(1) if match else None


def scan_machine_bindings(cfg: RuntimeConfig, path: Path, text: str, comps: dict[str, str] | None = None) -> dict[str, Any]:
    """Find machine-specific paths without rewriting the project."""
    findings: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()

    def add(value: str, *, component: str | None, property_name: str | None, kind: str, status: str, reason: str) -> None:
        key = (component or "", property_name or "", value)
        if key in seen:
            return
        seen.add(key)
        findings.append({"component": component, "property": property_name, "value": value,
                         "kind": kind, "status": status, "reason": reason})

    for match in _WINDOWS_ABS_RE.finditer(text):
        value = match.group(0).strip()
        if not value:
            continue
        component = None
        property_name = _property_name_at(text, match.start())
        if comps:
            for name, block in comps.items():
                if value in block:
                    component = name
                    break
        is_protected = "bin_win64" in value.casefold()
        add(value, component=component, property_name=property_name, kind="absolute-path",
            status="blocking" if is_protected else "migration-required",
            reason="引用受保护安装目录" if is_protected else "引用机器绝对路径，迁移前必须确认")

    # Relative paths are normally portable, but references to machine-only roots
    # and device/config locations remain explicit migration work items.
    if comps:
        for name, block in comps.items():
            own = xs.own_text(block)
            for prop in ("图像文件夹路径", "配置规则描述文件", "标定文件", "映射文件", "参数文件"):
                value = (xs.get_prop(own, prop) or "").strip()
                if value and ("bin_win64" in value.casefold() or value.startswith("\\\\")):
                    add(value, component=name, property_name=prop, kind="machine-resource",
                        status="blocking", reason="组件资源绑定机器目录或网络共享")

    blocking = sum(item["status"] == "blocking" for item in findings)
    return {"ok": not findings, "migration_ready": not findings,
            "status": "clean" if not findings else ("blocking" if blocking else "migration-required"),
            "findings": findings, "blocking_count": blocking}


def project_validate(
    cfg: RuntimeConfig,
    project: str,
    *,
    strict: bool = False,
    with_resources: bool = False,
    workspace: str | Path | None = None,
    strict_para: bool = False,
) -> CommandResult:
    """Validate offline; an explicit workspace only changes relative resource lookup."""
    path = cfg.resolve_project_file(project)
    text = xs.read_text(path)
    report = xs.validate_text(text, strict=strict)
    comps = xs.top_component_map(text) if report.stats.get("components") else {}
    migration = scan_machine_bindings(cfg, path, text, comps)
    res_ok, res_entries = _inspect_resource_entries(cfg, path, comps, workspace=workspace) if comps else (False, [])
    bin_root = Path(workspace).resolve() if workspace is not None else cfg.bin_dir
    camera_para = (
        _inspect_camera_para(cfg, comps, bin_dir=bin_root)
        if comps
        else {"ok": True, "components": [], "files": [], "warnings": []}
    )
    if comps:
        dll_root = bin_root / "Com_dll" if workspace is not None else cfg.com_dll_dir
        comp_ok, comp_entries, comp_missing, comp_warnings = _inspect_companion_entries(
            cfg, path, comps, bin_dir=bin_root, com_dll_dir=dll_root
        )
    else:
        comp_ok, comp_entries, comp_missing, comp_warnings = True, [], [], []
    resources_ok = bool(res_ok and comp_ok)

    # Check C script component vs tool callback ABI match (non-blocking warning)
    extra_warnings: list[str] = list(report.warnings) + comp_warnings + list(camera_para["warnings"])
    if comps:
        from . import script as script_dom

        cdir = _companion_script_dir(path)
        for cname, cblk in comps.items():
            if not (cname.startswith("C语言脚本对象-") or cname.startswith("C语言脚本组件-")):
                continue
            own = xs.own_text(cblk)
            fname = xs.get_prop(own, "组件源代码文件") if "<组件源代码文件" in own else ""
            if not fname:
                continue
            cpath = cdir / Path(fname).name
            if not cpath.is_file():
                continue
            try:
                src_txt, _enc = script_dom._decode_bytes(cpath.read_bytes())
            except (OSError, UnicodeDecodeError):
                continue
            has_img = "OnImageProc" in src_txt
            has_recv = "OnRecvData" in src_txt
            if cname.startswith("C语言脚本对象-") and has_recv and not has_img:
                extra_warnings.append(
                    f"ABI 疑似错配: `{cname}` 是检测器内工具（需 OnImageProc），但 `{cpath.name}` 仅检测到 OnRecvData"
                )
            elif cname.startswith("C语言脚本组件-") and has_img and not has_recv:
                extra_warnings.append(
                    f"ABI 疑似错配: `{cname}` 是画布流组件（需 OnRecvData），但 `{cpath.name}` 仅检测到 OnImageProc"
                )
    missing_res = [
        f"{e['component']}.{e['property'] or ''}: {Path(e['path']).name if e.get('path') else e['reason']}"
        for e in res_entries
        if e["status"] == "required-missing"
    ]
    for item in comp_missing:
        if item not in missing_res:
            missing_res.append(item)
    companion = {
        "ok": comp_ok,
        "entries": comp_entries,
        "missing": comp_missing,
        "warnings": comp_warnings,
    }
    para_errors = list(camera_para["warnings"]) if strict_para else []
    lines = [f"{'OK' if report.ok else 'FAIL'} {path.name} (strict={strict})"]
    lines.extend(f"  ERROR: {e}" for e in report.errors)
    lines.extend(f"  ERROR: {w}" for w in para_errors)
    lines.extend(
        f"  WARN : {w}" for w in extra_warnings
        if not (strict_para and w in para_errors)
    )
    if not resources_ok:
        msg = f"存在 {len(missing_res)} 项必需资源缺失 ({', '.join(missing_res[:3])})"
        if with_resources:
            lines.append(f"  ERROR: {msg}")
        else:
            lines.append(f"  WARN : 仅结构校验通过，{msg}（可用 `project resources` 排查，加 --with-resources 将缺资源视为失败）")
    readiness = {
        "structure": {"ok": report.ok, "syntax_valid": report.stats.get("syntax_valid", report.ok), "mvp_structure_valid": report.stats.get("mvp_structure_valid", report.ok)},
        "resources": {"ok": resources_ok, "missing": missing_res},
        "companion": {"ok": comp_ok, "missing": comp_missing, "warnings": comp_warnings},
        "camera_para": {"ok": bool(camera_para["ok"]), "warnings": list(camera_para["warnings"])},
        "migration": migration,
        "runtime": {"ok": False, "reason": "离线 validate 未检查运行中宿主"},
        "ready_for_offline_run": bool(
            report.ok and resources_ok and (camera_para["ok"] if strict_para else True)
        ),
        "ready_for_deploy": False,
    }
    overall_ok = bool(
        report.ok
        and (resources_ok if with_resources else True)
        and (camera_para["ok"] if strict_para else True)
    )
    err_items = list(report.errors) + para_errors
    if with_resources and not resources_ok:
        err_items.append(f"缺少必需工程资源 ({len(missing_res)} 项): {', '.join(missing_res[:3])}")
    return CommandResult(
        data={
            "path": str(path),
            "strict": strict,
            "strict_para": strict_para,
            "with_resources": with_resources,
            "ok": overall_ok,
            "structure_ok": report.ok,
            "syntax_valid": bool(report.stats.get("syntax_valid", report.ok)),
            "mvp_structure_valid": bool(report.stats.get("mvp_structure_valid", report.ok)),
            "resources_ready": resources_ok,
            "resource_entries": res_entries,
            "missing_resources": missing_res,
            "companion": companion,
            "camera_para": camera_para,
            "migration": migration,
            "runtime_ready": False,
            "ready_for_offline_run": bool(
                report.ok and resources_ok and (camera_para["ok"] if strict_para else True)
            ),
            "ready_for_deploy": False,
            "readiness": readiness,
            "errors": err_items,
            "warnings": extra_warnings,
            "stats": report.stats,
        },
        text="\n".join(lines),
        returncode=0 if overall_ok else 4,
        phase="ok" if overall_ok else "validation",
        error="; ".join(err_items) if err_items else None,
    )


def project_acceptance(
    cfg: RuntimeConfig,
    project: str,
    *,
    workspace: str | None = None,
    live: bool = False,
    strict: bool = False,
    with_resources: bool = True,
) -> CommandResult:
    """Run a read-only deployability gate without starting or stopping a host."""
    static = project_validate(cfg, project, strict=strict, with_resources=with_resources, workspace=workspace)
    stages: dict[str, Any] = {
        "static": {"ok": static.data.get("ok", False), "result": static.data},
        "workspace": {"requested": bool(workspace), "ok": None},
        "runtime": {"requested": live, "ok": None},
    }
    errors: list[dict[str, Any]] = []
    if not stages["static"]["ok"]:
        errors.append({"stage": "static", "code": "PROJECT_INVALID"})
    migration = (static.data.get("migration") or {})
    if migration.get("findings"):
        errors.append({"stage": "migration", "code": "MACHINE_PATHS_REQUIRE_MIGRATION",
                       "count": len(migration["findings"]), "status": migration.get("status")})

    if workspace:
        try:
            from .. import workspace as workspace_core
            result = workspace_core.verify_workspace(workspace, apply=False)
            stages["workspace"].update({"ok": bool(result.get("ok")), "result": result,
                                          "verification_scope": "manifest_listed_files"})
            if not result.get("ok"):
                errors.append({"stage": "workspace", "code": "WORKSPACE_INVALID"})
        except Exception as exc:
            stages["workspace"].update({"ok": False, "error": str(exc)})
            errors.append({"stage": "workspace", "code": "WORKSPACE_PROBE_FAILED", "error": str(exc)})

    if live:
        try:
            from . import host as host_dom
            result = host_dom.host_state(cfg, target="mvp")
            live_ok = bool(result.data.get("running") and (result.data.get("native_online") or result.data.get("webapi_online")))
            stages["runtime"].update({"ok": live_ok, "result": result.data})
            if not live_ok:
                errors.append({"stage": "runtime", "code": "RUNTIME_NOT_READY"})
        except Exception as exc:
            stages["runtime"].update({"ok": False, "error": str(exc)})
            errors.append({"stage": "runtime", "code": "RUNTIME_PROBE_FAILED", "error": str(exc)})

    ok = not errors
    data = {"project": project, "ok": ok, "deployable": ok and live,
            "read_only": True, "started_host": False, "stages": stages, "errors": errors}
    return CommandResult(data=data, text=json.dumps(data, ensure_ascii=False, indent=2),
                         returncode=0 if ok else 4, phase="ok" if ok else "acceptance",
                         error=None if ok else "; ".join(e["code"] for e in errors))


def project_resources(cfg: RuntimeConfig, project: str) -> CommandResult:
    path = cfg.resolve_project_file(project)
    text = xs.read_text(path)
    comps = xs.top_component_map(text)
    ok, entries = _inspect_resource_entries(cfg, path, comps)
    lines = [f"{'OK' if ok else 'FAIL'} 资源检查: {path.name}"]
    for e in entries:
        lines.append(f"  {e['status']:16s} {e['component']}.{e['property'] or ''}: {e['path']} ({e['reason']})")
    return CommandResult(
        data={"path": str(path), "ok": ok, "resources_ready": ok, "entries": entries},
        text="\n".join(lines),
        returncode=0 if ok else 4,
        phase="ok" if ok else "validation",
        error=None if ok else "存在缺失的必需工程资源",
    )


def _apply_sync_plan(
    cfg: RuntimeConfig,
    project: str,
    plan: dict[str, Any],
    *,
    apply: bool = False,
) -> tuple[Path, dict[str, Any]]:
    """Compile a declarative JSON sync plan into one atomic ProjectDocument transaction."""
    dst = cfg.resolve_project_file(project)
    if "repair_verify_len" in plan:
        if plan["repair_verify_len"] is not True or len(plan) != 1:
            raise UsageError("repair_verify_len 必须为 true 且不能与其他同步操作混用")
        doc = xs.ProjectDocument.open(dst)
        if "VerifyFileLen" in doc.text or not doc.text.startswith('<Component name="组件管理器"'):
            raise ValidationError("仅支持缺少 VerifyFileLen 且以组件管理器开头的原生工程")
        # Preserve every byte of the exported body. commit calculates the GBK
        # length and validates the complete candidate before taking the lock.
        doc.text = "<VerifyFileLen>0</VerifyFileLen>" + xs.newline_of(doc.text) + doc.text
        doc.actions.append("补齐原生工程缺失的 VerifyFileLen，按 GBK 字节数重算")
        return dst, doc.commit(apply=apply, backup_root=cfg.backup_dir, strict=True)
    if plan.get("create_blank"):
        doc = xs.ProjectDocument.blank(dst)
    else:
        doc = xs.ProjectDocument.open(dst)

    tpl_cache: dict[str, str] = {}

    def load_src(src_name: str | None) -> str | None:
        if not src_name:
            return None
        if src_name not in tpl_cache:
            tpl_cache[src_name] = xs.read_text(cfg.resolve_template_project_file(src_name))
        return tpl_cache[src_name]

    if plan.get("ensure_webapi"):
        tpl = catalog.find_webapi_template(cfg)
        if tpl is None:
            raise ValidationError("找不到 WebApi服务 模板工程")
        doc.ensure_webapi(tpl, port=int(plan.get("webapi_port", 8090)))

    for item in plan.get("components", []):
        from_text = load_src(item.get("from_project"))
        name = doc.add_component(
            item["type"],
            as_name=item.get("as"),
            from_text=from_text,
            from_instance=item.get("from_instance"),
            canvas=item.get("canvas"),
        )
        if item.get("rect"):
            doc.move_component(name, rect=item["rect"])
        for prop, val in (item.get("props") or {}).items():
            doc.set_component_prop(name, prop, str(val))

    for item in plan.get("slots", []):
        comp = item["component"]
        as_slot = item.get("as")
        existing_slots = dict(xs.child_blocks(doc._comps().get(comp, "")))
        if as_slot and as_slot in existing_slots:
            continue
        doc.add_slot(
            comp,
            from_slot=item.get("from_slot"),
            as_name=as_slot,
        )

    for item in plan.get("tools", []):
        from_text = load_src(item.get("from_project"))
        tname = doc.add_tool(
            item["detector"],
            item["type"],
            as_name=item.get("as"),
            from_text=from_text,
            from_instance=item.get("from_instance"),
        )
        for prop, val in (item.get("props") or {}).items():
            doc.set_component_prop(tname, prop, str(val))

    for item in plan.get("props", []):
        doc.set_component_prop(
            item["component"],
            item["property"],
            str(item["value"]),
            slot_name=item.get("slot"),
        )

    for item in plan.get("links", []):
        doc.set_link(item["component"], item["property"], item.get("source"))

    for item in plan.get("routes", []):
        line_from = load_src(item.get("from_project"))
        doc.set_route(
            item["source"],
            list(item.get("targets", [])),
            create_prop=bool(item.get("create", False)),
            line=bool(item.get("line", False)),
            slot_type=str(item.get("slot_type", "1")),
            line_points=list(item["points"]) if item.get("points") is not None else None,
            line_factory_from=line_from,
        )

    outcome = doc.commit(apply=apply, backup_root=cfg.backup_dir, strict=True)
    return dst, outcome


def _compact_sync_outcome(outcome: dict[str, Any], *, verbose: bool) -> dict[str, Any]:
    if verbose or not outcome.get("applied", True):
        return outcome
    val = outcome.get("validation") if isinstance(outcome.get("validation"), dict) else {}
    return {
        "applied": bool(outcome.get("applied")),
        "effect_tier": outcome.get("effect_tier"),
        "persisted_to_disk": outcome.get("persisted_to_disk"),
        "path": outcome.get("path"),
        "actions_count": len(outcome.get("actions") or []),
        "validation_ok": bool(val.get("ok")),
        "backup_dir": outcome.get("backup_dir"),
    }


def project_sync(
    cfg: RuntimeConfig,
    project: str,
    *,
    plan_file: str,
    apply: bool = False,
    verbose: bool = False,
) -> CommandResult:
    """Apply a declarative JSON project build/edit plan in one atomic transaction."""
    if plan_file == "-":
        try:
            plan = json.loads(read_stdin_text("JSON 构建计划"))
        except ValueError as exc:
            raise UsageError(f"无法解析标准输入 JSON 计划: {exc}") from exc
    else:
        plan_path = Path(plan_file)
        if not plan_path.is_file():
            raise UsageError(f"计划文件不存在: {plan_path}")
        try:
            plan = json.loads(plan_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise UsageError(f"无法读取 JSON 计划: {exc}") from exc
    if not isinstance(plan, dict):
        raise UsageError("计划 JSON 必须是对象")

    dst, outcome = _apply_sync_plan(cfg, project, plan, apply=apply)
    actions_list = list(outcome.get("actions") or [])
    out_data = _compact_sync_outcome(outcome, verbose=verbose)
    text = f"{'已同步' if apply else '预览同步'}工程: {dst}\n  " + "\n  ".join(actions_list)
    return CommandResult(data=out_data, text=text)


def _snapshot_semantics(text: str) -> dict[str, Any]:
    comps = xs.top_component_map(text)
    mgr = comps.get("组件管理器", "")
    instances: dict[str, dict[str, Any]] = {}
    for name, blk in comps.items():
        own = xs.own_text(blk)
        if name == "组件管理器" or "<创建的组件" in own or re.fullmatch(r"槽位连接线-\d+", name):
            continue
        m = xs.INST_RE.match(name)
        typ = m.group(1) if m else name
        links = {}
        for pm in re.finditer(r"<([^\s/>]+)(?:\s[^>]*)?>[\s\S]*?<LinkAttr>([\s\S]*?)</LinkAttr>[\s\S]*?</\1>", own):
            links[pm.group(1)] = pm.group(2).strip()
        props = {
            k: v for k, v in xs.props_of(own)
            if k not in ("区域位置", "用户注释", "图像处理对象列表")
        }
        instances[name] = {
            "type": typ,
            "tools": xs.get_list(own, "图像处理对象列表"),
            "props": props,
            "links": links,
        }
    routes: list[tuple[str, str]] = []
    for name, blk in comps.items():
        for sn, sb in xs.child_blocks(blk):
            for recv in xs.get_list(xs.own_text(sb), "接收槽位列表"):
                routes.append((f"{name}:{sn}", recv))
    return {
        "libraries": sorted(xs.get_list(mgr, "已使用的库文件")) if mgr else [],
        "canvas": sorted(xs.get_list(mgr, "工程界面的组件")) if mgr else [],
        "instances": instances,
        "routes": sorted(routes),
    }


def project_diff(cfg: RuntimeConfig, project_a: str, project_b: str) -> CommandResult:
    """Compare two projects semantically (libraries, instances, tools, props, links, routes)."""
    path_a = cfg.resolve_project_file(project_a)
    path_b = cfg.resolve_project_file(project_b)
    sa = _snapshot_semantics(xs.read_text(path_a))
    sb = _snapshot_semantics(xs.read_text(path_b))

    lib_only_a = sorted(set(sa["libraries"]) - set(sb["libraries"]))
    lib_only_b = sorted(set(sb["libraries"]) - set(sa["libraries"]))
    names_a, names_b = set(sa["instances"]), set(sb["instances"])
    only_a = sorted(names_a - names_b)
    only_b = sorted(names_b - names_a)

    prop_diffs: list[dict[str, Any]] = []
    tool_diffs: list[dict[str, Any]] = []
    link_diffs: list[dict[str, Any]] = []
    for name in sorted(names_a & names_b):
        ia, ib = sa["instances"][name], sb["instances"][name]
        if ia["tools"] != ib["tools"]:
            tool_diffs.append({"component": name, "a": ia["tools"], "b": ib["tools"]})
        if ia["links"] != ib["links"]:
            link_diffs.append({"component": name, "a": ia["links"], "b": ib["links"]})
        all_keys = sorted(set(ia["props"]) | set(ib["props"]))
        for k in all_keys:
            if ia["props"].get(k) != ib["props"].get(k):
                prop_diffs.append({"component": name, "property": k, "a": ia["props"].get(k), "b": ib["props"].get(k)})

    routes_a, routes_b = set(sa["routes"]), set(sb["routes"])
    routes_only_a = [f"{s} -> {t}" for s, t in sorted(routes_a - routes_b)]
    routes_only_b = [f"{s} -> {t}" for s, t in sorted(routes_b - routes_a)]

    equal = not any([lib_only_a, lib_only_b, only_a, only_b, prop_diffs, tool_diffs, link_diffs, routes_only_a, routes_only_b])
    data = {
        "project_a": str(path_a),
        "project_b": str(path_b),
        "equal": equal,
        "libraries": {"only_a": lib_only_a, "only_b": lib_only_b},
        "components": {"only_a": only_a, "only_b": only_b},
        "tool_diffs": tool_diffs,
        "link_diffs": link_diffs,
        "prop_diffs": prop_diffs,
        "routes": {"only_a": routes_only_a, "only_b": routes_only_b},
    }
    lines = [f"工程对比 {path_a.stem} vs {path_b.stem}: {'完全一致' if equal else '存在差异'}"]
    if only_a or only_b:
        lines.append(f"  组件差异: only_a={only_a}, only_b={only_b}")
    if prop_diffs:
        lines.append(f"  属性差异: {len(prop_diffs)} 项")
    if routes_only_a or routes_only_b:
        lines.append(f"  路由差异: only_a={routes_only_a}, only_b={routes_only_b}")
    return CommandResult(data=data, text="\n".join(lines))


def _companion_script_dir(xml_path: Path) -> Path:
    return xml_path.with_suffix("")


def _backup_companion_dir(src_xml: Path, bdir: Path) -> list[str]:
    comp_dir = _companion_script_dir(src_xml)
    if not comp_dir.is_dir():
        return []
    dst_dir = bdir / comp_dir.name
    shutil.copytree(comp_dir, dst_dir, dirs_exist_ok=True)
    return sorted(str(p.relative_to(comp_dir)) for p in comp_dir.rglob("*") if p.is_file())


def project_backup(
    cfg: RuntimeConfig,
    project: str,
    *,
    tag: str | None = None,
    apply: bool = False,
) -> CommandResult:
    src = cfg.resolve_project_file(project)
    if not src.is_file():
        raise UsageError(f"工程不存在: {src}")
    fp = xs.fingerprint(src)
    comp_dir = _companion_script_dir(src)
    comp_files = sorted(str(p.relative_to(comp_dir)) for p in comp_dir.rglob("*") if p.is_file()) if comp_dir.is_dir() else []
    if not apply:
        return CommandResult(
            data={
                "applied": False,
                "effect_tier": "previewed",
                "project": src.stem,
                "path": str(src),
                "script_dir": str(comp_dir) if comp_dir.is_dir() else None,
                "script_files": comp_files,
                "fingerprint": fp,
                "backup_dir": None,
            },
            text=f"预览备份工程: {src}",
        )
    bdir, post_fp = xs.backup_file(src, cfg.backup_dir, tag or src.stem)
    backed_scripts = _backup_companion_dir(src, bdir)
    return CommandResult(
        data={
            "applied": True,
            "effect_tier": "backed_up",
            "project": src.stem,
            "path": str(src),
            "script_dir_backed_up": bool(backed_scripts or comp_dir.is_dir()),
            "script_files": backed_scripts,
            "fingerprint": post_fp,
            "backup_dir": str(bdir),
        },
        text=f"已备份工程 {src.name} -> {bdir}",
    )


def project_restore(
    cfg: RuntimeConfig,
    project: str,
    *,
    from_backup: str,
    apply: bool = False,
) -> CommandResult:
    bpath = Path(from_backup).resolve()
    if bpath.is_dir():
        xmls = sorted(bpath.glob("*.xml"))
        if not xmls:
            raise UsageError(f"备份目录内未找到 XML 文件: {bpath}")
        bfile = xmls[0]
    elif bpath.is_file():
        bfile = bpath
    else:
        raise UsageError(f"备份路径不存在: {bpath}")

    raw_text = xs.read_text(bfile)
    report = xs.validate_text(xs.recalc_verify_len(raw_text), strict=True)
    if not report.ok:
        raise ValidationError("备份工程校验未通过，拒绝恢复:\n  " + "\n  ".join(report.errors))

    dst = cfg.resolve_project_file(project)
    backup_script_dir = bfile.parent / bfile.stem
    script_files = (
        sorted(str(p.relative_to(backup_script_dir)) for p in backup_script_dir.rglob("*") if p.is_file())
        if backup_script_dir.is_dir()
        else []
    )
    if not apply:
        return CommandResult(
            data={
                "applied": False,
                "effect_tier": "previewed",
                "holders": xs.holder_names(),
                "project": dst.stem,
                "target": str(dst),
                "from_backup": str(bfile),
                "script_files": script_files,
                "backup_dir": None,
            },
            text=f"预览恢复工程: {bfile} -> {dst}",
        )

    with xs.project_write_lock(dst):
        xs.assert_no_holders()
        pre_backup = None
        if dst.is_file():
            pre_backup_dir, _ = xs.backup_file(dst, cfg.backup_dir, f"pre_restore_{dst.stem}")
            _backup_companion_dir(dst, pre_backup_dir)
            pre_backup = str(pre_backup_dir)
        xs.atomic_write_bytes(dst, raw_text.encode("utf-8"))
        if backup_script_dir.is_dir():
            shutil.copytree(backup_script_dir, _companion_script_dir(dst), dirs_exist_ok=True)
        post = xs.validate_text(xs.read_text(dst), strict=True)
        if not post.ok:
            raise ValidationError("恢复写盘后校验失败")
        return CommandResult(
            data={
                "applied": True,
                "effect_tier": "applied_to_disk",
                "persisted_to_disk": True,
                "project": dst.stem,
                "path": str(dst),
                "from_backup": str(bfile),
                "script_dir_restored": backup_script_dir.is_dir(),
                "script_files": script_files,
                "backup_dir": pre_backup,
            },
            text=f"已从备份恢复工程: {dst}",
        )


def project_rename(
    cfg: RuntimeConfig,
    project: str,
    new_name: str,
    *,
    apply: bool = False,
) -> CommandResult:
    from . import runtime as rt_dom

    src = cfg.resolve_project_file(project)
    dst = cfg.resolve_project_file(new_name)
    if not src.is_file():
        raise UsageError(f"源工程不存在: {src}")
    if src.resolve() == dst.resolve():
        raise UsageError("新工程名不能与原工程名相同")
    if dst.exists():
        raise UsageError(f"目标工程已存在: {dst}")

    src_dir = _companion_script_dir(src)
    dst_dir = _companion_script_dir(dst)
    if src_dir.is_dir() and dst_dir.exists():
        raise UsageError(f"目标工程伴生目录已存在: {dst_dir}")

    src_plan = rt_dom.persist_plan_path(cfg, src.stem)
    dst_plan = rt_dom.persist_plan_path(cfg, dst.stem)

    raw_text = xs.read_text(src)
    report = xs.validate_text(raw_text, strict=True)
    if not report.ok:
        raise ValidationError("源工程校验未通过:\n  " + "\n  ".join(report.errors))

    if not apply:
        return CommandResult(
            data={
                "applied": False,
                "effect_tier": "previewed",
                "holders": xs.holder_names(),
                "old_path": str(src),
                "new_path": str(dst),
                "old_script_dir": str(src_dir) if src_dir.is_dir() else None,
                "new_script_dir": str(dst_dir) if src_dir.is_dir() else None,
            },
            text=f"预览重命名: {src.name} -> {dst.name}",
        )

    lock_paths = sorted({src.resolve(), dst.resolve()}, key=lambda p: str(p).casefold())
    with contextlib.ExitStack() as locks:
        for lock_target in lock_paths:
            locks.enter_context(xs.project_write_lock(lock_target))
        xs.assert_no_holders()
        bdir, _ = xs.backup_file(src, cfg.backup_dir, f"rename_{src.stem}")
        _backup_companion_dir(src, bdir)
        xs.atomic_write_bytes(dst, raw_text.encode("utf-8"))
        post = xs.validate_text(xs.read_text(dst), strict=True)
        if not post.ok:
            raise ValidationError("重命名写入后校验失败")
        src.unlink()
        moved_script_dir = False
        if src_dir.is_dir():
            shutil.move(str(src_dir), str(dst_dir))
            moved_script_dir = True
        moved_plan = False
        if src_plan.is_file():
            dst_plan.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(src_plan), str(dst_plan))
            moved_plan = True
        return CommandResult(
            data={
                "applied": True,
                "effect_tier": "applied_to_disk",
                "persisted_to_disk": True,
                "old_path": str(src),
                "new_path": str(dst),
                "moved_script_dir": moved_script_dir,
                "moved_persist_plan": moved_plan,
                "backup_dir": str(bdir),
            },
            text=f"已重命名工程: {src.name} -> {dst.name}",
        )


def project_delete(
    cfg: RuntimeConfig,
    project: str,
    *,
    apply: bool = False,
) -> CommandResult:
    from . import runtime as rt_dom

    src = cfg.resolve_project_file(project)
    if not src.is_file():
        raise UsageError(f"工程不存在: {src}")
    src_dir = _companion_script_dir(src)
    plan_path = rt_dom.persist_plan_path(cfg, src.stem)
    if not apply:
        return CommandResult(
            data={
                "applied": False,
                "effect_tier": "previewed",
                "holders": xs.holder_names(),
                "path": str(src),
                "script_dir": str(src_dir) if src_dir.is_dir() else None,
                "persist_plan": str(plan_path) if plan_path.is_file() else None,
                "backup_dir": None,
            },
            text=f"预览删除工程（执行时会自动先备份）: {src}",
        )

    with xs.project_write_lock(src):
        xs.assert_no_holders()
        bdir, _ = xs.backup_file(src, cfg.backup_dir, f"delete_{src.stem}")
        backed_scripts = _backup_companion_dir(src, bdir)
        src.unlink()
        deleted_script_dir = False
        if src_dir.is_dir():
            shutil.rmtree(src_dir)
            deleted_script_dir = True
        deleted_plan = False
        if plan_path.is_file():
            plan_path.unlink(missing_ok=True)
            deleted_plan = True
        return CommandResult(
            data={
                "applied": True,
                "effect_tier": "applied_to_disk",
                "deleted": True,
                "path": str(src),
                "deleted_script_dir": deleted_script_dir,
                "deleted_script_files": backed_scripts,
                "deleted_persist_plan": deleted_plan,
                "backup_dir": str(bdir),
            },
            text=f"已安全删除工程 {src.name}（删除前备份位于 {bdir}）",
        )


def project_blueprint_apply(
    cfg: RuntimeConfig,
    *,
    spec_file: str | None = None,
    spec_json: str | None = None,
    project_override: str | None = None,
    overwrite: bool = False,
    apply: bool = False,
    verbose: bool = False,
) -> CommandResult:
    """Compile a declarative blueprint JSON (with auto-layout & orthogonal wires) and preview/apply atomically."""
    from ..blueprint_engine import ProjectBlueprint, compile_blueprint_plan

    if not spec_file and not spec_json:
        raise UsageError("需要提供 --spec <bp.json|-> 或 --spec-json <json|->")
    if spec_file == "-" or spec_json == "-":
        try:
            raw = json.loads(read_stdin_text("蓝图 JSON"))
        except ValueError as exc:
            raise UsageError(f"解析标准输入蓝图 JSON 失败: {exc}") from exc
    elif spec_file:
        p = Path(spec_file)
        if not p.is_file():
            raise UsageError(f"蓝图文件不存在: {p}")
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise UsageError(f"读取蓝图 JSON 失败: {exc}") from exc
    else:
        try:
            raw = json.loads(str(spec_json))
        except ValueError as exc:
            raise UsageError(f"解析 --spec-json 失败: {exc}") from exc
    if not isinstance(raw, dict):
        raise UsageError("蓝图 JSON 必须是对象")
    if project_override:
        raw["project"] = project_override
    if overwrite:
        raw["overwrite"] = True

    bp = ProjectBlueprint.from_mapping(raw)
    try:
        plan, alias_map = compile_blueprint_plan(cfg, bp)
    except FileExistsError as exc:
        raise UsageError(f"{exc}（如需覆盖请加 --overwrite）") from exc
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc

    dst, outcome = _apply_sync_plan(cfg, bp.project, plan, apply=apply)
    out_data = _compact_sync_outcome(outcome, verbose=verbose)
    out_data["project"] = bp.project
    out_data["instance_map"] = alias_map
    out_data["compiled_plan_stats"] = {
        "components": len(plan.get("components") or []),
        "tools": len(plan.get("tools") or []),
        "routes": len(plan.get("routes") or []),
        "links": len(plan.get("links") or []),
    }
    text = f"{'已按蓝图生成' if apply else '预览蓝图生成'}工程: {dst} ({len(alias_map)} 个映射节点)"
    return CommandResult(data=out_data, text=text)


def project_blueprint_export(
    cfg: RuntimeConfig,
    project: str,
    *,
    full: bool = False,
    out: str | None = None,
) -> CommandResult:
    """Export an existing project XML into a clean declarative ProjectBlueprint JSON."""
    from ..blueprint_engine import export_project_blueprint

    bp_dict = export_project_blueprint(cfg, project, full=full)
    saved_path: str | None = None
    if out:
        out_p = Path(out).resolve()
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(bp_dict, ensure_ascii=False, indent=2), encoding="utf-8")
        saved_path = str(out_p)
    data = {
        "project": bp_dict["project"],
        "saved_path": saved_path,
        "node_count": len(bp_dict["nodes"]),
        "edge_count": len(bp_dict["edges"]),
        "blueprint": bp_dict,
    }
    return CommandResult(
        data=data,
        text=f"导出蓝图 [{bp_dict['project']}]: {len(bp_dict['nodes'])} 节点, {len(bp_dict['edges'])} 连线"
        + (f" -> {saved_path}" if saved_path else ""),
    )


def project_brief(
    cfg: RuntimeConfig,
    project: str,
    *,
    goal: str | None = None,
    out: str | None = None,
    history_limit: int = 10,
) -> CommandResult:
    """Synthesize a local handover briefing (`BRIEF.md`) fusing topology, memos, and recent history."""
    from .. import share_bundle as sb

    res = sb.build_project_brief(cfg, project, goal=goal, history_limit=history_limit)
    saved_path: str | None = None
    if out:
        out_p = Path(out).resolve()
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(res["markdown"], encoding="utf-8")
        saved_path = str(out_p)
    res["saved_path"] = saved_path
    return CommandResult(data=res, text=res["markdown"])


def project_share(
    cfg: RuntimeConfig,
    project: str,
    *,
    out: str | None = None,
    zip_output: bool = False,
    goal: str | None = None,
    history_limit: int = 15,
) -> CommandResult:
    """Export a portable project bundle (XML + companion scripts/.mem + blueprint + memos + history + BRIEF.md)."""
    from .. import share_bundle as sb

    res = sb.export_share_bundle(
        cfg,
        project,
        out=out,
        zip_output=zip_output,
        goal=goal,
        history_limit=history_limit,
    )
    extra = f" (zip={res['zip_path']})" if res.get("zip_path") else ""
    return CommandResult(
        data=res,
        text=f"已导出项目分享包 [{res['project']}]: {res['bundle_dir']}{extra} ({res['file_count']} 个文件, {res['memo_count']} 条笔记)",
    )


def project_share_import(
    cfg: RuntimeConfig,
    source: str,
    *,
    as_name: str | None = None,
    overwrite: bool = False,
    with_memos: bool = True,
    apply: bool = False,
) -> CommandResult:
    """Verify and import a portable share bundle into `cfg.project_dir` (preview by default, --apply to write)."""
    from .. import share_bundle as sb

    res = sb.import_share_bundle(
        cfg,
        source,
        as_name=as_name,
        overwrite=overwrite,
        with_memos=with_memos,
        apply=apply,
    )
    verb = "已导入" if res.get("applied") else "预览导入"
    return CommandResult(
        data=res,
        text=f"{verb}分享工程: {res.get('source_project')} -> {res['project']} ({len(res['companion_files'])} 个伴生文件)",
    )
