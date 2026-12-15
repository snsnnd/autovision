"""Parser registration for discovery commands (split from cli.build_parser)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from ..errors import UsageError, ValidationError
from . import CommandContext

TUNE_RUNS_LIST_SUMMARY = "列出 <state_dir>/tune_runs 下的运行记录摘要（支持 --kind/--limit）"
TUNE_RUNS_SHOW_SUMMARY = "查看单次 tune 运行记录的 manifest 与 report（支持 --compact）"
TUNE_RUNS_COMPARE_SUMMARY = "对比两次 tune 运行记录的参数/目标/指标/最佳结果差异"
TUNE_RUNS_TREND_SUMMARY = "按时间顺序汇总 tune 运行趋势并给出相邻运行简单增量"
TUNE_RUNS_REPORT_SUMMARY = "生成单次 tune 运行的 Markdown/JSON 报告（--out 原子写文件）"
TUNE_RUN_KINDS = ("auto-tune", "bench", "live-tune", "isolated-tune")
DEFAULT_TUNE_RUN_LIMIT = 20


def _auto_tune_parser_strategy_choices() -> list[str]:
    """Parser choices without importing the heavy ``algo`` domain.

    The base order mirrors ``algo._AUTO_TUNE_STRATEGIES``; ``gp`` is only
    advertised when the lightweight search module actually exposes it.
    """
    from ..search_strategies import STRATEGIES

    choices = [
        "grid",
        "coordinate",
        "random",
        "tpe",
        "bayesian",
        "evolution",
    ]
    if "gp" in STRATEGIES:
        choices.append("gp")
    choices.extend(["successive_halving", "hyperband"])
    return choices


def _tune_runs_dir(cfg: Any) -> Path:
    from .. import tune_run_store

    return Path(cfg.state_dir) / tune_run_store.RUNS_DIRNAME


def _validate_tune_run_id(run_id: str) -> str:
    """Reject separators, traversal and any non-single-component run id."""
    text = str(run_id or "").strip()
    if not text:
        raise UsageError("run_id 不能为空")
    if text in (".", "..") or "\x00" in text or "/" in text or "\\" in text:
        raise UsageError(f"非法 run_id: {run_id!r}")
    candidate = Path(text)
    if candidate.is_absolute() or candidate.name != text:
        raise UsageError(f"非法 run_id: {run_id!r}")
    return text


def _read_tune_run_json(path: Path) -> dict[str, Any]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValidationError(f"运行记录 JSON 不可读: {path}: {exc}") from exc
    try:
        payload = json.loads(text)
    except ValueError as exc:
        raise ValidationError(f"运行记录 JSON 解析失败: {path}: {exc}") from exc
    if not isinstance(payload, dict):
        raise ValidationError(f"运行记录 JSON 不是对象: {path}")
    return payload


def _run_summary(
    manifest: dict[str, Any],
    report: dict[str, Any] | None,
    fallback_run_id: str = "",
) -> dict[str, Any]:
    metrics = manifest.get("metrics")
    metrics = metrics if isinstance(metrics, dict) else {}
    results = (report or {}).get("results")
    results = results if isinstance(results, list) else []
    candidates = metrics.get("candidates")
    if candidates is None:
        candidates = metrics.get("cases")
    if candidates is None:
        candidates = len(results)
    valid = metrics.get("valid")
    if valid is None:
        valid = metrics.get("ok")
    best = metrics.get("best_params")
    best_score = metrics.get("best_score")
    metric_best = metrics.get("best")
    if isinstance(metric_best, dict):
        if best is None:
            best = metric_best.get("params")
        if best_score is None:
            best_score = metric_best.get("score")
    if best is None and results:
        for row in results:
            if isinstance(row, dict) and row.get("best"):
                best = row.get("params")
                best_score = row.get("score")
                break
    return {
        "run_id": manifest.get("run_id") or fallback_run_id,
        "kind": manifest.get("kind"),
        "created_at": manifest.get("created_at"),
        "status": manifest.get("status"),
        "algo": manifest.get("algo"),
        "duration_ms": manifest.get("duration_ms"),
        "candidates": candidates,
        "cases": metrics.get("cases"),
        "valid": valid,
        "best": best,
        "best_score": best_score,
    }


def _summary_text(row: dict[str, Any]) -> str:
    return (
        f"{row.get('run_id')} kind={row.get('kind')} status={row.get('status')} "
        f"algo={row.get('algo')} candidates={row.get('candidates')} "
        f"best={row.get('best')} duration_ms={row.get('duration_ms')}"
    )


def algo_tune_runs_list(
    cfg: Any,
    *,
    limit: int = DEFAULT_TUNE_RUN_LIMIT,
    kind: str | None = None,
) -> Any:
    """List immutable tune/bench run summaries newest-first (read-only)."""
    from ..envelope import CommandResult

    try:
        limit_value = int(limit)
    except (TypeError, ValueError) as exc:
        raise UsageError("--limit 必须是整数") from exc
    if limit_value < 0:
        raise UsageError("--limit 不能为负数")
    kind_value = str(kind or "").strip() or None
    if kind_value is not None and kind_value not in TUNE_RUN_KINDS:
        raise UsageError(f"--kind 可选 {'/'.join(TUNE_RUN_KINDS)}")

    runs_dir = _tune_runs_dir(cfg)
    rows: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    if runs_dir.is_dir():
        entries = sorted(
            (p for p in runs_dir.iterdir() if p.is_dir()),
            key=lambda p: p.name,
            reverse=True,
        )
        for entry in entries:
            if len(rows) >= limit_value:
                break
            manifest_path = entry / "manifest.json"
            if not manifest_path.is_file():
                skipped.append({"run_id": entry.name, "error": "缺少 manifest.json"})
                continue
            try:
                manifest = _read_tune_run_json(manifest_path)
            except ValidationError as exc:
                skipped.append({"run_id": entry.name, "error": str(exc)})
                continue
            if kind_value is not None and str(manifest.get("kind") or "") != kind_value:
                continue
            report: dict[str, Any] | None = None
            report_path = entry / "report.json"
            if report_path.is_file():
                try:
                    report = _read_tune_run_json(report_path)
                except ValidationError as exc:
                    skipped.append(
                        {"run_id": entry.name, "error": f"report.json: {exc}"}
                    )
            rows.append(_run_summary(manifest, report, entry.name))

    lines = [_summary_text(row) for row in rows]
    return CommandResult(
        data={
            "runs_dir": str(runs_dir),
            "count": len(rows),
            "limit": limit_value,
            "kind": kind_value,
            "runs": rows,
            "skipped": skipped,
        },
        text="\n".join(lines) if lines else "(暂无 tune run 记录)",
    )


def algo_tune_runs_show(
    cfg: Any,
    run_id: str,
    *,
    compact: bool = False,
) -> Any:
    """Read one run directory's manifest/report without modifying or deleting it."""
    from ..envelope import CommandResult

    run_id_value = _validate_tune_run_id(run_id)
    runs_dir = _tune_runs_dir(cfg)
    run_dir = (runs_dir / run_id_value).resolve()
    if run_dir.parent != runs_dir.resolve():
        raise UsageError(f"非法 run_id（越界路径）: {run_id!r}")
    if not run_dir.is_dir():
        raise UsageError(f"tune run 不存在: {run_id_value}")
    manifest_path = run_dir / "manifest.json"
    if not manifest_path.is_file():
        raise UsageError(f"tune run 缺少 manifest.json: {run_id_value}")
    manifest = _read_tune_run_json(manifest_path)
    report: dict[str, Any] | None = None
    report_path = run_dir / "report.json"
    if report_path.is_file():
        report = _read_tune_run_json(report_path)

    if compact:
        summary = _run_summary(manifest, report, run_id_value)
        results = (report or {}).get("results")
        data = {
            **summary,
            "run_dir": str(run_dir),
            "command": manifest.get("command"),
            "args": manifest.get("args") or {},
            "metrics": manifest.get("metrics") or {},
            "results_count": len(results) if isinstance(results, list) else 0,
        }
        text = _summary_text(summary) + f" results={data['results_count']}"
    else:
        data = {
            "run_id": manifest.get("run_id") or run_id_value,
            "run_dir": str(run_dir),
            "manifest": manifest,
            "report": report,
        }
        results = (report or {}).get("results")
        text = (
            f"tune run {data['run_id']}: kind={manifest.get('kind')} "
            f"status={manifest.get('status')} algo={manifest.get('algo')} "
            f"duration_ms={manifest.get('duration_ms')} "
            f"results={len(results) if isinstance(results, list) else 0}"
        )
    return CommandResult(data=data, text=text)


