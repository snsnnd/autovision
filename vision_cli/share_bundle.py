"""Local handover brief & portable project share bundle (`brief`, `share`, `share-import`)."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import tempfile
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any

from . import blueprint_engine
from . import history_store as hs
from . import memo_store as ms
from . import observability as obs_mod
from . import xml_store as xs
from .config import RuntimeConfig
from .errors import UsageError, ValidationError


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _extract_links(own_xml: str) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for prop_name, _ in xs.props_of(own_xml):
        m = re.search(
            rf"<{re.escape(prop_name)}\b[^>]*>[\s\S]*?<LinkAttr>([\s\S]*?)</LinkAttr>",
            own_xml,
        )
        if m and m.group(1).strip():
            out.append((prop_name, m.group(1).strip()))
    return out


def _extract_routes(comps: dict[str, str]) -> list[tuple[str, str, list[str]]]:
    routes: list[tuple[str, str, list[str]]] = []
    for cname, blk in comps.items():
        if cname == "组件管理器" or cname.startswith("槽位连接线-") or "<创建的组件" in xs.own_text(blk):
            continue
        for slot_name, slot_blk in xs.child_blocks(blk):
            recvs = xs.get_list(xs.own_text(slot_blk), "接收槽位列表")
            if recvs:
                routes.append((cname, slot_name, recvs))
    return routes


def _collect_companion_files(proj_xml: Path) -> list[Path]:
    cdir = proj_xml.with_suffix("")
    if not cdir.is_dir():
        return []
    return sorted(p for p in cdir.rglob("*") if p.is_file())


def _safe_read_persist_plan(cfg: RuntimeConfig, proj_stem: str) -> dict[str, Any] | None:
    from .domains import runtime as rt_dom

    plan_file = rt_dom.persist_plan_path(cfg, proj_stem)
    if not plan_file.is_file():
        return None
    try:
        raw = json.loads(plan_file.read_text(encoding="utf-8-sig"))
        return raw if isinstance(raw, dict) else None
    except (OSError, ValueError):
        return None


def build_project_brief(
    cfg: RuntimeConfig,
    project: str,
    *,
    goal: str | None = None,
    history_limit: int = 10,
    exclude_op_prefixes: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Generate a handover & onboarding Markdown briefing fusing topology, memos, and recent history."""
    proj_path = cfg.resolve_project_file(project)
    if not proj_path.is_file():
        raise UsageError(f"工程不存在: {proj_path}")
    text = xs.read_text(proj_path)
    report = xs.validate_text(text, strict=True)
    comps = xs.top_component_map(text)
    mgr = comps.get("组件管理器", "")
    libs = xs.get_list(mgr, "已使用的库文件") if mgr else []
    canvas = xs.get_list(mgr, "工程界面的组件") if mgr else []

    obs = obs_mod.analyze_project_observability(cfg, proj_path.stem)
    routes = _extract_routes(comps)
    companion_paths = _collect_companion_files(proj_path)
    cdir = proj_path.with_suffix("")
    companion_rels = [p.relative_to(cdir).as_posix() for p in companion_paths]

    memos = ms.list_memos(cfg, project=proj_path.stem, include_global=True, limit=50)
    raw_events = hs.query_events(
        cfg,
        project=proj_path.stem,
        limit=max(1, history_limit * 3) if exclude_op_prefixes else max(1, history_limit),
    )
    if exclude_op_prefixes:
        recent_events = [
            ev for ev in raw_events if not str(ev.get("op") or "").startswith(exclude_op_prefixes)
        ][: max(1, history_limit)]
    else:
        recent_events = raw_events
    pending_persist = _safe_read_persist_plan(cfg, proj_path.stem)

    env_bindings: list[dict[str, str]] = []
    detectors_md: list[str] = []
    auto_notes: list[str] = []

    for name, blk in comps.items():
        if name == "组件管理器" or name.startswith("槽位连接线-"):
            continue
        own = xs.own_text(blk)
        if "<创建的组件" in own:
            continue
        props = dict(xs.props_of(own))
        for env_key in ("图像文件夹路径", "串口号", "端口", "本地端口", "服务端IP", "目标IP", "组件描述文件", "组件源代码文件", "源码文件"):
            if env_key in props and props[env_key]:
                env_bindings.append({"component": name, "property": env_key, "value": props[env_key]})

        if "<图像处理对象列表" in own:
            tools = xs.get_list(own, "图像处理对象列表")
            tool_lines = []
            for t in tools:
                t_own = xs.own_text(comps.get(t, ""))
                t_props = dict(xs.props_of(t_own))
                links = _extract_links(t_own)
                key_kv = [
                    f"{k}={v}"
                    for k, v in t_props.items()
                    if k in ("区域位置", "图像源", "合格分数", "中心均值", "均值范围", "最小边缘强度", "边缘平滑强度", "组件源代码文件")
                ]
                link_txt = "; ".join(f"{pk} <- {ps}" for pk, ps in links)
                if links:
                    auto_notes.append(f"`{t}` 依赖上游链接：{link_txt}，替换上游或调参时注意保持兼容。")
                tool_lines.append(
                    f"  - `{t}`: {', '.join(key_kv) or '(默认参数)'}"
                    + (f" | LinkAttr: {link_txt}" if link_txt else "")
                )
            detectors_md.append(
                f"- **`{name}`**（{len(tools)} 个算法工具）\n" + ("\n".join(tool_lines) if tool_lines else "  - （透传/无工具）")
            )

        if name.startswith("检测结果综合-") and props.get("输入槽位个数"):
            auto_notes.append(
                f"`{name}` 配置 `输入槽位个数={props['输入槽位个数']}`、`等待所有输入={props.get('等待所有输入', 'true')}`，"
                "增删上游检测分支须同步调整槽位个数。"
            )

    if any(b["property"] == "图像文件夹路径" for b in env_bindings):
        auto_notes.append("虚拟相机图像文件夹绑定了本机路径，跨环境运行须核对或替换为新机图像目录。")
    if not any("WebApi" in lib for lib in libs):
        auto_notes.append("工程未启用 `WebApi` 库，运行时在线监控或 `collect` 需先启用 `WebApi服务`。")
    if pending_persist and isinstance(pending_persist.get("pairs"), dict) and pending_persist["pairs"]:
        auto_notes.append(
            f"当前存在 {len(pending_persist['pairs'])} 项在线已调但尚未写回 XML 的待固化参数（`.state/persist_plans/{proj_path.stem}.json`），"
            "注意在 `host stop` 固化或核对。"
        )

    mermaid_lines = ["```mermaid", "flowchart LR"]
    edge_id = 0
    for src_comp, src_slot, recvs in routes:
        for recv in recvs:
            dst_comp, dst_slot = recv.split(":", 1) if ":" in recv else (recv, "")
            edge_id += 1
            s_node = re.sub(r"[^0-9A-Za-z_\u4e00-\u9fff]", "_", src_comp)
            d_node = re.sub(r"[^0-9A-Za-z_\u4e00-\u9fff]", "_", dst_comp)
            mermaid_lines.append(f'    {s_node}["{src_comp}"] -->|"{src_slot} -> {dst_slot}"| {d_node}["{dst_comp}"]')
    if edge_id == 0:
        mermaid_lines.append(f'    P["{proj_path.stem} (暂无连线)"]')
    mermaid_lines.append("```")

    lines = [
        f"# 项目交接与经验简报：{proj_path.stem}",
        "",
        "## 1. 工程总览",
        f"- **工程名**：`{proj_path.stem}`",
        f"- **静态校验**：`{'PASS' if report.ok else 'FAIL'}`（errors={len(report.errors)}, warnings={len(report.warnings)}）",
        f"- **使用组件库**：`{', '.join(libs) or '(无)'}`",
        f"- **画布组件（{len(canvas)}）**：`{', '.join(canvas) or '(无)'}`",
        f"- **伴生脚本/模板（{len(companion_rels)}）**：`{', '.join(companion_rels) or '(无)'}`",
    ]
    if goal and goal.strip():
        lines.append(f"- **业务目标**：{goal.strip()}")

    lines.extend([
        "",
        "## 2. 经验笔记与踩坑提醒（来自 `memo`）",
    ])
    if memos:
        for m in memos:
            pin = "[置顶] " if m.get("pinned") else ""
            scope = m.get("project") or "全局"
            key_lbl = f" (`{m['key']}`)" if m.get("key") else ""
            lines.append(f"- {pin}**[{m['tag']}]** ({scope}){key_lbl}: {m['text']}")
    else:
        lines.append("- （暂无人工/Agent 经验笔记，可用 `python -m vision_cli memo set --project "
                     f"{proj_path.stem} --tag warning --text \"...\"` 补充）")

    lines.extend([
        "",
        "## 3. 数据流拓扑",
        *mermaid_lines,
        "",
        "## 4. 检测器工具链与参数摘要",
        *(detectors_md or ["- （当前工程无图像检测器工具链）"]),
        "",
        "## 5. 结构注意点与跨环境依赖",
        *([f"- {n}" for n in auto_notes] or ["- （无额外结构特殊约束）"]),
    ])

    if env_bindings:
        lines.extend(["", "| 组件 | 环境依赖属性 | 当前值 |", "|---|---|---|"])
        for b in env_bindings:
            lines.append(f"| `{b['component']}` | `{b['property']}` | `{b['value']}` |")

    lines.extend([
        "",
        "## 6. 当前项目状态与最近操作轨迹（来自 `history`）",
        f"- **推荐心跳指标**：`{obs['monitor_profile'].get('heartbeat_attr') or '(待定)'}`",
        f"- **待固化在线调参项**：`{len((pending_persist or {}).get('pairs') or {})}`",
    ])
    if recent_events:
        lines.append("")
        lines.append("| 时间 | 操作 | 状态 | 变更 | 摘要 |")
        lines.append("|---|---|---|---|---|")
        for ev in recent_events:
            status_str = "OK" if ev.get("ok") else f"ERR({ev.get('returncode')})"
            mut_str = ev.get("effect_tier") or ("yes" if ev.get("mutating") else "no")
            detail = ev.get("error") or " ".join((ev.get("argv") or [])[:5])
            lines.append(f"| {ev.get('ts', '-')} | `{ev.get('op', '-')}` | {status_str} | {mut_str} | {detail} |")
    else:
        lines.append("- （暂无历史调用记录）")

    lines.extend([
        "",
        "## 7. 快速上手与排查命令",
        "```powershell",
        f"python -m vision_cli onboard --project {proj_path.stem} --lite --min-json",
        f"python -m vision_cli diagnose {proj_path.stem} --live --compact --json",
        f"python -m vision_cli memo list --project {proj_path.stem} --json",
        f"python -m vision_cli history list --project {proj_path.stem} --limit 10 --json",
        "```",
    ])
    markdown = "\n".join(lines) + "\n"

    return {
        "project": proj_path.stem,
        "path": str(proj_path),
        "validation_ok": report.ok,
        "libraries": libs,
        "companion_files": companion_rels,
        "memos": memos,
        "memo_count": len(memos),
        "recent_events": recent_events,
        "recent_events_count": len(recent_events),
        "env_bindings": env_bindings,
        "pending_persist_pairs": dict((pending_persist or {}).get("pairs") or {}),
        "monitor_heartbeat": obs["monitor_profile"].get("heartbeat_attr"),
        "markdown": markdown,
    }


