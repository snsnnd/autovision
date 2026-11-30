"""CLI entry point for ``python -m harness`` (run / approve / share / build / verify / compare)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from vision_cli.config import HARNESS_ROOT, RuntimeConfig

from .acceptance import AcceptanceSpec
from .blueprint import ProjectBlueprint, ProjectBuilder
from .compare import compare_projects
from .deployer import ProjectDeployer
from .executor import CliExecutor
from .gate import ExecutionPolicy
from .loop import VisionHarnessLoop
from .server import HarnessWebServer, RunManager
from .share import export_project_share_bundle, import_shared_project
from .telemetry import collect_and_push_telemetry
from .verifiers import ProjectVerifier


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="harness", description="Spec-driven MVP Harness")
    sub = parser.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("run", help="用可替换 Agent 执行 方案→验证→软约束诊断/调优→人工确认/部署与共享闭环")
    r.add_argument("--goal", required=True, help="自然语言工程需求")
    r.add_argument("--project", required=True, help="目标新工程名")
    r.add_argument("--agent", default="cc", choices=["cc", "pi", "opencode"], help="底层规划 Agent（默认 cc）")
    r.add_argument("--reference", help="可选参考工程名（搭建后自动对比）")
    r.add_argument("--acceptance", help="软约束诊断与调优契约 JSON 路径")
    r.add_argument("--max-iters", type=int, default=3)
    r.add_argument("--overwrite", action="store_true")
    r.add_argument("--apply", action="store_true")
    r.add_argument("--allow-live", action="store_true")
    r.add_argument("--auto-approve", action="store_true", help="跳过人工确认闸门直接固化部署")
    r.add_argument("--evidence-dir")
    r.add_argument("--share-dir", help="导出工程化总结与可迁移共享包目录")
    r.add_argument("--bin-dir")
    r.add_argument("--project-dir")
    r.add_argument("--state-dir")

    ap = sub.add_parser("approve", help="人工复核后拍板确认参数、固化写入 XML 并生成交付包")
    ap.add_argument("project")
    ap.add_argument("--param", action="append", dest="params", help="确认固化的参数 组件.属性=值（可重复）")
    ap.add_argument("--from-evidence", help="从 pending_human_review 阶段的 evidence_dir/report.json 读取推荐参数")
    ap.add_argument("--reference")
    ap.add_argument("--goal", default="")
    ap.add_argument("--evidence-dir")
    ap.add_argument("--share-dir")
    ap.add_argument("--qapp-ui-dir", help="可选：同步推荐监控输出绑定到指定工程 ui 目录")
    ap.add_argument("--bin-dir")
    ap.add_argument("--project-dir")
    ap.add_argument("--state-dir")

    sh = sub.add_parser("share", help="导出总结性工程共享包（PROJECT_BRIEF.md + 监控配置 + XML）或导入共享包")
    sh.add_argument("project_or_dir", help="导出时为工程名；配合 --import-bundle 时为源共享包目录")
    sh.add_argument("--out", help="导出目标目录")
    sh.add_argument("--goal", default="")
    sh.add_argument("--import-bundle", action="store_true", help="将共享包导入当前工程目录")
    sh.add_argument("--as", dest="as_name", help="导入时重命名工程")
    sh.add_argument("--overwrite", action="store_true")
    sh.add_argument("--bin-dir")
    sh.add_argument("--project-dir")
    sh.add_argument("--state-dir")

    b = sub.add_parser("build", help="根据声明式蓝图搭建并校验新工程")
    b.add_argument("--spec", required=True, help="Blueprint JSON 文件路径")
    b.add_argument("--apply", action="store_true", help="真正写入工程并执行校验")
    b.add_argument("--allow-live", action="store_true", help="允许按蓝图启动后台宿主并做在线验收")
    b.add_argument("--evidence-dir", help="证据包输出目录")
    b.add_argument("--bin-dir")
    b.add_argument("--project-dir")
    b.add_argument("--state-dir")

    v = sub.add_parser("verify", help="离线校验工程结构与资源")
    v.add_argument("project")
    v.add_argument("--bin-dir")
    v.add_argument("--project-dir")
    v.add_argument("--state-dir")

    c = sub.add_parser("compare", help="结构对比两个工程")
    c.add_argument("project_a")
    c.add_argument("project_b")
    c.add_argument("--bin-dir")
    c.add_argument("--project-dir")
    c.add_argument("--state-dir")

    u = sub.add_parser("ui", help="启动 DeepSeek/Codex/Antigravity 风格 Harness 工作台 Web UI")
    u.add_argument("--host", default="127.0.0.1")
    u.add_argument("--port", type=int, default=8765)
    u.add_argument("--no-browser", action="store_true", help="启动时不自动拉起默认浏览器")
    u.add_argument("--bin-dir")
    u.add_argument("--project-dir")
    u.add_argument("--state-dir")

    tm = sub.add_parser("telemetry", help="检测公网连通性（默认百度）并在联网时推送 WebApi 监控数据")
    tm.add_argument("project")
    tm.add_argument("--server-url", help="监控数据接收服务器 URL（留空则仅探测并预览）")
    tm.add_argument("--probe-url", default="https://www.baidu.com", help="公网探测地址（默认百度）")
    tm.add_argument("--no-live", action="store_true", help="不采集实时 WebApi 属性")
    tm.add_argument("--bin-dir")
    tm.add_argument("--project-dir")
    tm.add_argument("--state-dir")

    args = parser.parse_args(argv)
    if args.cmd == "telemetry":
        cfg = RuntimeConfig.load(bin_dir=args.bin_dir, project_dir=args.project_dir, state_dir=args.state_dir)
        out = collect_and_push_telemetry(
            cfg,
            args.project,
            server_url=args.server_url,
            probe_url=args.probe_url,
            live=not args.no_live,
        )
        print(json.dumps(out, ensure_ascii=False, indent=2, default=str))
        return 0 if out.get("ok") else 1
    if args.cmd == "ui":
        import time

        mgr = RunManager(
            HARNESS_ROOT,
            bin_dir=args.bin_dir,
            project_dir=args.project_dir,
            state_dir=args.state_dir,
        )
        srv = HarnessWebServer(mgr, host=args.host, port=args.port)
        host, port = srv.start(open_browser=not args.no_browser)
        print(f"MVPlatform Harness Workbench running at http://{host}:{port}", flush=True)
        try:
            while True:
                time.sleep(0.5)
        except KeyboardInterrupt:
            srv.stop()
        return 0
    if args.cmd == "run":
        acc = (
            AcceptanceSpec.from_mapping(json.loads(Path(args.acceptance).read_text(encoding="utf-8")))
            if args.acceptance
            else None
        )
        loop = VisionHarnessLoop(
            HARNESS_ROOT,
            agent=args.agent,
            bin_dir=args.bin_dir,
            project_dir=args.project_dir,
            state_dir=args.state_dir,
        )
        res = loop.run(
            args.goal,
            args.project,
            reference_project=args.reference,
            acceptance=acc,
            max_iterations=args.max_iters,
            allow_apply=args.apply,
            allow_live=args.allow_live,
            auto_approve=args.auto_approve,
            overwrite=args.overwrite,
            evidence_dir=args.evidence_dir,
            share_dir=args.share_dir,
        )
        print(json.dumps(res.as_dict(), ensure_ascii=False, indent=2, default=str))
        return 0 if res.ok else 1

    if args.cmd == "approve":
        best_params: dict[str, str] = {}
        advisory_report = None
        blueprint = None
        if args.from_evidence:
            rep = json.loads((Path(args.from_evidence) / "report.json").read_text(encoding="utf-8"))
            best_params.update(rep.get("recommended_params") or {})
            advisory_report = rep.get("advisory_report")
            blueprint = rep.get("final_blueprint")
        for item in args.params or []:
            if "=" not in item:
                raise SystemExit(f"--param 格式应为 组件.属性=值，收到: {item}")
            k, v = item.split("=", 1)
            best_params[k.strip()] = v

        allowed = (args.project, args.reference) if args.reference else (args.project,)
        ex = CliExecutor(
            HARNESS_ROOT,
            policy=ExecutionPolicy.full(allowed_projects=allowed, allow_apply=True),
            bin_dir=args.bin_dir,
            project_dir=args.project_dir,
            state_dir=args.state_dir,
        )
        out = ProjectDeployer(ex).deploy(
            args.project,
            best_params=best_params or None,
            reference_project=args.reference,
            evidence_dir=args.evidence_dir,
            share_dir=args.share_dir,
            qapp_ui_dir=args.qapp_ui_dir,
            goal=args.goal,
            blueprint=blueprint,
            advisory_report=advisory_report,
            review_status="approved",
        )
        print(json.dumps(out, ensure_ascii=False, indent=2, default=str))
        return 0 if out.get("ok") else 1

    if args.cmd == "share":
        cfg = RuntimeConfig.load(bin_dir=args.bin_dir, project_dir=args.project_dir, state_dir=args.state_dir)
        if args.import_bundle:
            out = import_shared_project(
                args.project_or_dir,
                cfg,
                target_name=args.as_name,
                overwrite=args.overwrite,
            )
        else:
            if not args.out:
                raise SystemExit("导出共享包时必须指定 --out <目录>")
            out = export_project_share_bundle(cfg, args.project_or_dir, args.out, goal=args.goal)
        print(json.dumps(out, ensure_ascii=False, indent=2, default=str))
        return 0 if out.get("ok") else 1

    if args.cmd == "build":
        raw = json.loads(Path(args.spec).read_text(encoding="utf-8"))
        bp = ProjectBlueprint.from_mapping(raw)
        policy = (
            ExecutionPolicy.full(allowed_projects=(bp.project,), allow_apply=args.apply)
            if args.allow_live
            else ExecutionPolicy.offline_build(allowed_projects=(bp.project,), allow_apply=args.apply)
        )
        builder = ProjectBuilder(
            HARNESS_ROOT,
            policy=policy,
            bin_dir=args.bin_dir,
            project_dir=args.project_dir,
            state_dir=args.state_dir,
        )
        outcome = builder.build(bp, apply=args.apply, evidence_dir=args.evidence_dir)
        print(json.dumps(outcome.as_dict(), ensure_ascii=False, indent=2, default=str))
        return 0 if outcome.ok else 1

    if args.cmd == "verify":
        ex = CliExecutor(
            HARNESS_ROOT,
            policy=ExecutionPolicy.read_only(allowed_projects=(args.project,)),
            bin_dir=args.bin_dir,
            project_dir=args.project_dir,
            state_dir=args.state_dir,
        )
        out = ProjectVerifier(ex).verify(args.project)
        print(json.dumps(out.as_dict(), ensure_ascii=False, indent=2, default=str))
        return 0 if out.passed else 1

    ex = CliExecutor(
        HARNESS_ROOT,
        policy=ExecutionPolicy.read_only(allowed_projects=(args.project_a, args.project_b)),
        bin_dir=args.bin_dir,
        project_dir=args.project_dir,
        state_dir=args.state_dir,
    )
    res = compare_projects(ex, args.project_a, args.project_b)
    print(json.dumps(res, ensure_ascii=False, indent=2, default=str))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