def algo_tune_runs_compare(cfg: Any, run_a: str, run_b: str) -> Any:
    """Compare two immutable run records without modifying either one."""
    from .. import tune_analytics
    from ..envelope import CommandResult

    data = tune_analytics.compare_runs(cfg, run_a, run_b)
    return CommandResult(data=data, text=tune_analytics.compare_text(data))


def algo_tune_runs_trend(
    cfg: Any,
    *,
    algo: str | None = None,
    kind: str | None = None,
    limit: int = DEFAULT_TUNE_RUN_LIMIT,
) -> Any:
    """Return chronological run summaries and consecutive deltas (read-only)."""
    from .. import tune_analytics
    from ..envelope import CommandResult

    data = tune_analytics.trend_runs(cfg, algo=algo, kind=kind, limit=limit)
    return CommandResult(data=data, text=tune_analytics.trend_text(data))


def algo_tune_runs_report(
    cfg: Any,
    run_id: str,
    *,
    out: str | None = None,
    baseline_run: str | None = None,
) -> Any:
    """Render one run as Markdown/JSON; ``--out`` writes atomically elsewhere."""
    from .. import tune_analytics
    from ..envelope import CommandResult

    data = tune_analytics.build_report(cfg, run_id, baseline_run_id=baseline_run)
    if out:
        path = tune_analytics.write_report_file(cfg, out, data["markdown"])
        data = {**data, "out": str(path)}
        text = f"报告已写入 {path}"
    else:
        text = data["markdown"]
    return CommandResult(data=data, text=text)


