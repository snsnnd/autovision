"""Ring buffer inspection, pin protection, curation, and isolated replay commands."""

from __future__ import annotations

import json
import re
import shutil
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

from ..buffer_store import (
    IMAGE_EXTENSIONS,
    RingBufferStore,
    compute_params_hash,
    normalize_status,
    sanitize_project_key,
)
from ..config import RuntimeConfig
from ..envelope import CommandResult
from ..errors import ConflictError, UsageError, ValidationError
from .. import xml_store as xs
from ..baseline_store import (
    _read_json_arg,
    baseline_file_path,
    build_baseline_spec,
    delete_baseline,
    evaluate_golden_case,
    infer_status_from_metrics,
    load_baseline,
    save_baseline,
)


def _require_project(project: str | None) -> str:
    text = (project or "").strip()
    if not text:
        raise UsageError("请指定工程名（位置参数或 --project）")
    return text


def buffer_projects(cfg: RuntimeConfig) -> CommandResult:
    """List all projects that currently have ring buffer directories."""
    rows = RingBufferStore.list_projects(cfg)
    lines = [
        (
            f"{r['project']:28s} count={r['total_records']:4d}/{r['max_items']} "
            f"ng={r['ng_count']:3d} ok={r['ok_count']:3d} pinned={r['pinned_count']:3d} "
            f"bytes={r['total_bytes']}"
        )
        for r in rows
    ]
    return CommandResult(
        data={"count": len(rows), "projects": rows},
        text="\n".join(lines) or "(暂无缓冲区记录)",
    )


def buffer_list(
    cfg: RuntimeConfig,
    project: str | None = None,
    *,
    status: str | None = None,
    camera_id: str | None = None,
    pinned: bool | None = None,
    limit: int = 30,
    oldest: bool = False,
) -> CommandResult:
    """List buffered samples for one project, or summarize all buffered projects when omitted."""
    if not project or not project.strip():
        return buffer_projects(cfg)
    store = RingBufferStore(cfg, project)
    res = store.list_records(
        status=status,
        camera_id=camera_id,
        pinned=pinned,
        limit=limit,
        newest_first=not oldest,
    )
    lines = [
        (
            f"缓冲区 [{res['project']}] total={res['total_records']}/{res['max_items']} "
            f"bytes={res['total_bytes']}/{res['max_bytes']} ng={res['ng_count']} ok={res['ok_count']} "
            f"pinned={res['pinned_count']} (显示 {res['returned_count']}/{res['matched_count']})"
        )
    ]
    for r in res["records"]:
        pin_tag = "[PIN]" if r.get("pinned") else "     "
        lines.append(
            f"  {pin_tag} {r['capture_id']} status={r['status']:7s} sync={r['sync_status']:21s} "
            f"cam={r['camera_id']} seq={r.get('source_sequence')} {r['captured_iso']}"
        )
    return CommandResult(data=res, text="\n".join(lines))


def buffer_show(cfg: RuntimeConfig, project: str, capture_id: str) -> CommandResult:
    """Inspect a single ring buffer record with resolved artifact checks."""
    store = RingBufferStore(cfg, _require_project(project))
    rec = store.get_record(capture_id)
    img_path = Path(rec["image_path"]) if rec.get("image_path") else None
    rec["image_exists"] = bool(img_path and img_path.is_file())
    lines = [
        f"capture_id   : {rec['capture_id']}",
        f"project      : {rec['project']} (run_id={rec.get('run_id')})",
        f"camera_id    : {rec['camera_id']} (mode={rec.get('source_mode')})",
        f"status       : {rec['status']} | sync_status={rec['sync_status']}",
        f"source_seq   : {rec.get('source_sequence')} | inspection_id={rec.get('inspection_id')}",
        f"params_hash  : {rec.get('params_hash')}",
        f"pinned       : {rec.get('pinned')} (by={rec.get('pinned_by')})",
        f"image        : {rec.get('image_path')} (exists={rec['image_exists']}, bytes={rec.get('image_bytes')})",
    ]
    return CommandResult(data=rec, text="\n".join(lines))


def buffer_pin(
    cfg: RuntimeConfig,
    project: str,
    capture_id: str,
    *,
    pinned: bool = True,
    pinned_by: str = "user",
    note: str | None = None,
) -> CommandResult:
    """Pin or unpin a buffered sample to protect it from ring eviction."""
    store = RingBufferStore(cfg, _require_project(project))
    res = store.set_pin(capture_id, pinned, pinned_by=pinned_by, note=note)
    rec = res["record"]
    action = "已锁定(pin)" if pinned else "已解锁(unpin)"
    return CommandResult(
        data=res,
        text=f"{action}: {rec['capture_id']} status={rec['status']} pinned={rec['pinned']}",
    )


