"""``experiment`` domain: datasets, study/trial registry and L5 decisions."""

from __future__ import annotations

import argparse
from typing import Any


def _json_arg(ctx: Any, raw: str | None, label: str) -> Any:
    return ctx.json_object(raw, label) if raw is not None else None


def register(subparsers: argparse._SubParsersAction, common: argparse.ArgumentParser, ctx: Any) -> None:
    exp = ctx.domain("experiment")
    p = subparsers.add_parser(
        "experiment",
        parents=[common],
        help="L5 实验数据、study/trial 血缘、显著性决策、漂移/迁移与产线触发",
    )
    sub = p.add_subparsers(dest="experiment_action", required=True)

    # ---- dataset ------------------------------------------------------
    data_p = sub.add_parser("dataset", parents=[common], help="实验数据集 manifest / 划分 / 校验 / 覆盖度")
    data_sub = data_p.add_subparsers(dest="dataset_action", required=True)

    p = data_sub.add_parser("build", parents=[common], help="从图片构建 manifest，可选分层 split 与原子写出")
    p.add_argument("--image", action="append", dest="images", help="图片路径（可重复）")
    p.add_argument("--paths-file", dest="paths_file", help="每行一个图片路径的文件（# 注释）")
    p.add_argument("--sidecar", help="标签/元数据/split sidecar（JSON 或 CSV）")
    p.add_argument("--root", help="数据集根目录；root 内路径以相对 POSIX 路径保存")
    p.add_argument("--split", help="分层比例，例如 train=0.7,validation=0.15,test=0.15")
    p.add_argument("--seed", type=int, default=0)
    p.add_argument("--stratify", action="append", dest="stratify",
                   help="分层键（默认 label；可重复，如 label/station）")
    p.add_argument("--out", help="manifest 输出路径（原子写；不传则直接返回 manifest）")
    p.add_argument("--dataset-id", dest="dataset_id")
    p.add_argument("--cache-dir", dest="cache_dir", help="图片哈希缓存目录")
    p.add_argument("--strict", action="store_true", help="缺失/不可读图片直接报错")
    p.set_defaults(op="experiment.dataset_build", handler=lambda a: exp.dataset_build(
        ctx.cfg(a),
        images=a.images,
        paths_file=a.paths_file,
        sidecar=a.sidecar,
        root=a.root,
        split=a.split,
        seed=a.seed,
        stratify=a.stratify,
        out=a.out,
        dataset_id=a.dataset_id,
        cache_dir=a.cache_dir,
        strict=a.strict,
    ))

    p = data_sub.add_parser("validate", parents=[common], help="校验 manifest 路径、大小、哈希与重复")
    p.add_argument("manifest")
    p.add_argument("--root")
    p.add_argument("--no-files", dest="check_files", action="store_false", default=True)
    p.add_argument("--no-hashes", dest="check_hashes", action="store_false", default=True)
    p.set_defaults(op="experiment.dataset_validate", handler=lambda a: exp.dataset_validate(
        ctx.cfg(a), a.manifest, root=a.root,
        check_files=a.check_files, check_hashes=a.check_hashes,
    ))

    p = data_sub.add_parser("split", parents=[common], help="对已有 manifest 做确定性分层 split")
    p.add_argument("manifest")
    p.add_argument("--ratio", required=True, help="train=0.7,validation=0.15,test=0.15")
    p.add_argument("--seed", type=int, default=0)
    p.add_argument("--stratify", action="append", dest="stratify")
    p.add_argument("--out", help="新 manifest 输出路径（原子写）")
    p.set_defaults(op="experiment.dataset_split", handler=lambda a: exp.dataset_split(
        ctx.cfg(a), a.manifest, ratios=a.ratio, seed=a.seed,
        stratify=a.stratify, out=a.out,
    ))

    p = data_sub.add_parser("coverage", parents=[common], help="标签/split/元数据分层覆盖度与不平衡报告")
    p.add_argument("manifest")
    p.add_argument("--metadata-key", action="append", dest="metadata_keys")
    p.add_argument("--min-split-size", dest="min_split_size", type=int, default=1)
    p.set_defaults(op="experiment.dataset_coverage", handler=lambda a: exp.dataset_coverage(
        ctx.cfg(a), a.manifest, metadata_keys=a.metadata_keys, min_split_size=a.min_split_size,
    ))

    p = data_sub.add_parser("leakage", parents=[common], help="检测跨 split/路径的 SHA-256 泄漏")
    p.add_argument("manifest")
    p.set_defaults(op="experiment.dataset_leakage", handler=lambda a: exp.dataset_leakage(
        ctx.cfg(a), a.manifest,
    ))

    # ---- study / trial ------------------------------------------------
    study_p = sub.add_parser("study", parents=[common], help="实验 study 注册表")
    study_sub = study_p.add_subparsers(dest="study_action", required=True)
    p = study_sub.add_parser("create", parents=[common], help="创建 study（项目/算法/数据集/环境/代码血缘）")
    p.add_argument("--name", required=True)
    p.add_argument("--task")
    p.add_argument("--project")
    p.add_argument("--algorithm")
    p.add_argument("--dataset-fingerprint", dest="dataset_fingerprint")
    p.add_argument("--environment-fingerprint", dest="environment_fingerprint")
    p.add_argument("--code-fingerprint", dest="code_fingerprint")
    p.add_argument("--budget-json", dest="budget_json", help='例如 {"max_trials":20,"max_seconds":3600}')
    p.add_argument("--status", default="active")
    p.add_argument("--tag", action="append", dest="tags")
    p.add_argument("--notes")
    p.add_argument("--id", dest="study_id")
    p.set_defaults(op="experiment.study_create", handler=lambda a: exp.study_create(
        ctx.cfg(a), name=a.name, task=a.task, project=a.project,
        algorithm=a.algorithm, dataset_fingerprint=a.dataset_fingerprint,
        environment_fingerprint=a.environment_fingerprint,
        code_fingerprint=a.code_fingerprint,
        budget=_json_arg(ctx, a.budget_json, "--budget-json"),
        status=a.status, tags=a.tags, notes=a.notes, study_id=a.study_id,
    ))

    p = study_sub.add_parser("list", parents=[common], help="列出 study")
    p.add_argument("--status")
    p.add_argument("--project")
    p.add_argument("--algorithm")
    p.add_argument("--tag")
    p.add_argument("--limit", type=int, default=0)
    p.set_defaults(op="experiment.study_list", handler=lambda a: exp.study_list(
        ctx.cfg(a), status=a.status, project=a.project, algorithm=a.algorithm,
        tag=a.tag, limit=a.limit,
    ))

    p = study_sub.add_parser("show", parents=[common], help="查看单个 study")
    p.add_argument("study_id")
    p.set_defaults(op="experiment.study_show", handler=lambda a: exp.study_show(ctx.cfg(a), a.study_id))

    p = study_sub.add_parser("update", parents=[common], help="更新 study 可变字段")
    p.add_argument("study_id")
    p.add_argument("--name")
    p.add_argument("--status")
    p.add_argument("--notes")
    p.add_argument("--tag", action="append", dest="tags")
    p.set_defaults(op="experiment.study_update", handler=lambda a: exp.study_update(
        ctx.cfg(a), a.study_id, name=a.name, status=a.status,
        notes=a.notes, tags=a.tags,
    ))

    trial_p = sub.add_parser("trial", parents=[common], help="study 下的 trial")
    trial_sub = trial_p.add_subparsers(dest="trial_action", required=True)
    p = trial_sub.add_parser("add", parents=[common], help="新增 trial（可关联 tune run）")
    p.add_argument("study_id")
    p.add_argument("--run-id", dest="run_id")
    p.add_argument("--params-json", dest="params_json")
    p.add_argument("--objective-json", dest="objective_json")
    p.add_argument("--status", default="planned")
    p.add_argument("--result-json", dest="result_json")
    p.add_argument("--parent", dest="parent_id")
    p.add_argument("--derived-from", dest="derived_from")
    p.add_argument("--artifact", action="append", dest="artifacts")
    p.add_argument("--id", dest="trial_id")
    p.set_defaults(op="experiment.trial_add", handler=lambda a: exp.trial_add(
        ctx.cfg(a), a.study_id, run_id=a.run_id,
        params=_json_arg(ctx, a.params_json, "--params-json"),
        objective=_json_arg(ctx, a.objective_json, "--objective-json"),
        status=a.status, result=_json_arg(ctx, a.result_json, "--result-json"),
        parent_id=a.parent_id, derived_from=a.derived_from,
        artifacts=a.artifacts, trial_id=a.trial_id,
    ))

    p = trial_sub.add_parser("link", parents=[common], help="把已有 tune run 关联到 trial")
    p.add_argument("study_id")
    p.add_argument("run_id")
    p.add_argument("--trial-id", dest="trial_id")
    p.add_argument("--status", default="succeeded")
    p.add_argument("--params-json", dest="params_json")
    p.add_argument("--objective-json", dest="objective_json")
    p.add_argument("--parent", dest="parent_id")
    p.add_argument("--derived-from", dest="derived_from")
    p.set_defaults(op="experiment.trial_link", handler=lambda a: exp.trial_link(
        ctx.cfg(a), a.study_id, a.run_id, trial_id=a.trial_id, status=a.status,
        params=_json_arg(ctx, a.params_json, "--params-json"),
        objective=_json_arg(ctx, a.objective_json, "--objective-json"),
        parent_id=a.parent_id, derived_from=a.derived_from,
    ))

    p = trial_sub.add_parser("list", parents=[common], help="列出 study 的 trial")
    p.add_argument("study_id")
    p.add_argument("--status")
    p.add_argument("--limit", type=int, default=0)
    p.set_defaults(op="experiment.trial_list", handler=lambda a: exp.trial_list(
        ctx.cfg(a), a.study_id, status=a.status, limit=a.limit,
    ))

    p = sub.add_parser("lineage", parents=[common], help="查看 study 的 trial 血缘/环/悬空父节点")
    p.add_argument("study_id")
    p.set_defaults(op="experiment.lineage", handler=lambda a: exp.lineage(ctx.cfg(a), a.study_id))

    # ---- decision / drift / transfer / trigger ------------------------
    p = sub.add_parser("decision", parents=[common], help="对一次 tune run 给出显著性/风险/部署结论（不推荐下一步实验）")
    p.add_argument("run_id")
    p.add_argument("--baseline-run", dest="baseline_run")
    p.set_defaults(op="experiment.decision", handler=lambda a: exp.decision(
        ctx.cfg(a), a.run_id, baseline_run=a.baseline_run,
    ))

    p = sub.add_parser("drift", parents=[common], help="比较基线 profile 与近期样本，输出漂移判定")
    p.add_argument("--baseline", required=True, help="基线 profile 或 records JSON")
    p.add_argument("--recent", required=True, help="近期 records JSON")
    p.add_argument("--metric", action="append", dest="metrics")
    p.add_argument("--min-baseline", dest="min_baseline_samples", type=int, default=30)
    p.add_argument("--min-recent", dest="min_recent_samples", type=int, default=30)
    p.set_defaults(op="experiment.drift", handler=lambda a: exp.drift_check(
        ctx.cfg(a), baseline=a.baseline, recent=a.recent, metric_names=a.metrics,
        min_baseline_samples=a.min_baseline_samples, min_recent_samples=a.min_recent_samples,
    ))

    p = sub.add_parser("transfer", parents=[common], help="比较 sandbox/isolated 与 live tune run 的迁移一致性")
    p.add_argument("sandbox_run")
    p.add_argument("live_run")
    p.add_argument("--score-direction", dest="score_direction",
                   choices=["lower_better", "higher_better"], default="lower_better")
    p.set_defaults(op="experiment.transfer", handler=lambda a: exp.transfer_compare(
        ctx.cfg(a), a.sandbox_run, a.live_run, score_direction=a.score_direction,
    ))

    trig_p = sub.add_parser("trigger", parents=[common], help="产线样本反馈触发（默认仅记录，不启动宿主）")
    trig_sub = trig_p.add_subparsers(dest="trigger_action", required=True)
    p = trig_sub.add_parser("evaluate", parents=[common], help="根据近期 buffer/collect records 评估并记录 retune/dataset 触发")
    p.add_argument("--project", required=True)
    p.add_argument("--records", help="records JSON（数组或含 records/samples 的对象）")
    p.add_argument("--from-buffer", dest="from_buffer",
                   help="直接读取指定工程的 ring buffer records（替代 --records）")
    p.add_argument("--baseline", help="漂移基线 profile/records JSON")
    p.add_argument("--drift-report", dest="drift_report", help="已有 drift 报告 JSON")
    p.add_argument("--drift-verdict", dest="drift_verdict")
    p.add_argument("--study")
    p.add_argument("--ng-rate", dest="ng_rate_threshold", type=float, default=0.05)
    p.add_argument("--min-samples", dest="min_samples", type=int, default=20)
    p.add_argument("--min-new-ng", dest="min_new_ng", type=int, default=1)
    p.set_defaults(op="experiment.trigger_evaluate", handler=lambda a: exp.trigger_evaluate(
        ctx.cfg(a), project=a.project, records=a.records,
        from_buffer=a.from_buffer, baseline=a.baseline,
        drift_report=a.drift_report, drift_verdict=a.drift_verdict,
        study_id=a.study, ng_rate_threshold=a.ng_rate_threshold,
        min_samples=a.min_samples, min_new_ng=a.min_new_ng,
    ))

    p = trig_sub.add_parser("list", parents=[common], help="列出已记录的触发")
    p.add_argument("--kind")
    p.add_argument("--project")
    p.add_argument("--study")
    p.add_argument("--limit", type=int, default=20)
    p.set_defaults(op="experiment.trigger_list", handler=lambda a: exp.trigger_list(
        ctx.cfg(a), kind=a.kind, project=a.project, study_id=a.study, limit=a.limit,
    ))