def export_share_bundle(
    cfg: RuntimeConfig,
    project: str,
    *,
    out: str | None = None,
    zip_output: bool = False,
    goal: str | None = None,
    history_limit: int = 15,
    exclude_op_prefixes: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Export a self-contained portable project share directory (and optional `.zip`)."""
    proj_path = cfg.resolve_project_file(project)
    brief = build_project_brief(
        cfg,
        proj_path.stem,
        goal=goal,
        history_limit=history_limit,
        exclude_op_prefixes=exclude_op_prefixes,
    )
    if not brief["validation_ok"]:
        rep = xs.validate_text(xs.read_text(proj_path), strict=True)
        raise ValidationError("导出分享包前严格校验未通过:\n  " + "\n  ".join(rep.errors))

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    want_zip = bool(zip_output or (out and str(out).lower().endswith(".zip")))
    if out:
        target_p = Path(out).resolve()
        bundle_dir = target_p.with_suffix("") if want_zip and target_p.suffix.lower() == ".zip" else target_p
        zip_path = target_p if want_zip else None
    else:
        bundle_dir = (cfg.state_dir / "shares" / f"{proj_path.stem}_{stamp}").resolve()
        zip_path = bundle_dir.with_suffix(".zip") if want_zip else None

    if bundle_dir.exists():
        shutil.rmtree(bundle_dir)
    bundle_dir.mkdir(parents=True, exist_ok=True)

    # 1. Project XML
    dst_xml = bundle_dir / proj_path.name
    shutil.copy2(proj_path, dst_xml)

    # 2. Companion files (.c, .h, .mem, etc.)
    cdir = proj_path.with_suffix("")
    comp_dir_out = bundle_dir / "companion"
    companion_copied: list[str] = []
    if cdir.is_dir():
        shutil.copytree(cdir, comp_dir_out, dirs_exist_ok=True)
        companion_copied = sorted(p.relative_to(comp_dir_out).as_posix() for p in comp_dir_out.rglob("*") if p.is_file())

    # 3. Declarative blueprint.json (best-effort)
    has_blueprint = False
    try:
        bp_dict = blueprint_engine.export_project_blueprint(cfg, proj_path.stem, full=False)
        (bundle_dir / "blueprint.json").write_text(
            json.dumps(bp_dict, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        has_blueprint = True
    except Exception:
        pass

    # 4. Semantic memos & recent state/history
    memos_payload = {
        "project": proj_path.stem,
        "exported_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "memos": brief["memos"],
    }
    (bundle_dir / "memos.json").write_text(
        json.dumps(memos_payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    history_payload = {
        "project": proj_path.stem,
        "pending_persist_pairs": brief["pending_persist_pairs"],
        "recent_events": brief["recent_events"],
    }
    (bundle_dir / "history_recent.json").write_text(
        json.dumps(history_payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    # 5. Handover briefing
    (bundle_dir / "BRIEF.md").write_text(brief["markdown"], encoding="utf-8")

    # 6. Checksums & share_manifest.json
    checksums: dict[str, str] = {}
    for fpath in sorted(p for p in bundle_dir.rglob("*") if p.is_file() and p.name != "share_manifest.json"):
        rel = fpath.relative_to(bundle_dir).as_posix()
        checksums[rel] = _sha256_file(fpath)

    manifest = {
        "schema_version": 1,
        "project": proj_path.stem,
        "xml_file": proj_path.name,
        "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "libraries": brief["libraries"],
        "companion_files": companion_copied,
        "has_blueprint": has_blueprint,
        "memo_count": brief["memo_count"],
        "recent_events_count": brief["recent_events_count"],
        "env_bindings": brief["env_bindings"],
        "checksums": checksums,
        "import_cmd": f"python -m vision_cli project share-import \"{bundle_dir}\" --apply --json",
    }
    (bundle_dir / "share_manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    final_zip: str | None = None
    if zip_path is not None:
        zip_path.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for fpath in sorted(p for p in bundle_dir.rglob("*") if p.is_file()):
                zf.write(fpath, fpath.relative_to(bundle_dir).as_posix())
        final_zip = str(zip_path)

    return {
        "project": proj_path.stem,
        "bundle_dir": str(bundle_dir),
        "zip_path": final_zip,
        "brief_path": str(bundle_dir / "BRIEF.md"),
        "manifest_path": str(bundle_dir / "share_manifest.json"),
        "file_count": len(checksums) + 1,
        "companion_files": companion_copied,
        "memo_count": brief["memo_count"],
        "has_blueprint": has_blueprint,
    }


def _safe_extract_zip(zip_file: Path, dest_dir: Path) -> None:
    root_resolved = dest_dir.resolve()
    with zipfile.ZipFile(zip_file, "r") as zf:
        for info in zf.infolist():
            member_path = (dest_dir / info.filename).resolve()
            if member_path != root_resolved and root_resolved not in member_path.parents:
                raise ValidationError(f"压缩包内存在越界路径: {info.filename!r}")
        zf.extractall(dest_dir)


def import_share_bundle(
    cfg: RuntimeConfig,
    source: str,
    *,
    as_name: str | None = None,
    overwrite: bool = False,
    with_memos: bool = True,
    apply: bool = False,
) -> dict[str, Any]:
    """Validate and import a portable share directory or `.zip` into `cfg.project_dir`."""
    from .domains.project import _backup_companion_dir

    src_path = Path(source).resolve()
    if not src_path.exists():
        raise UsageError(f"分享包路径不存在: {src_path}")

    with tempfile.TemporaryDirectory() as tmp_dir:
        if src_path.is_file():
            if src_path.suffix.lower() != ".zip":
                raise UsageError(f"不支持的分享包文件格式: {src_path}（需要目录或 .zip）")
            bundle_root = Path(tmp_dir) / "extracted"
            bundle_root.mkdir(parents=True, exist_ok=True)
            _safe_extract_zip(src_path, bundle_root)
        else:
            bundle_root = src_path

        manifest_p = bundle_root / "share_manifest.json"
        if not manifest_p.is_file():
            raise ValidationError(f"分享包缺少 share_manifest.json: {bundle_root}")
        try:
            manifest = json.loads(manifest_p.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as exc:
            raise ValidationError(f"解析 share_manifest.json 失败: {exc}") from exc

        checksums = manifest.get("checksums")
        if not isinstance(checksums, dict) or not checksums:
            raise ValidationError("share_manifest.json 缺少有效的 checksums 清单")

        for rel, expected_hash in checksums.items():
            fp = (bundle_root / rel).resolve()
            if fp != bundle_root.resolve() and bundle_root.resolve() not in fp.parents:
                raise ValidationError(f"清单包含非法越界路径: {rel!r}")
            if not fp.is_file():
                raise ValidationError(f"分享包缺失声明文件: {rel}")
            actual = _sha256_file(fp)
            if actual.lower() != str(expected_hash).lower():
                raise ValidationError(f"文件校验和不一致 ({rel}): 预期 {expected_hash}, 实际 {actual}")

        xml_name = str(manifest.get("xml_file") or f"{manifest.get('project', '')}.xml")
        src_xml = bundle_root / xml_name
        if not src_xml.is_file():
            raise ValidationError(f"分享包缺少工程 XML: {xml_name}")
        raw_text = xs.read_text(src_xml)
        report = xs.validate_text(raw_text, strict=True)
        if not report.ok:
            raise ValidationError("分享包内工程 XML 严格校验失败:\n  " + "\n  ".join(report.errors))

        target_proj = (as_name or str(manifest.get("project") or src_xml.stem)).strip()
        dst_xml = cfg.resolve_project_file(target_proj)
        if dst_xml.exists() and not overwrite:
            raise UsageError(f"目标工程已存在: {dst_xml}（如需覆盖请传 --overwrite 或用 --as 指定新名称）")

        comp_src = bundle_root / "companion"
        comp_files = (
            sorted(p.relative_to(comp_src).as_posix() for p in comp_src.rglob("*") if p.is_file())
            if comp_src.is_dir()
            else []
        )

        memos_list: list[dict[str, Any]] = []
        memos_p = bundle_root / "memos.json"
        if with_memos and memos_p.is_file():
            try:
                m_raw = json.loads(memos_p.read_text(encoding="utf-8-sig"))
                if isinstance(m_raw, dict) and isinstance(m_raw.get("memos"), list):
                    memos_list = [dict(x) for x in m_raw["memos"] if isinstance(x, dict)]
            except (OSError, ValueError):
                pass

        if not apply:
            return {
                "applied": False,
                "effect_tier": "previewed",
                "persisted_to_disk": False,
                "holders": xs.holder_names(),
                "source": str(src_path),
                "source_project": manifest.get("project"),
                "project": dst_xml.stem,
                "target_path": str(dst_xml),
                "companion_files": comp_files,
                "memos_count": len(memos_list),
                "validation_ok": True,
                "backup_dir": None,
            }

        xs.assert_no_holders()
        backup_dir: str | None = None
        if dst_xml.is_file():
            bdir, _ = xs.backup_file(dst_xml, cfg.backup_dir, f"pre_share_import_{dst_xml.stem}")
            _backup_companion_dir(dst_xml, bdir)
            backup_dir = str(bdir)

        xs.atomic_write_bytes(dst_xml, raw_text.encode("utf-8"))
        if comp_src.is_dir():
            shutil.copytree(comp_src, dst_xml.with_suffix(""), dirs_exist_ok=True)
        post = xs.validate_text(xs.read_text(dst_xml), strict=True)
        if not post.ok:
            raise ValidationError("导入写盘后工程严格校验失败:\n  " + "\n  ".join(post.errors))

        memo_outcome = {"imported": 0, "updated": 0, "skipped": 0}
        if with_memos and memos_list:
            memo_outcome = ms.import_memos(cfg, memos_list, target_project=dst_xml.stem)

        return {
            "applied": True,
            "effect_tier": "applied_to_disk",
            "persisted_to_disk": True,
            "source": str(src_path),
            "source_project": manifest.get("project"),
            "project": dst_xml.stem,
            "path": str(dst_xml),
            "companion_files": comp_files,
            "memo_import": memo_outcome,
            "backup_dir": backup_dir,
        }