def buffer_ingest(
    cfg: RuntimeConfig,
    project: str,
    *,
    image: str,
    camera_id: str = "manual",
    status: str = "unknown",
    sync_status: str = "unverified",
    inspection_id: str | None = None,
    source_sequence: int | None = None,
    metrics_json: str | None = None,
    pinned: bool = False,
    note: str | None = None,
    run_id: str | None = None,
) -> CommandResult:
    """Manually ingest an image file into a project's bounded ring buffer."""
    img_path = Path(image).resolve()
    if not img_path.is_file() or img_path.suffix.lower() not in IMAGE_EXTENSIONS:
        raise UsageError(f"无效图像文件: {img_path}")
    metrics: dict[str, Any] = {}
    if metrics_json:
        try:
            parsed = json.loads(metrics_json)
            if not isinstance(parsed, dict):
                raise ValueError("metrics-json must be object")
            metrics = parsed
        except ValueError as exc:
            raise UsageError(f"--metrics-json 解析失败: {exc}") from exc
    store = RingBufferStore(cfg, _require_project(project))
    res = store.ingest(
        image_src=img_path,
        camera_id=camera_id,
        run_id=run_id,
        source_mode="manual_import",
        source_path=str(img_path),
        source_sequence=source_sequence,
        inspection_id=inspection_id,
        sync_status=sync_status,
        params_hash=compute_params_hash(metrics) if metrics else "unknown",
        status=normalize_status(status) if status not in ("ok", "ng", "unknown") else status,
        metrics=metrics,
        note=note,
        pinned=pinned,
        pinned_by="manual" if pinned else None,
    )
    rec = res["record"]
    return CommandResult(
        data=res,
        text=f"已入库: {rec['capture_id']} ({rec['status']}, pinned={rec['pinned']}, total={res['total_records']})",
    )


def buffer_prune(
    cfg: RuntimeConfig,
    project: str,
    *,
    max_items: int | None = None,
    max_bytes: int | None = None,
    clear_unpinned: bool = False,
    only_ok: bool = False,
    apply: bool = False,
) -> CommandResult:
    """Preview or execute unpinned buffer pruning without ever removing pinned records."""
    proj = _require_project(project)
    store = RingBufferStore(cfg, proj)
    summary = store.summary()
    if not apply:
        return CommandResult(
            data={
                "applied": False,
                "effect_tier": "previewed",
                "summary": summary,
                "plan": {
                    "max_items": max_items,
                    "max_bytes": max_bytes,
                    "clear_unpinned": clear_unpinned,
                    "only_ok": only_ok,
                },
            },
            text=(
                f"预览清理 [{proj}]: total={summary['total_records']} pinned={summary['pinned_count']} "
                f"(加 --apply 后执行，pinned 记录永久受保护)"
            ),
        )
    res = store.prune(
        max_items=max_items,
        max_bytes=max_bytes,
        clear_unpinned=clear_unpinned,
        only_ok=only_ok,
    )
    res["applied"] = True
    res["effect_tier"] = "persisted"
    return CommandResult(
        data=res,
        text=(
            f"已清理 [{proj}]: 删除 {res['removed_count']} 条，"
            f"剩余 {res['remaining_count']} 条 (含 pinned={res['pinned_preserved']})"
        ),
    )


_REPLAY_DIR_PROPS = ("图像文件夹路径", "选择路径", "图像目录", "文件夹路径")


def _find_replay_camera_comp(text: str, explicit_comp: str | None) -> tuple[str, str] | None:
    comps = xs.top_component_map(text)
    if explicit_comp:
        if explicit_comp not in comps:
            raise UsageError(f"回放工程中不存在组件: {explicit_comp}")
        own = xs.own_text(comps[explicit_comp])
        for prop in _REPLAY_DIR_PROPS:
            if xs.get_prop(own, prop) is not None:
                return explicit_comp, prop
        raise UsageError(f"组件 {explicit_comp} 未暴露支持的文件夹路径属性 ({', '.join(_REPLAY_DIR_PROPS)})")
    for name, blk in comps.items():
        own = xs.own_text(blk)
        for prop in _REPLAY_DIR_PROPS:
            if xs.get_prop(own, prop) is not None:
                return name, prop
    return None