def register(sub: argparse._SubParsersAction, common: argparse.ArgumentParser, ctx: CommandContext) -> None:
    doctor_dom = ctx.domain("doctor")
    onboard_dom = ctx.domain("onboard")
    algo_dom = ctx.domain("algo")

    # doctor
    p = sub.add_parser("doctor", parents=[common], help="检查运行环境、DLL 与工程持有进程（支持 --repair-webapi）")
    p.add_argument("--repair-webapi", dest="repair_webapi", action="store_true", help="扫描/校验并补充缺失的 Com_dll/WebApi.dll（默认预览，加 --apply 落盘）")
    p.add_argument("--source", help="配合 --repair-webapi 显式指定 WebApi.dll 源路径")
    p.add_argument("--native-probe", dest="native_probe", action="store_true",
                   help="显式连接 18066 并执行原生 probe（默认只做文件/端口轻量检查，不初始化内核）")
    p.add_argument("--apply", action="store_true")
    # Optional subcommand; bare ``doctor`` and ``--repair-webapi`` keep working.
    doctor_sub = p.add_subparsers(dest="doctor_action")
    session_p = doctor_sub.add_parser(
        "session", parents=[common],
        help="只读诊断当前用户会话/完整性级别/窗口站/OpenSSH/宿主是否同会话",
    )
    session_p.set_defaults(
        op="doctor.session",
        handler=lambda a: doctor_dom.doctor_session(ctx.cfg(a)),
    )
    p.set_defaults(op="doctor", handler=lambda a: (
        doctor_dom.doctor_repair_webapi(ctx.cfg(a), source=a.source, apply=a.apply)
        if getattr(a, "repair_webapi", False)
        else doctor_dom.doctor(ctx.cfg(a), native_probe=getattr(a, "native_probe", False))
    ))
    # onboard & recipe (Agent self-bootstrapping & copy-paste workflows)
    p = sub.add_parser("onboard", parents=[common], help="Agent 首轮自举：环境/宿主/缓冲区态势 + 规则与可执行工作流剧本")
    p.add_argument("--task", choices=list(ctx.specs.VALID_TASKS), help="仅展开指定任务配方")
    p.add_argument("--project", help="预填入脚本与工作流的目标工程名")
    p.add_argument("--compact", action="store_true", help="精简返回摘要")
    p.add_argument("--lite", action="store_true", help="极简态势心跳（仅返回运行状态与 next_actions，< 400 B）")
    p.set_defaults(op="onboard", handler=lambda a: onboard_dom.onboard(
        ctx.cfg(a), task=a.task, project=a.project, compact=a.compact, lite=a.lite
    ))

    p = sub.add_parser("recipe", parents=[common], help="按场景获取可直接执行的最小 CLI 工作流配方，可导出/执行为 flow")
    p.add_argument("task", choices=list(ctx.specs.VALID_TASKS), help="任务类型：build|script|tune|collect|debug|field")
    p.add_argument("--project", help="预填入配方的工程名")
    p.add_argument("--flow", action="store_true", help="在 data.flow 返回同一配方的可编辑 flow 规格")
    p.add_argument("--export", metavar="PATH", help="将 flow 规格原子写出到指定 JSON 路径")
    p.add_argument("--run", action="store_true", help="通过 flow 执行该配方；未传 --apply 时保持预览")
    p.add_argument("--var", action="append", dest="vars", help="覆盖/注入 flow 变量 KEY=VALUE（可多次传入）")
    p.add_argument("--apply", action="store_true", help="向支持 --apply 的步骤注入 --apply，并启用需显式确认的步骤")
    p.add_argument("--strict-plan", dest="strict_plan", action="store_true", help="配合 --run：执行前严格校验 flow 计划")
    p.add_argument("--problems-only", "--errors-only", dest="problems_only", action="store_true",
                   help="配合 --run：只返回失败步骤与精简问题摘要")
    p.set_defaults(op="recipe", handler=lambda a: onboard_dom.recipe(
        ctx.cfg(a), a.task, project=a.project, flow=a.flow, export=a.export, run=a.run,
        vars_list=a.vars, apply=a.apply, strict_plan=a.strict_plan, problems_only=a.problems_only,
    ))
    # catalog
    cat_p = sub.add_parser("catalog", parents=[common], help="扫描可用组件与脚本类型目录")
    cat_sub = cat_p.add_subparsers(dest="action", required=True)
    p = cat_sub.add_parser("list", parents=[common], help="列出可用组件/工具/脚本类型（支持分类与精简汇总）")
    p.add_argument("--kind", choices=["factory", "script", "global", "used"])
    p.add_argument("--category", choices=list(ctx.specs.CATEGORIES), help="按统一大类过滤（camera/detector/preprocess/locate/measure/inspect/script/flow/comm）")
    p.add_argument("--search", help="按名称/描述/DLL 关键词过滤")
    p.add_argument("--summary", action="store_true", help="仅返回大类统计汇总（极简发现模式）")
    p.add_argument("--compact", action="store_true", help="精简返回每项字段，省略模板与子槽清单")
    p.add_argument("--ready-only", action="store_true", help="仅列出已有模板可直接挂载（ready）的组件/工具")
    p.add_argument("--names-only", action="store_true", help="仅返回名称字符串数组（极省 Token）")
    p.add_argument("--all", dest="include_internal", action="store_true", help="包含内部组件类型")
    p.set_defaults(op="catalog.list", handler=lambda a: ctx.catalog_list(ctx.cfg(a), a))

    p = cat_sub.add_parser("show", parents=[common], help="查看指定类型的属性、槽位与模板工程")
    p.add_argument("type")
    p.add_argument("--compact", action="store_true", help="精简返回（仅保留核心 UI Schema 与最佳模板，省略全量历史实例列表）")
    p.set_defaults(op="catalog.show", handler=lambda a: ctx.catalog_show(ctx.cfg(a), a.type, compact=a.compact))

    p = cat_sub.add_parser("native-refresh", parents=[common], help="通过原生内核探测并刷新 native_catalog_cache.json")
    p.add_argument("--type", action="append", dest="types", help="指定刷新工厂名（可重复；默认刷新全部目录工厂）")
    p.add_argument("--libs", default="BasePackage;PowerCV;HKDriver;DHDriver;BaslerDriver;ITekDriver;AVTDriver;AuxCom;",
                   help="加载的原生组件库分号列表")
    p.add_argument("--all", dest="include_all", action="store_true", help="包含内部组件类型")
    p.set_defaults(op="catalog.native_refresh", handler=lambda a: ctx.catalog_native_refresh(
        ctx.cfg(a), types=a.types, libs=a.libs, include_all=bool(a.include_all)
    ))
    # algo (built-in MVP vision algorithms)
    algo_p = sub.add_parser("algo", parents=[common], help="MVP 内置视觉算法工具发现、参数与挂载")
    algo_sub = algo_p.add_subparsers(dest="action", required=True)
    p = algo_sub.add_parser("list", parents=[common], help="按组件库或类别列出 MVP 内置视觉算法工具")
    p.add_argument("--category", choices=list(ctx.specs.CATEGORIES))
    p.add_argument("--lib", dest="lib_filter", help="按组件库 DLL 过滤（如 PowerCV / BasePackage）")
    p.add_argument("--search", help="按算法名/DLL 关键词过滤")
    p.add_argument("--ready-only", action="store_true", help="仅列出已有模板可直接挂载的算法")
    p.add_argument("--compact", action="store_true", help="精简返回（只输出名称/分类/状态/DLL/UI状态）")
    p.add_argument("--names-only", action="store_true", help="仅返回算法名称字符串数组（极省 Token）")
    p.add_argument("--all", dest="include_all", action="store_true", help="同时包含流程/相机/检测器/通讯组件")
    p.set_defaults(op="algo.list", handler=lambda a: algo_dom.algo_list(
        ctx.cfg(a), category=a.category, lib_filter=a.lib_filter,
        ready_only=a.ready_only, include_all=a.include_all, search=a.search,
        compact=a.compact, names_only=a.names_only
    ))

    p = algo_sub.add_parser("info", parents=[common], help="查看算法默认参数、LinkAttr、CHM 文档与在线 schema")
    p.add_argument("type")
    p.add_argument("--live", action="store_true", help="若宿主在线则附加实时 type/range")
    p.add_argument("--with-doc", dest="with_doc", action="store_true", help="同步附带 CHM 本地帮助文档的参数物理含义摘要")
    p.add_argument("--compact", action="store_true", help="精简返回（保留 inputs/links/outputs 与单模板，省略冗长样例属性表）")
    p.add_argument("--native-schema", dest="native_schema", action="store_true",
                   help="在隔离本地内核中临时创建 factory 实例，探测真实 runtime Schema/槽位后删除")
    p.add_argument("--url")
    p.set_defaults(op="algo.info", handler=lambda a: algo_dom.algo_info(
        ctx.cfg(a), a.type, live=a.live, with_doc=a.with_doc, compact=a.compact,
        native_schema=getattr(a, "native_schema", False), url=a.url
    ))

    p = algo_sub.add_parser("bench", parents=[common], help="通过原生 MVP_BaseLib 无头沙盒毫秒级批跑单个内置算子并导出渲染图")
    p.add_argument("type", help="内置算子工厂名（如 斑点分析工具、形状匹配工具）")
    p.add_argument("--image", required=True, help="测试图像文件或文件夹路径")
    p.add_argument("--param", action="append", dest="params", help="算子参数 属性=值（可重复）")
    p.add_argument("--link", action="append", dest="links", help="算子属性链接（可重复）")
    p.add_argument("--sweep", help="单参数扫描矩阵，如: 区域位置=(0,0),(255,255)")
    p.add_argument("--libs", default="BasePackage;PowerCV;", help="加载组件库（分号分隔）")
    p.add_argument("--out-dir", dest="out_dir", help="显式渲染输出目录（默认不产图）")
    p.add_argument("--render-all", dest="render_all", action="store_true", help="渲染全部 case")
    p.add_argument("--render-failures", dest="render_failures", action="store_true", help="仅保留失败 case 的渲染图")
    p.add_argument("--render-best", dest="render_best", action="store_true", help="仅保留最佳 case 的渲染图")
    p.add_argument("--wait-ms", dest="wait_ms", type=int, default=2500)
    p.add_argument("--timeout", type=float, default=25.0)
    p.add_argument("--allow-invalid-images", dest="allow_invalid_images", action="store_true",
                   help="图像预检发现损坏/缺失图像时仍继续（默认直接 ValidationError）")
    p.add_argument("--no-run-record", dest="no_run_record", action="store_true",
                   help="不写入 <state_dir>/tune_runs 运行记录")
    p.set_defaults(op="algo.bench", handler=lambda a: algo_dom.algo_bench(
        ctx.cfg(a), a.type, image=a.image, params=a.params, links=a.links,
        sweep=a.sweep, libs=a.libs, out_dir=a.out_dir, wait_ms=a.wait_ms, timeout=a.timeout,
        render_all=getattr(a, "render_all", False),
        render_failures=getattr(a, "render_failures", False),
        render_best=getattr(a, "render_best", False),
        allow_invalid_images=getattr(a, "allow_invalid_images", False),
        no_run_record=getattr(a, "no_run_record", False),
        cli_argv=list(sys.argv),
    ))

    p = algo_sub.add_parser("auto-tune", parents=[common],
                            help="在常驻 native session 中按多种搜索策略调参（顺序/自适应/多保真度）；默认仅预览")
    p.add_argument("type", nargs="?", help="内置算子工厂名；使用 --component 时可省略")
    p.add_argument("--image", help="测试图像文件或目录（目录会按图片扩展名排序评估）；使用 --dataset-manifest 时可省略")
    p.add_argument("--image-limit", dest="image_limit", type=int,
                   help="目录图像最多评估张数（正整数）")
    p.add_argument("--param", action="append", dest="params",
                   help="固定参数 属性=值（不参与搜索，可重复）")
    p.add_argument("--link", action="append", dest="links",
                   help="输入链接 属性=源组件.源属性（可重复；--component 时从工程 XML 自动提取）")
    p.add_argument("--roi", help="显式 ROI，例如 (0,0),(1920,1080)；--component 时默认取组件区域位置")
    p.add_argument("--component", help="工程内算法组件实例名；从 XML 解析算法类型/链接/ROI")
    p.add_argument("--project", help="--component 所属工程名或路径")
    p.add_argument("--space", help='旧格式参数空间 JSON，例如 {"二值化下限值":[80,100,120],"二值化上限值":[255]}；与 --space-schema 二选一')
    p.add_argument("--space-schema", dest="space_schema",
                   help='类型化/条件化参数空间 JSON，例如 {"params":{"mode":{"type":"categorical","values":["basic","advanced"]},"threshold":{"type":"int","min":0,"max":10,"step":5,"when":{"param":"mode","op":"==","value":"advanced"}}}}；与 --space 二选一')
    p.add_argument("--dataset-manifest", dest="dataset_manifest",
                   help="实验数据集 manifest JSON 路径；提供后 --image 可省略，并从 manifest split 读取图像")
    p.add_argument("--dataset-search-split", dest="dataset_search_split", default="train",
                   help="manifest 中用于搜索的 split（默认 train）")
    p.add_argument("--dataset-validation-split", dest="dataset_validation_split", default="validation",
                   help="manifest 中用于验证最佳参数的 split（默认 validation；传空字符串禁用）")
    p.add_argument("--dataset-test-split", dest="dataset_test_split", default=None,
                   help="manifest 中可选的 test split（默认不评估）")
    p.add_argument("--objective", required=True,
                   help='目标 JSON：旧格式 {"metric":"当前斑点个数","goal":"target","target":2,"tolerance":0}；'
                        '组合格式 {"aggregate":"weighted_sum","pareto":true,"terms":[{"metric":"...","goal":"minimize","weight":1,"normalize":{"min":0,"max":1000}}]}；'
                        '表达式 {"expression":"0.7*target_diff(metric(\'当前斑点个数\'),5,3)+0.3*normalize(metric(\'处理时间(us)\'),0,10000)"}；'
                        '或受信任评分脚本 {"script":"score.py","timeout_seconds":5,"args":{...}}')
    p.add_argument("--validation-image", dest="validation_image",
                   help="搜索后用最佳参数在独立验证集（文件或目录）上评估；使用 --dataset-manifest 时改用 split")
    p.add_argument("--plan-only", dest="plan_only", action="store_true",
                   help="只生成图像/候选/目标计划并校验，不启动 native session、不执行候选")
    p.add_argument("--constraint", action="append", dest="constraints", default=[],
                   help='约束 JSON（可重复），例如 {"metric":"检测结果","eq":"通过"} 或 {"metric":"处理时间(us)","max":5000}')
    p.add_argument("--strategy",
                   choices=_auto_tune_parser_strategy_choices(),
                   default="grid",
                   help="搜索策略：grid/coordinate/random 兼容旧行为；tpe（bayesian 别名）/evolution 顺序自适应；successive_halving/hyperband 按图像比例多保真度（gp 在搜索模块提供时可用）")
    p.add_argument("--max-evals", dest="max_evals", type=int, default=32,
                   help="顺序/自适应策略的候选评估次数；successive_halving/hyperband 的总评估预算（含晋级复评，硬上限）")
    p.add_argument("--seed", type=int, default=0)
    p.add_argument("--early-stop-patience", dest="early_stop_patience", type=int, default=0,
                   help="连续无改进次数达到该值即早停；顺序策略按候选、多保真度按每轮最佳分数判断；0 禁用")
    p.add_argument("--min-delta", dest="min_delta", type=float, default=0.0,
                   help="早停最小改进量（score 越低越好）")
    p.add_argument("--halving-rounds", dest="halving_rounds", type=int, default=3,
                   help="successive_halving/hyperband 轮数（默认 3）")
    p.add_argument("--reduction-factor", dest="reduction_factor", type=float, default=2.0,
                   help="successive_halving/hyperband 淘汰因子（必须 > 1，默认 2）")
    p.add_argument("--libs", default="BasePackage;PowerCV;")
    p.add_argument("--wait-ms", dest="wait_ms", type=int, default=2500)
    p.add_argument("--out-dir", dest="out_dir", help="显式渲染候选图目录（默认不产图）")
    p.add_argument("--apply-component", dest="apply_component",
                   help="--apply 时运行中宿主的算法实例名（先 checkpoint，失败自动 rollback）")
    p.add_argument("--persist", action="store_true")
    p.add_argument("--apply", action="store_true")
    p.add_argument("--allow-invalid-images", dest="allow_invalid_images", action="store_true",
                   help="图像预检发现损坏/缺失图像时仍继续（默认直接 ValidationError）")
    p.add_argument("--no-run-record", dest="no_run_record", action="store_true",
                   help="不写入 <state_dir>/tune_runs 运行记录")
    p.set_defaults(op="algo.auto_tune", handler=lambda a: algo_dom.algo_auto_tune(
        ctx.cfg(a), a.type, image=a.image,
        space=ctx.json_object(a.space, "--space") if a.space is not None else None,
        space_schema=(
            ctx.json_object(a.space_schema, "--space-schema")
            if a.space_schema is not None
            else None
        ),
        dataset_manifest=getattr(a, "dataset_manifest", None),
        dataset_search_split=getattr(a, "dataset_search_split", "train"),
        dataset_validation_split=getattr(a, "dataset_validation_split", "validation"),
        dataset_test_split=getattr(a, "dataset_test_split", None),
        objective=ctx.json_object(a.objective, "--objective"),
        constraints=[ctx.json_object(c, "--constraint") for c in (a.constraints or [])],
        strategy=a.strategy, max_evals=a.max_evals, seed=a.seed, libs=a.libs,
        wait_ms=a.wait_ms, out_dir=a.out_dir, apply=a.apply,
        apply_component=a.apply_component, persist=a.persist,
        image_limit=getattr(a, "image_limit", None),
        plan_only=getattr(a, "plan_only", False),
        validation_image=getattr(a, "validation_image", None),
        early_stop_patience=getattr(a, "early_stop_patience", 0),
        min_delta=getattr(a, "min_delta", 0.0),
        halving_rounds=getattr(a, "halving_rounds", 3),
        reduction_factor=getattr(a, "reduction_factor", 2.0),
        params=list(a.params or []),
        links=algo_dom._bench_param_dict(list(a.links or []), label="--link"),
        roi=getattr(a, "roi", None),
        component=getattr(a, "component", None),
        project=getattr(a, "project", None),
        allow_invalid_images=getattr(a, "allow_invalid_images", False),
        no_run_record=getattr(a, "no_run_record", False),
        cli_argv=list(sys.argv),
    ))

    p = algo_sub.add_parser("live-tune", parents=[common],
                            help="在运行中的宿主上搜索组件参数（默认仅预览；--confirm-live 才写入并先 checkpoint）")
    p.add_argument("--project", required=True, help="运行中宿主的当前工程名或路径（写入前会校验宿主工程身份）")
    p.add_argument("--component", required=True, help="运行中宿主的算法组件实例名")
    p.add_argument("--space", help='参数空间 JSON，例如 {"二值化下限值":[80,100,120]}（与 --space-schema 二选一）')
    p.add_argument("--space-schema", dest="space_schema",
                   help='typed/条件参数空间 JSON（与 --space 二选一；schema 优先）')
    p.add_argument("--objective", required=True,
                   help='目标 JSON：旧单目标 {"metric":"当前斑点个数","goal":"target","target":2}、'
                        '{"aggregate":"weighted_sum","terms":[...]} 或 {"expression":"..."}；'
                        'expression/script 必须额外显式提供 --metric')
    p.add_argument("--metric", action="append", dest="metrics",
                   help="采样/评分用的组件输出属性名（可重复；expression/script 目标必填）")
    p.add_argument("--constraint", action="append", dest="constraints", default=[],
                   help='约束 JSON（可重复），例如 {"metric":"检测结果","eq":"通过"} 或 {"metric":"处理时间(us)","max":5000}')
    p.add_argument("--strategy",
                   choices=["grid", "coordinate", "random", "tpe", "bayesian", "evolution", "gp"],
                   default="grid")
    p.add_argument("--max-evals", dest="max_evals", type=int, default=8,
                   help="最多候选数/评估数（默认 8；在线写入较慢，不建议过大）")
    p.add_argument("--early-stop-patience", dest="early_stop_patience", type=int, default=0,
                   help="连续 N 个可用候选无提升后停止（0 关闭）")
    p.add_argument("--min-delta", dest="min_delta", type=float, default=0.0,
                   help="早停判定的最小提升量（默认 0）")
    p.add_argument("--seed", type=int, default=0)
    p.add_argument("--frames", type=int, default=3, help="每个候选采样的处理帧数（默认 3）")
    p.add_argument("--warmup-frames", dest="warmup_frames", type=int, default=1,
                   help="每个候选丢弃的预热帧数（默认 1）")
    p.add_argument("--interval", type=float, default=0.2, help="采样轮询间隔秒（默认 0.2）")
    p.add_argument("--settle-ms", dest="settle_ms", type=int, default=100,
                   help="写入后、采样前的稳定等待毫秒（默认 100）")
    p.add_argument("--confirm-live", dest="confirm_live", action="store_true",
                   help="显式确认写入运行中宿主（唯一写确认；不加则只生成计划）")
    p.add_argument("--apply-best", dest="apply_best", action="store_true",
                   help="结束后保留最佳参数（默认回滚到候选前 checkpoint）")
    p.add_argument("--no-require-significance", dest="require_significance",
                   action="store_false", default=True,
                   help="--apply-best 时不要求统计显著优于基线（默认要求；不显著会回滚）")
    p.add_argument("--force-apply", dest="force_apply", action="store_true",
                   help="显式跳过显著性与约束门禁，强制保留最佳参数（风险自负）")
    p.add_argument("--no-run-record", dest="no_run_record", action="store_true",
                   help="不写入 <state_dir>/tune_runs 运行记录")
    p.add_argument("--isolated", action="store_true",
                   help="隔离工程模式：复制运行时到工作区并启动临时宿主（需 --confirm-live）")
    p.add_argument("--source-bin-dir", dest="source_bin_dir",
                   help="隔离模式的源运行时目录（默认使用 --bin-dir）")
    p.add_argument("--workspace-root", dest="workspace_root",
                   help="隔离工作区根目录（默认 <state-dir>/tune_workspaces）")
    p.add_argument("--link-mode", dest="link_mode", choices=["copy", "hardlink"],
                   default="copy",
                   help="隔离工作区物化方式：copy（默认，安全）或 hardlink（只读依赖零拷贝，"
                        "但隔离宿主若写 machine_config 会影响源目录）")
    p.add_argument("--discard-workspace", dest="discard_workspace", action="store_true",
                   help="隔离调参结束后删除临时工作区（默认保留证据）")
    p.add_argument("--progress", action="store_true",
                   help="向 stderr 输出阶段/候选进度（不改变 --json 数据）")

    def _run_live_tune(a):
        progress = None
        if getattr(a, "progress", False):
            # Route through the progress channel so the same callback works in
            # local mode (stderr fallback) and inside the daemon (file writer).
            from .. import progress_channel

            progress = progress_channel.emit

        space_payload = (
            ctx.json_object(a.space, "--space")
            if getattr(a, "space", None) is not None
            else None
        )
        schema_payload = (
            ctx.json_object(a.space_schema, "--space-schema")
            if getattr(a, "space_schema", None) is not None
            else None
        )
        if space_payload is None and schema_payload is None:
            raise UsageError("需要提供 --space 或 --space-schema")
        if space_payload is not None and schema_payload is not None:
            raise UsageError("--space 与 --space-schema 只能提供一个")

        if getattr(a, "isolated", False):
            from .. import tuning_isolated

            return tuning_isolated.algo_isolated_tune(
                ctx.cfg(a),
                project=a.project,
                component=a.component,
                space=space_payload,
                space_schema=schema_payload,
                objective=ctx.json_object(a.objective, "--objective"),
                metrics=list(a.metrics or []),
                constraints=[ctx.json_object(c, "--constraint") for c in (a.constraints or [])],
                strategy=a.strategy,
                max_evals=a.max_evals,
                seed=a.seed,
                early_stop_patience=getattr(a, "early_stop_patience", 0),
                min_delta=getattr(a, "min_delta", 0.0),
                frames=a.frames,
                warmup_frames=a.warmup_frames,
                interval=a.interval,
                settle_ms=a.settle_ms,
                confirm_live=getattr(a, "confirm_live", False),
                apply_best=getattr(a, "apply_best", False),
                no_run_record=getattr(a, "no_run_record", False),
                source_bin_dir=getattr(a, "source_bin_dir", None),
                workspace_root=getattr(a, "workspace_root", None),
                link_mode=getattr(a, "link_mode", "copy"),
                discard_workspace=getattr(a, "discard_workspace", False),
                cli_argv=list(sys.argv),
                progress=progress,
            )

        from .. import tuning_live

        return tuning_live.algo_live_tune(
            ctx.cfg(a),
            project=a.project,
            component=a.component,
            space=space_payload,
            space_schema=schema_payload,
            objective=ctx.json_object(a.objective, "--objective"),
            metrics=list(a.metrics or []),
            constraints=[ctx.json_object(c, "--constraint") for c in (a.constraints or [])],
            strategy=a.strategy,
            max_evals=a.max_evals,
            seed=a.seed,
            early_stop_patience=getattr(a, "early_stop_patience", 0),
            min_delta=getattr(a, "min_delta", 0.0),
            frames=a.frames,
            warmup_frames=a.warmup_frames,
            interval=a.interval,
            settle_ms=a.settle_ms,
            confirm_live=getattr(a, "confirm_live", False),
            apply_best=getattr(a, "apply_best", False),
            no_run_record=getattr(a, "no_run_record", False),
            require_significance=getattr(a, "require_significance", True),
            force_apply=getattr(a, "force_apply", False),
            cli_argv=list(sys.argv),
            progress=progress,
        )

    p.set_defaults(op="algo.live_tune", handler=_run_live_tune)

    tune_p = algo_sub.add_parser(
        "tune-runs",
        parents=[common],
        help="只读浏览 <state_dir>/tune_runs 下的调参与基准运行记录",
    )
    tune_sub = tune_p.add_subparsers(dest="run_action", required=True)
    p = tune_sub.add_parser("list", parents=[common], help=TUNE_RUNS_LIST_SUMMARY)
    p.add_argument("--limit", type=int, default=DEFAULT_TUNE_RUN_LIMIT,
                   help="最多返回 N 条（默认 20）")
    p.add_argument("--kind", choices=list(TUNE_RUN_KINDS),
                   help="按运行类型过滤：auto-tune/bench/live-tune/isolated-tune")
    p.set_defaults(
        op="algo.tune_runs_list",
        handler=lambda a: algo_tune_runs_list(ctx.cfg(a), limit=a.limit, kind=a.kind),
    )
    p = tune_sub.add_parser("show", parents=[common], help=TUNE_RUNS_SHOW_SUMMARY)
    p.add_argument("run_id", help="运行记录目录名（run_id）")
    p.add_argument("--compact", action="store_true",
                   help="仅返回摘要投影，省略完整 manifest/report")
    p.set_defaults(
        op="algo.tune_runs_show",
        handler=lambda a: algo_tune_runs_show(ctx.cfg(a), a.run_id, compact=a.compact),
    )
    p = tune_sub.add_parser("compare", parents=[common], help=TUNE_RUNS_COMPARE_SUMMARY)
    p.add_argument("run_a", help="基准运行记录目录名（run_id）")
    p.add_argument("run_b", help="对比运行记录目录名（run_id）")
    p.set_defaults(
        op="algo.tune_runs_compare",
        handler=lambda a: algo_tune_runs_compare(ctx.cfg(a), a.run_a, a.run_b),
    )
    p = tune_sub.add_parser("trend", parents=[common], help=TUNE_RUNS_TREND_SUMMARY)
    p.add_argument("--algo", help="按算法名过滤")
    p.add_argument("--kind", choices=list(TUNE_RUN_KINDS),
                   help="按运行类型过滤：auto-tune/bench/live-tune/isolated-tune")
    p.add_argument("--limit", type=int, default=DEFAULT_TUNE_RUN_LIMIT,
                   help="保留最近 N 条（默认 20；0 表示不返回条目）")
    p.set_defaults(
        op="algo.tune_runs_trend",
        handler=lambda a: algo_tune_runs_trend(
            ctx.cfg(a), algo=a.algo, kind=a.kind, limit=a.limit
        ),
    )
    p = tune_sub.add_parser("report", parents=[common], help=TUNE_RUNS_REPORT_SUMMARY)
    p.add_argument("run_id", help="运行记录目录名（run_id）")
    p.add_argument("--baseline-run", dest="baseline_run",
                   help="用另一次运行作为基线，输出显著性/置信度/部署结论")
    p.add_argument("--out", help="将 Markdown 报告原子写入指定文件")
    p.set_defaults(
        op="algo.tune_runs_report",
        handler=lambda a: algo_tune_runs_report(
            ctx.cfg(a), a.run_id, out=a.out, baseline_run=a.baseline_run
        ),
    )

    p = algo_sub.add_parser("add", parents=[common], help="向检测器挂载算法工具并配置参数/链接")
    p.add_argument("project")
    p.add_argument("detector")
    p.add_argument("type")
    p.add_argument("--as", dest="as_name")
    p.add_argument("--from-project", dest="from_project")
    p.add_argument("--from", dest="from_instance")
    p.add_argument("--param", action="append", dest="params", help="属性=值（可重复）")
    p.add_argument("--link", action="append", dest="links", help="属性=源组件.源属性（可重复）")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="algo.add", handler=lambda a: algo_dom.algo_add(
        ctx.cfg(a), a.project, a.detector, a.type, as_name=a.as_name,
        from_project=a.from_project, from_instance=a.from_instance, params=a.params, links=a.links, apply=a.apply
    ))

    p = algo_sub.add_parser("template-inspect", parents=[common], help="解码 MVPlatform 二进制 .mem 模板协议并可选导出预览 PNG")
    p.add_argument("mem_path")
    p.add_argument("--export-image", dest="export_image")
    p.add_argument("--export-mask", dest="export_mask")
    p.set_defaults(op="algo.template_inspect", handler=lambda a: algo_dom.algo_template_inspect(
        ctx.cfg(a), a.mem_path, export_image=a.export_image, export_mask=a.export_mask
    ))

    p = algo_sub.add_parser("template-make", parents=[common], help="生成 shape(双平面掩码) 或 ncc(多帧对齐平均+降噪) .mem 模板")
    p.add_argument("--mode", required=True, choices=["shape", "ncc"], help="shape=形状匹配工具(图+掩码)，ncc=模版匹配工具(多帧均值)")
    p.add_argument("--image", dest="images", action="append", required=True, help="输入图像路径（ncc 可重复传多帧）")
    p.add_argument("--out", help="输出 .mem 路径（默认写入 .state/templates/）")
    p.add_argument("--mask", help="仅 shape：二值掩码图像（>=128 为有效前景=255，其余忽略=0）")
    p.add_argument("--bbox", help="可选：ROI 裁剪区域 (x1,y1),(x2,y2) 或 x1,y1,x2,y2")
    p.add_argument("--threshold", type=int, help="仅 shape（无 --mask 时）：自动按灰度阈值分割前背景生成 [0,255] 掩码")
    p.add_argument("--invert", action="store_true", help="配合 --threshold 反色前景")
    p.add_argument("--morph-close", dest="morph_close", action="store_true", help="配合 --threshold 做 3x3 闭运算填孔")
    p.add_argument("--align-shift", dest="align_shift", type=int, default=8, help="仅 ncc：多帧对齐最大像素搜索半径（默认 8）")
    p.add_argument("--denoise", type=float, default=0.6, help="仅 ncc：均值后轻微高斯降噪半径（默认 0.6，0=关闭）")
    p.add_argument("--anchor", help="可选：模板锚点中心 x,y")
    p.add_argument("--preview", help="可选：对比预览 PNG 保存路径")
    p.set_defaults(op="algo.template_make", handler=lambda a: algo_dom.algo_template_make(
        ctx.cfg(a),
        mode=a.mode,
        images=a.images,
        out=a.out,
        mask=a.mask,
        bbox=a.bbox,
        threshold=a.threshold,
        invert=a.invert,
        morph_close=a.morph_close,
        align_shift=a.align_shift,
        denoise=a.denoise,
        anchor=a.anchor,
        preview=a.preview,
    ))

    p = algo_sub.add_parser("template-attach", parents=[common], help="将 .mem 模板写入工程同名目录并同步 XML <模板列表>/<Pt0-模板图像>（默认预览，加 --apply 落盘）")
    p.add_argument("project")
    p.add_argument("tool_instance")
    p.add_argument("mem_path")
    p.add_argument("--slot", dest="slot_name", default="Pt0-模板图像")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="algo.template_attach", handler=lambda a: algo_dom.algo_template_attach(
        ctx.cfg(a), a.project, a.tool_instance, a.mem_path, slot_name=a.slot_name, apply=a.apply
    ))
