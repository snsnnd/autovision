"""Project-level offline commands: list, new, info, validate, resources, sync."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from .. import catalog
from ..config import RuntimeConfig
from ..envelope import CommandResult
from ..errors import UsageError, ValidationError
from .. import xml_store as xs

_NO_FILE_TYPES = {"WebApi服务", "图像检测器", "检测结果综合", "颜色统计工具", "槽位连接线", "定时触发器"}
_FILE_PROPS = {"组件源代码文件": "script", "组件描述文件": "description", "配置规则描述文件": "configuration-rule"}
_IMAGE_SUFFIXES = {".bmp", ".jpg", ".jpeg", ".png"}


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


def project_new(
    cfg: RuntimeConfig,
    name: str,
    *,
    from_project: str | None = None,
    with_webapi: bool = True,
    port: int = 8090,
    apply: bool = False,
) -> CommandResult:
    dst = cfg.resolve_project_file(name)
    if from_project:
        src_path = cfg.resolve_project_file(from_project)
        src_text = xs.read_text(src_path)
        if dst.exists():
            raise UsageError(f"目标工程已存在: {dst}")
        doc = xs.ProjectDocument(path=dst, text=src_text, baseline=None, is_new=True, actions=[f"从模板工程复制: {src_path.name}"])
    else:
        doc = xs.ProjectDocument.blank(dst)

    if with_webapi and not any(re.fullmatch(r"WebApi服务-\d+", n) for n, _ in xs.top_components(doc.text)):
        tpl = catalog.find_webapi_template(cfg)
        if tpl is None:
            raise ValidationError("找不到可用的 WebApi服务 模板工程（可用 --no-webapi 跳过）")
        doc.ensure_webapi(tpl, port=port)

    outcome = doc.commit(apply=apply, backup_root=cfg.backup_dir, strict=True)
    text = f"{'已创建' if apply else '预览创建'}工程: {dst}\n  " + "\n  ".join(outcome["actions"])
    return CommandResult(data=outcome, text=text)


def project_info(cfg: RuntimeConfig, project: str) -> CommandResult:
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
    lines = [
        f"工程: {path.name}",
        f"库  : {'; '.join(libs) or '(无)'}",
        f"画布: {'; '.join(canvas) or '(空)'}",
        f"路由: {len(routes)} 条",
        f"校验: {'OK' if report.ok else 'FAIL'}",
    ]
    return CommandResult(data=data, text="\n".join(lines))


def project_validate(cfg: RuntimeConfig, project: str, *, strict: bool = False) -> CommandResult:
    path = cfg.resolve_project_file(project)
    text = xs.read_text(path)
    report = xs.validate_text(text, strict=strict)
    lines = [f"{'OK' if report.ok else 'FAIL'} {path.name} (strict={strict})"]
    lines.extend(f"  ERROR: {e}" for e in report.errors)
    lines.extend(f"  WARN : {w}" for w in report.warnings)
    return CommandResult(
        data={
            "path": str(path),
            "strict": strict,
            "ok": report.ok,
            "errors": list(report.errors),
            "warnings": list(report.warnings),
            "stats": report.stats,
        },
        text="\n".join(lines),
        returncode=0 if report.ok else 4,
        phase="ok" if report.ok else "validation",
        error="; ".join(report.errors) if report.errors else None,
    )


def project_resources(cfg: RuntimeConfig, project: str) -> CommandResult:
    path = cfg.resolve_project_file(project)
    text = xs.read_text(path)
    comps = xs.top_component_map(text)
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
        dll = cfg.com_dll_dir / fname
        add_entry(
            "组件管理器",
            "已使用的库文件",
            dll,
            "library",
            "ok" if dll.is_file() else "required-missing",
            "DLL 存在" if dll.is_file() else "DLL 缺失",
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
                p = Path(folder) if Path(folder).is_absolute() else (cfg.bin_dir / folder)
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
            cands = [p] if p.is_absolute() else [path.with_suffix("") / p, cfg.bin_dir / p, cfg.com_dll_dir / p]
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
    lines = [f"{'OK' if ok else 'FAIL'} 资源检查: {path.name}"]
    for e in entries:
        lines.append(f"  {e['status']:16s} {e['component']}.{e['property'] or ''}: {e['path']} ({e['reason']})")
    return CommandResult(
        data={"path": str(path), "ok": ok, "entries": entries},
        text="\n".join(lines),
        returncode=0 if ok else 4,
        phase="ok" if ok else "validation",
        error=None if ok else "存在缺失的必需工程资源",
    )


def project_sync(
    cfg: RuntimeConfig,
    project: str,
    *,
    plan_file: str,
    apply: bool = False,
) -> CommandResult:
    """Apply a declarative JSON project build/edit plan in one atomic transaction."""
    plan_path = Path(plan_file)
    if not plan_path.is_file():
        raise UsageError(f"计划文件不存在: {plan_path}")
    try:
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise UsageError(f"无法读取 JSON 计划: {exc}") from exc
    if not isinstance(plan, dict):
        raise UsageError("计划 JSON 必须是对象")

    dst = cfg.resolve_project_file(project)
    if plan.get("create_blank"):
        doc = xs.ProjectDocument.blank(dst)
    else:
        doc = xs.ProjectDocument.open(dst)

    tpl_cache: dict[str, str] = {}

    def load_src(src_name: str | None) -> str | None:
        if not src_name:
            return None
        if src_name not in tpl_cache:
            tpl_cache[src_name] = xs.read_text(cfg.resolve_project_file(src_name))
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
        doc.add_slot(
            item["component"],
            from_slot=item.get("from_slot"),
            as_name=item.get("as"),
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
    text = f"{'已同步' if apply else '预览同步'}工程: {dst}\n  " + "\n  ".join(outcome["actions"])
    return CommandResult(data=outcome, text=text)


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
    if not apply:
        return CommandResult(
            data={
                "applied": False,
                "effect_tier": "previewed",
                "project": src.stem,
                "path": str(src),
                "fingerprint": fp,
                "backup_dir": None,
            },
            text=f"预览备份工程: {src}",
        )
    bdir, post_fp = xs.backup_file(src, cfg.backup_dir, tag or src.stem)
    return CommandResult(
        data={
            "applied": True,
            "effect_tier": "backed_up",
            "project": src.stem,
            "path": str(src),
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
    if not apply:
        return CommandResult(
            data={
                "applied": False,
                "effect_tier": "previewed",
                "holders": xs.holder_names(),
                "project": dst.stem,
                "target": str(dst),
                "from_backup": str(bfile),
                "backup_dir": None,
            },
            text=f"预览恢复工程: {bfile} -> {dst}",
        )

    xs.assert_no_holders()
    pre_backup = None
    if dst.is_file():
        pre_backup_dir, _ = xs.backup_file(dst, cfg.backup_dir, f"pre_restore_{dst.stem}")
        pre_backup = str(pre_backup_dir)
    xs.atomic_write_bytes(dst, raw_text.encode("utf-8"))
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
    src = cfg.resolve_project_file(project)
    dst = cfg.resolve_project_file(new_name)
    if not src.is_file():
        raise UsageError(f"源工程不存在: {src}")
    if src.resolve() == dst.resolve():
        raise UsageError("新工程名不能与原工程名相同")
    if dst.exists():
        raise UsageError(f"目标工程已存在: {dst}")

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
            },
            text=f"预览重命名: {src.name} -> {dst.name}",
        )

    xs.assert_no_holders()
    bdir, _ = xs.backup_file(src, cfg.backup_dir, f"rename_{src.stem}")
    xs.atomic_write_bytes(dst, raw_text.encode("utf-8"))
    post = xs.validate_text(xs.read_text(dst), strict=True)
    if not post.ok:
        raise ValidationError("重命名写入后校验失败")
    src.unlink()
    return CommandResult(
        data={
            "applied": True,
            "effect_tier": "applied_to_disk",
            "persisted_to_disk": True,
            "old_path": str(src),
            "new_path": str(dst),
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
    src = cfg.resolve_project_file(project)
    if not src.is_file():
        raise UsageError(f"工程不存在: {src}")
    if not apply:
        return CommandResult(
            data={
                "applied": False,
                "effect_tier": "previewed",
                "holders": xs.holder_names(),
                "path": str(src),
                "backup_dir": None,
            },
            text=f"预览删除工程（执行时会自动先备份）: {src}",
        )

    xs.assert_no_holders()
    bdir, _ = xs.backup_file(src, cfg.backup_dir, f"delete_{src.stem}")
    src.unlink()
    return CommandResult(
        data={
            "applied": True,
            "effect_tier": "applied_to_disk",
            "deleted": True,
            "path": str(src),
            "backup_dir": str(bdir),
        },
        text=f"已安全删除工程 {src.name}（删除前备份位于 {bdir}）",
    )