def buffer_replay(
    cfg: RuntimeConfig,
    project: str,
    capture_ids: list[str] | None = None,
    *,
    status: str | None = None,
    pinned_only: bool = False,
    limit: int = 20,
    camera_comp: str | None = None,
    out_dir: str | None = None,
    execute: bool = False,
    attrs: list[str] | None = None,
    snaps: list[str] | None = None,
    wait: float = 0.0,
    window_mode: str = "minimized",
    apply: bool = False,
) -> CommandResult:
    """Stage buffered frames into an isolated replay workspace, and optionally execute ``host eval``.

    Guarantees production safety:
    - Never writes into ``<bin_dir>/Project`` or production project XMLs.
    - Refuses ``--execute`` if MVPlatform.exe is currently running (ConflictError).
    """
    from . import host as host_dom

    proj = _require_project(project)
    store = RingBufferStore(cfg, proj)

    selected: list[dict[str, Any]] = []
    if capture_ids:
        for cid in capture_ids:
            selected.append(store.get_record(cid))
    else:
        listed = store.list_records(
            status=status,
            pinned=True if pinned_only else None,
            limit=limit,
            newest_first=False,
        )
        selected = listed["records"]

    with_images = [r for r in selected if r.get("image_path") and Path(str(r["image_path"])).is_file()]
    if not with_images:
        raise ValidationError(f"缓冲区 [{proj}] 中没有可用于回放的实体图像记录")

    stamp = time.strftime("%Y%m%d_%H%M%S")
    replay_root = (
        Path(out_dir).resolve()
        if out_dir
        else (cfg.state_dir / "replays" / f"{sanitize_project_key(proj)}_{stamp}").resolve()
    )
    images_dir = replay_root / "images"
    proj_dir = replay_root / "project"
    manifest_path = replay_root / "manifest.json"

    if not apply:
        return CommandResult(
            data={
                "applied": False,
                "effect_tier": "previewed",
                "project": proj,
                "selected_count": len(with_images),
                "capture_ids": [r["capture_id"] for r in with_images],
                "replay_root": str(replay_root),
                "execute": execute,
            },
            text=(
                f"预览隔离回放 [{proj}]: 选中 {len(with_images)} 张缓存图 -> {replay_root} "
                f"(加 --apply 创建隔离回放包{', 并执行离线评测' if execute else ''})"
            ),
        )

    images_dir.mkdir(parents=True, exist_ok=True)
    staged_files: list[dict[str, Any]] = []
    for idx, rec in enumerate(with_images, start=1):
        src = Path(str(rec["image_path"]))
        dst = images_dir / f"{idx:04d}_{rec['capture_id']}{src.suffix.lower()}"
        shutil.copy2(src, dst)
        staged_files.append({
            "index": idx,
            "capture_id": rec["capture_id"],
            "status": rec.get("status"),
            "sync_status": rec.get("sync_status"),
            "params_hash": rec.get("params_hash"),
            "staged_image": str(dst),
        })

    isolated_xml: Path | None = None
    bound_camera: str | None = None
    src_xml = cfg.resolve_template_project_file(proj)
    if src_xml.is_file():
        proj_dir.mkdir(parents=True, exist_ok=True)
        isolated_xml = proj_dir / f"{sanitize_project_key(proj)}_replay.xml"
        doc = xs.ProjectDocument.open(src_xml)
        target_cam = _find_replay_camera_comp(doc.text, camera_comp)
        if target_cam:
            cam_name, cam_prop = target_cam
            doc.set_component_prop(cam_name, cam_prop, str(images_dir))
            bound_camera = f"{cam_name}.{cam_prop}"
        final_text = xs.recalc_verify_len(doc.text)
        report = xs.validate_text(final_text, strict=True)
        if not report.ok:
            raise ValidationError(
                "隔离回放工程静态校验未通过:\n  " + "\n  ".join(report.errors),
                details={"errors": list(report.errors)},
            )
        xs.atomic_write_bytes(isolated_xml, final_text.encode("utf-8"))
    elif camera_comp:
        raise ValidationError(f"未找到源工程 XML ({src_xml})，无法绑定回放相机组件 {camera_comp}")

    manifest = {
        "project": proj,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "replay_root": str(replay_root),
        "images_dir": str(images_dir),
        "isolated_xml": str(isolated_xml) if isolated_xml else None,
        "bound_camera": bound_camera,
        "staged_count": len(staged_files),
        "frames": staged_files,
    }
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    eval_data: dict[str, Any] | None = None
    if execute:
        holders = xs.holder_names()
        if holders:
            raise ConflictError(
                f"当前宿主正在运行 ({', '.join(holders)})，拒绝在生产运行时拉起离线回放以免影响线上进程；请仅使用 --apply 生成隔离包或在空闲时执行 --execute",
                details={"holders": holders, "replay_root": str(replay_root), "manifest": str(manifest_path)},
            )
        if isolated_xml is None:
            raise ValidationError("未找到可执行的源工程 XML，仅已生成离线图像包")
        replay_cfg = replace(cfg, project_dir=proj_dir)
        eval_res = host_dom.host_eval(
            replay_cfg,
            isolated_xml.stem,
            attrs=attrs,
            frames=len(staged_files),
            snaps=snaps,
            wait=wait,
            window_mode=window_mode,
        )
        eval_data = dict(eval_res.data)
        if eval_res.returncode != 0:
            return CommandResult(
                data={**manifest, "applied": True, "effect_tier": "persisted", "eval": eval_data},
                text=f"已生成隔离回放包 ({len(staged_files)} 帧) 但离线回放评测失败:\n{eval_res.text}",
                returncode=eval_res.returncode,
                phase=eval_res.phase,
                error=eval_res.error,
            )

    return CommandResult(
        data={
            **manifest,
            "manifest_path": str(manifest_path),
            "applied": True,
            "effect_tier": "persisted",
            "eval": eval_data,
        },
        text=(
            f"已创建隔离回放包 [{proj}]: {len(staged_files)} 张图 -> {images_dir}"
            + (f" | XML={isolated_xml}" if isolated_xml else "")
            + (" | 已完成隔离 host eval 回放" if eval_data is not None else "")
        ),
    )


def buffer_collage(
    cfg: RuntimeConfig,
    project: str,
    *,
    status: str | None = None,
    pinned_only: bool = False,
    limit: int = 9,
    cols: int = 3,
    cell_width: int = 320,
    cell_height: int = 240,
    out: str | None = None,
) -> CommandResult:
    """Stitch buffered images into a labeled grid contact sheet for rapid multimodal inspection."""
    from PIL import Image, ImageDraw

    if cols <= 0 or limit <= 0 or cell_width < 64 or cell_height < 48:
        raise UsageError("collage 网格与尺寸参数必须为正数且单元格至少 64x48")

    proj = _require_project(project)
    store = RingBufferStore(cfg, proj)
    listed = store.list_records(
        status=status,
        pinned=True if pinned_only else None,
        limit=limit,
        newest_first=True,
    )
    records = [r for r in listed["records"] if r.get("image_path") and Path(str(r["image_path"])).is_file()]
    if not records:
        raise ValidationError(f"缓冲区 [{proj}] 中没有匹配且存在的图像可用于拼图")

    eff_cols = min(cols, len(records))
    rows = (len(records) + eff_cols - 1) // eff_cols
    header_h = 26
    pad = 8
    tile_h = header_h + cell_height
    canvas_w = eff_cols * cell_width + (eff_cols + 1) * pad
    canvas_h = rows * tile_h + (rows + 1) * pad

    sheet = Image.new("RGB", (canvas_w, canvas_h), (24, 26, 32))
    draw = ImageDraw.Draw(sheet)

    badge_colors = {
        "ng": (200, 56, 56),
        "ok": (46, 160, 82),
        "unknown": (196, 140, 36),
    }

    tiles_meta: list[dict[str, Any]] = []
    for idx, rec in enumerate(records):
        row_i = idx // eff_cols
        col_i = idx % eff_cols
        x0 = pad + col_i * (cell_width + pad)
        y0 = pad + row_i * (tile_h + pad)
        st = str(rec.get("status") or "unknown")
        bg = badge_colors.get(st, badge_colors["unknown"])

        draw.rectangle([x0, y0, x0 + cell_width - 1, y0 + header_h - 1], fill=bg)
        pin_mark = "[PIN] " if rec.get("pinned") else ""
        seq_str = f" seq={rec['source_sequence']}" if rec.get("source_sequence") is not None else ""
        label = f"#{idx + 1} {pin_mark}{st.upper()}{seq_str} {rec['capture_id'][-13:]}"
        draw.text((x0 + 6, y0 + 6), label, fill=(255, 255, 255))

        with Image.open(str(rec["image_path"])) as im:
            rgb = im.convert("RGB")
            resampling = getattr(getattr(Image, "Resampling", Image), "BILINEAR", Image.BILINEAR)
            rgb.thumbnail((cell_width, cell_height), resampling)
            ox = x0 + (cell_width - rgb.width) // 2
            oy = y0 + header_h + (cell_height - rgb.height) // 2
            draw.rectangle([x0, y0 + header_h, x0 + cell_width - 1, y0 + tile_h - 1], fill=(12, 14, 18))
            sheet.paste(rgb, (ox, oy))

        tiles_meta.append({
            "index": idx + 1,
            "capture_id": rec["capture_id"],
            "status": st,
            "pinned": bool(rec.get("pinned")),
            "source_sequence": rec.get("source_sequence"),
        })

    out_path = (
        Path(out).resolve()
        if out
        else (store.root / f"collage_{time.strftime('%Y%m%d_%H%M%S')}.png").resolve()
    )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(out_path, format="PNG")
    return CommandResult(
        data={
            "project": proj,
            "path": str(out_path),
            "count": len(records),
            "cols": eff_cols,
            "rows": rows,
            "width": canvas_w,
            "height": canvas_h,
            "tiles": tiles_meta,
        },
        text=f"已生成样本对比网格图 [{proj}]: {len(records)} 帧 ({eff_cols}x{rows}) -> {out_path}",
    )


_MVP_KV_RE = re.compile(r"([A-Za-z_\u4e00-\u9fff][A-Za-z0-9_\u4e00-\u9fff-]*)=([^\s,;]+)")


def _parse_mvp_kv(lines: list[str]) -> dict[str, Any]:
    parsed: dict[str, Any] = {}
    for ln in lines or []:
        for m in _MVP_KV_RE.finditer(ln):
            k, v = m.group(1), m.group(2)
            try:
                parsed[k] = float(v) if ("." in v or "e" in v.lower()) else int(v)
            except ValueError:
                parsed[k] = v
    return parsed


def buffer_baseline_set(
    cfg: RuntimeConfig,
    project: str,
    *,
    capture_ids: list[str] | None = None,
    from_buffer_pinned: bool = False,
    status: str | None = None,
    limit: int = 50,
    spec: str | None = None,
    targets_json: str | None = None,
    script: str | None = None,
    image_attr: str | None = None,
    apply: bool = False,
) -> CommandResult:
    """Bind golden sample images, expected OK/NG status, and numeric/string target rules."""
    proj = _require_project(project)
    payload = build_baseline_spec(
        cfg,
        proj,
        from_buffer_pinned=from_buffer_pinned or (not spec and not capture_ids and not status),
        from_buffer_status=status,
        capture_ids=capture_ids,
        limit=limit,
        spec_json=spec,
        targets_json=targets_json,
        script=script,
        image_attr=image_attr,
    )
    out_path = baseline_file_path(cfg, proj)
    if apply:
        out_path = save_baseline(cfg, proj, payload)

    target_count = sum(len((c.get("expect") or {}).get("targets") or {}) for c in payload["cases"])
    return CommandResult(
        data={
            **payload,
            "path": str(out_path),
            "case_count": len(payload["cases"]),
            "target_rule_count": target_count,
            "applied": bool(apply),
            "effect_tier": "persisted" if apply else "previewed",
        },
        text=(
            f"黄金样本基线({'已保存' if apply else '预览'}) [{proj}]: "
            f"{len(payload['cases'])} 个样本, {target_count} 条期望目标约束 -> {out_path}"
        ),
    )


def buffer_baseline_show(cfg: RuntimeConfig, project: str) -> CommandResult:
    """Inspect the golden sample regression baseline and last run summary for a project."""
    proj = _require_project(project)
    data = load_baseline(cfg, proj)
    path = baseline_file_path(cfg, proj)
    lines = [
        f"黄金基线 [{proj}] cases={len(data['cases'])} evaluator={data.get('evaluator')} -> {path}"
    ]
    for c in data["cases"]:
        exp = c.get("expect") or {}
        targets = exp.get("targets") or {}
        t_desc = ", ".join(f"{k}:{v}" for k, v in targets.items()) or "(无数值目标)"
        lines.append(
            f"  - {c['case_id']} expect={exp.get('status') or '*'} targets=[{t_desc}] img={Path(c['image_path']).name}"
        )
    if data.get("last_run"):
        lr = data["last_run"]
        lines.append(
            f"  最近运行: passed={lr.get('passed_count')}/{lr.get('total_cases')} "
            f"regressed={lr.get('regressed_count')} avg_target_err={lr.get('mean_abs_target_error')}"
        )
    return CommandResult(data={**data, "path": str(path)}, text="\n".join(lines))


def buffer_baseline_del(cfg: RuntimeConfig, project: str, *, apply: bool = False) -> CommandResult:
    """Delete a project's golden sample baseline file (preview unless --apply)."""
    proj = _require_project(project)
    info = delete_baseline(cfg, proj, apply=apply)
    return CommandResult(
        data={**info, "effect_tier": "persisted" if info["deleted"] else ("previewed" if not apply else "noop")},
        text=(
            f"黄金基线删除({'已删除' if info['deleted'] else ('预览' if not apply else '不存在')}) [{proj}]: {info['path']}"
        ),
    )


def buffer_baseline_run(
    cfg: RuntimeConfig,
    project: str,
    *,
    mode: str = "auto",
    script: str | None = None,
    algo: str | None = None,
    libs: str = "BasePackage;PowerCV;",
    image_attr: str | None = None,
    attrs: list[str] | None = None,
    eval_attrs: list[str] | None = None,
    status_attr: str | None = None,
    camera_comp: str | None = None,
    window_mode: str = "minimized",
    metrics_file: str | None = None,
    update_baseline: bool = False,
    apply: bool = False,
    save_history: bool = False,
    timeout: float = 15.0,
) -> CommandResult:
    """Run golden sample regression check against both historical baseline AND expected target values."""
    proj = _require_project(project)
    baseline = load_baseline(cfg, proj)
    evaluator = dict(baseline.get("evaluator") or {})
    eff_script = script or evaluator.get("script")
    eff_algo = algo or evaluator.get("algo")
    eff_image_attr = image_attr or evaluator.get("image_attr")
    norm_mode = (mode or "auto").strip().lower()
    if norm_mode not in ("auto", "script", "host", "native", "metrics"):
        raise UsageError(f"mode 必须为 auto|script|host|native|metrics，收到: {mode}")

    observations: dict[str, tuple[str, dict[str, Any]]] = {}
    exec_mode = "buffer_records"

    if metrics_file or norm_mode == "metrics":
        if not metrics_file:
            raise UsageError("mode=metrics 时需要提供 --metrics-file")
        exec_mode = "metrics_file"
        raw_obs = _read_json_arg(metrics_file, "实测指标 metrics")
        if isinstance(raw_obs, list):
            for row in raw_obs:
                if isinstance(row, dict) and row.get("case_id"):
                    cid = str(row["case_id"])
                    obs_m = dict(row.get("metrics") or {})
                    obs_s = str(row.get("status") or infer_status_from_metrics(obs_m))
                    observations[cid] = (obs_s, obs_m)
        elif isinstance(raw_obs, dict):
            for cid, row in raw_obs.items():
                if isinstance(row, dict):
                    obs_m = dict(row.get("metrics") or {k: v for k, v in row.items() if k != "status"})
                    obs_s = str(row.get("status") or infer_status_from_metrics(obs_m))
                    observations[str(cid)] = (obs_s, obs_m)
        else:
            raise UsageError("--metrics-file 必须为按 case_id 索引的对象或用例数组")
    elif norm_mode == "native" or (norm_mode == "auto" and not eff_script and eff_algo):
        from .. import native_client as nc

        if not eff_algo:
            raise UsageError("mode=native 需要指定 --algo <算子名> 或在基线 evaluator.algo 中配置")
        exec_mode = "native"
        for case in baseline["cases"]:
            cid = case["case_id"]
            ev = nc.eval_sandbox(
                cfg,
                algo_type=str(eff_algo),
                image_path=str(case.get("image_path") or ""),
                params=list(attrs or []),
                libs=libs,
                timeout=max(timeout, 15.0),
            )
            schema_attrs = (ev.get("algo_schema") or {}).get("attributes") or []
            merged_metrics: dict[str, Any] = {a["name"]: a["value"] for a in schema_attrs}
            if status_attr and status_attr in merged_metrics:
                merged_metrics["status"] = merged_metrics[status_attr]
            elif "检测结果" in merged_metrics:
                val = str(merged_metrics["检测结果"]).strip()
                merged_metrics["status"] = "ok" if val in ("通过", "合格", "OK", "ok") else "ng"
            obs_status = infer_status_from_metrics(merged_metrics, script_ok=int(ev.get("frames_sent") or 0) > 0)
            observations[cid] = (obs_status, merged_metrics)
    elif norm_mode == "host" or (norm_mode == "auto" and not eff_script and evaluator.get("mode") == "host"):
        from . import host as host_dom

        exec_mode = "host"
        holders = xs.holder_names()
        if holders:
            raise ConflictError(
                f"当前宿主正在运行 ({', '.join(holders)})，拒绝拉起离线隔离回放以免影响生产进程",
                details={"holders": holders},
            )
        src_xml = cfg.resolve_template_project_file(proj)
        if not src_xml.is_file():
            raise ValidationError(f"mode=host 未找到源工程 XML: {src_xml}")

        # Collect Comp.Attr keys to sample during host_eval
        query_attrs_set: list[str] = []
        seen_q: set[str] = set()
        for k in [*(eval_attrs or []), *([status_attr] if status_attr else [])]:
            if k and k not in seen_q:
                seen_q.add(k)
                query_attrs_set.append(k)
        for case in baseline["cases"]:
            for tkey in (case.get("expect") or {}).get("targets") or {}:
                if "." in tkey and tkey not in seen_q:
                    seen_q.add(tkey)
                    query_attrs_set.append(tkey)
        if not query_attrs_set:
            raise UsageError("mode=host 需要至少一个 `组件.属性` 形式的 target 或传入 --eval-attrs / --status-attr")

        run_root = (cfg.state_dir / "golden_runs" / sanitize_project_key(proj) / time.strftime("%Y%m%d_%H%M%S")).resolve()
        for idx, case in enumerate(baseline["cases"], start=1):
            cid = case["case_id"]
            img_p = Path(str(case.get("image_path") or ""))
            if not img_p.is_file():
                raise ValidationError(f"黄金用例 `{cid}` 图像不存在: {img_p}")
            case_dir = run_root / f"{idx:03d}_{sanitize_project_key(cid)}"
            imgs_dir = case_dir / "images"
            pdir = case_dir / "project"
            imgs_dir.mkdir(parents=True, exist_ok=True)
            pdir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(img_p, imgs_dir / img_p.name)

            doc = xs.ProjectDocument.open(src_xml)
            target_cam = _find_replay_camera_comp(doc.text, camera_comp or evaluator.get("camera_comp"))
            if target_cam is None:
                raise ValidationError(f"工程 `{proj}` 未发现虚拟相机组件，请传 --camera-comp 指定")
            doc.set_component_prop(target_cam[0], target_cam[1], str(imgs_dir))
            final_text = xs.recalc_verify_len(doc.text)
            iso_xml = pdir / f"{sanitize_project_key(proj)}_golden.xml"
            xs.atomic_write_bytes(iso_xml, final_text.encode("utf-8"))

            replay_cfg = replace(cfg, project_dir=pdir)
            ev = host_dom.host_eval(
                replay_cfg,
                iso_xml.stem,
                attrs=query_attrs_set,
                frames=1,
                window_mode=window_mode,
                compact=False,
            )
            raw_frames = ev.data.get("frames") or []
            frame_attrs = dict((raw_frames[0] or {}).get("attrs") or {}) if raw_frames else {}
            merged_metrics: dict[str, Any] = dict(frame_attrs)
            for fk, fv in frame_attrs.items():
                if "." in fk:
                    short_k = fk.split(".", 1)[1]
                    merged_metrics.setdefault(short_k, fv)
            if status_attr and status_attr in frame_attrs:
                merged_metrics["status"] = frame_attrs[status_attr]
            obs_status = infer_status_from_metrics(merged_metrics, script_ok=(ev.returncode == 0))
            observations[cid] = (obs_status, merged_metrics)
    elif eff_script or norm_mode == "script":
        if not eff_script:
            raise UsageError("mode=script 需要指定 --script <c文件名>")
        from . import script as script_dom

        exec_mode = "script"
        for case in baseline["cases"]:
            cid = case["case_id"]
            case_attrs = list(attrs or [])
            if eff_image_attr and case.get("image_path"):
                case_attrs.append(f"{eff_image_attr}={case['image_path']}")
            res = script_dom.script_test(
                cfg,
                eff_script,
                project=proj if cfg.project_dir.joinpath(f"{proj}.xml").is_file() else None,
                attrs=case_attrs,
                timeout=timeout,
                compact=False,
            )
            own_attrs = dict((res.data.get("attributes_after_init") or {}).get("own") or {})
            mvp_kv = _parse_mvp_kv(res.data.get("mvp_logs") or [])
            merged_metrics: dict[str, Any] = {**own_attrs, **mvp_kv}
            script_ok = res.returncode == 0 and (res.data.get("on_image_proc_passed") is not False)
            obs_status = infer_status_from_metrics(merged_metrics, script_ok=script_ok)
            observations[cid] = (obs_status, merged_metrics)
    else:
        store = RingBufferStore(cfg, proj)
        for case in baseline["cases"]:
            cid = case["case_id"]
            try:
                rec = store.get_record(case.get("capture_id") or cid)
                observations[cid] = (str(rec.get("status") or "unknown"), dict(rec.get("metrics") or {}))
            except Exception:
                b_obs = case.get("baseline_observed") or {}
                if b_obs:
                    observations[cid] = (str(b_obs.get("status") or "unknown"), dict(b_obs.get("metrics") or {}))
                else:
                    raise UsageError(
                        f"用例 `{cid}` 无法定位实测来源，请传 --script <c脚本>、--mode host 或 --metrics-file <json>"
                    )

    results: list[dict[str, Any]] = []
    now = time.time()
    for case in baseline["cases"]:
        cid = case["case_id"]
        if cid not in observations:
            results.append(evaluate_golden_case(case, "unknown", {}))
            continue
        obs_status, obs_metrics = observations[cid]
        verdict = evaluate_golden_case(case, obs_status, obs_metrics)
        results.append(verdict)
        if update_baseline and apply:
            case["baseline_observed"] = {
                "status": verdict["observed_status"],
                "metrics": obs_metrics,
                "captured_at": now,
            }

    total = len(results)
    passed = sum(1 for r in results if r["passed"])
    failed = total - passed
    regressed = [r["case_id"] for r in results if r["regression_state"] == "regressed"]
    improved = [r["case_id"] for r in results if r["regression_state"] == "improved"]
    case_errors = [r["mean_abs_target_error"] for r in results if r.get("mean_abs_target_error") is not None]
    mean_err = round(sum(case_errors) / len(case_errors), 6) if case_errors else None

    all_ok = failed == 0 and not regressed
    run_summary = {
        "ran_at": now,
        "exec_mode": exec_mode,
        "script": eff_script,
        "total_cases": total,
        "passed_count": passed,
        "failed_count": failed,
        "regressed_count": len(regressed),
        "improved_count": len(improved),
        "regressed_cases": regressed,
        "improved_cases": improved,
        "mean_abs_target_error": mean_err,
        "ok": all_ok,
    }
    if apply:
        baseline["last_run"] = run_summary
        save_baseline(cfg, proj, baseline)

    if save_history:
        try:
            from ..history_store import HistoryStore

            HistoryStore(cfg).record(
                command="buffer baseline-run",
                argv=["buffer", "baseline-run", proj],
                project=proj,
                returncode=0 if all_ok else 1,
                ok=all_ok,
                effect_tier="persisted" if apply else "read",
                applied=bool(apply),
                duration_ms=0.0,
                output_bytes=0,
                summary=run_summary,
            )
        except Exception:
            pass

    lines = [
        f"黄金样本回归 [{proj}] mode={exec_mode}: passed={passed}/{total} regressed={len(regressed)} improved={len(improved)}"
        + (f" mean_target_err={mean_err}" if mean_err is not None else "")
    ]
    for r in results:
        tag = "PASS" if r["passed"] else "FAIL"
        reg_tag = r["regression_state"]
        failed_targets = [
            f"{t['metric']}({t['reason']})" for t in r["target_checks"] if not t["passed"]
        ]
        detail = f" failed_targets={failed_targets}" if failed_targets else ""
        lines.append(
            f"  [{tag}] {r['case_id']} status={r['observed_status']} (expect={r['expected_status'] or '*'}) [{reg_tag}]{detail}"
        )

    return CommandResult(
        data={
            "project": proj,
            **run_summary,
            "baseline_updated": bool(update_baseline and apply),
            "applied": bool(apply),
            "results": results,
        },
        text="\n".join(lines),
        returncode=0 if all_ok else 1,
        phase="ok" if all_ok else "check",
        error=None if all_ok else f"黄金回归未通过: {failed} 个用例未达标, {len(regressed)} 个用例发生退化",
    )
