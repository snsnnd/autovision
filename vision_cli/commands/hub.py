"""Parser registration for hub commands (split from cli.build_parser)."""

from __future__ import annotations

import argparse

from . import CommandContext


def _common_without_output_profile(common: argparse.ArgumentParser) -> argparse.ArgumentParser:
    """Clone shared flags for a subcommand that needs its own ``--profile``.

    The global ``--profile`` selects the output profile (human/agent). Runtime
    publishing needs ``--profile minimal|full``, so this parser reuses every
    other shared flag without inheriting the conflicting output-profile action.
    """
    clone = argparse.ArgumentParser(add_help=False)
    for action in common._actions:  # noqa: SLF001 - argparse has no public clone API
        if getattr(action, "dest", None) == "profile":
            continue
        clone._add_action(action)  # noqa: SLF001
    return clone


def register(sub: argparse._SubParsersAction, common: argparse.ArgumentParser, ctx: CommandContext) -> None:
    hub_dom = ctx.domain("hub")

    # hub (private repository, knowledge base & vision project asset bridge)
    hub_common = argparse.ArgumentParser(add_help=False)
    hub_common.add_argument("--server", help="覆盖 Hub 服务地址（默认读取 HUB_URL 或已保存配置）")
    hub_common.add_argument("--token", help="覆盖 Hub 令牌或用于 hub auth 保存（优先使用 HUB_TOKEN / --token-stdin）")
    hub_common.add_argument("--timeout", type=float, default=30.0, help="HTTP 超时秒数（默认 30）")

    hub_p = sub.add_parser("hub", parents=[common], help="连接 D:\\hub 私有仓库与知识库（配置/检索/发布/拉取/依赖同步）")
    hub_sub = hub_p.add_subparsers(dest="action", required=True)

    p = hub_sub.add_parser("auth", parents=[common, hub_common], help="配置 Hub 地址、登录或绑定默认工程/依赖仓库（默认预览，加 --apply 落盘）")
    p.add_argument("--username", help="Hub 用户名（配合 --password-stdin 登录换取令牌）")
    p.add_argument("--password-stdin", action="store_true", help="从标准输入读取 Hub 登录密码（不落盘明文密码）")
    p.add_argument("--token-stdin", action="store_true", help="从标准输入读取已有用户令牌或 hub_agent_* 令牌")
    p.add_argument("--default-project", help="默认 Hub 工程 UUID 或 slug")
    p.add_argument("--deps-repo", help="默认公共 Com_dll 依赖仓库 UUID 或 slug")
    p.add_argument("--index-repo", help="默认跨仓知识总索引仓库 UUID 或 slug")
    p.add_argument("--clear", action="store_true", help="清空已保存的本地 Hub 配置")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="hub.auth", handler=lambda a: hub_dom.hub_auth(
        ctx.cfg(a),
        server=a.server,
        username=a.username,
        password_stdin=a.password_stdin,
        token=a.token,
        token_stdin=a.token_stdin,
        default_project=a.default_project,
        deps_repo=a.deps_repo,
        index_repo=a.index_repo,
        clear=a.clear,
        timeout=a.timeout,
        apply=a.apply,
    ))

    p = hub_sub.add_parser("status", parents=[common, hub_common], help="查看本地 Hub 配置并可选探测远端健康与身份状态")
    p.add_argument("--check", action="store_true", help="连接 Hub 服务端检查 /health/ready 与 /api/v1/me")
    p.set_defaults(op="hub.status", handler=lambda a: hub_dom.hub_status(
        ctx.cfg(a), server=a.server, token=a.token, check=a.check, timeout=a.timeout
    ))

    p = hub_sub.add_parser("projects", parents=[common, hub_common], help="列出可访问的 Hub 工程")
    p.set_defaults(op="hub.projects", handler=lambda a: hub_dom.hub_projects(
        ctx.cfg(a), server=a.server, token=a.token, timeout=a.timeout
    ))

    p = hub_sub.add_parser("repos", parents=[common, hub_common], help="列出 Hub 仓库")
    p.add_argument("--project-hub", help="限定 Hub 工程 UUID 或 slug")
    p.set_defaults(op="hub.repos", handler=lambda a: hub_dom.hub_repos(
        ctx.cfg(a), project_hub=a.project_hub, server=a.server, token=a.token, timeout=a.timeout
    ))

    p = hub_sub.add_parser("search", parents=[common, hub_common], help="检索 Hub `.hub/knowledge/` 知识库（支持单仓或跨仓聚合）")
    p.add_argument("query", help="检索关键词")
    p.add_argument("--repo", help="限定目标仓库 UUID、slug 或 <project>/<repo>（省略则跨可见仓库聚合）")
    p.add_argument("--project-hub", help="限定检索的 Hub 工程 UUID 或 slug")
    p.add_argument("--limit", type=int, default=20)
    p.add_argument("--max-repos", type=int, default=20, help="跨仓检索最大扫描仓库数")
    p.add_argument("--compact", action="store_true", help="精简命中字段，省略大段正文摘要")
    p.set_defaults(op="hub.search", handler=lambda a: hub_dom.hub_search(
        ctx.cfg(a),
        a.query,
        repo=a.repo,
        project_hub=a.project_hub,
        limit=a.limit,
        max_repos=a.max_repos,
        compact=a.compact,
        server=a.server,
        token=a.token,
        timeout=a.timeout,
    ))

    p = hub_sub.add_parser("knowledge-tree", parents=[common, hub_common], help="列出指定 Hub 仓库的知识库目录")
    p.add_argument("repo", help="Hub 仓库 UUID、slug 或 <project>/<repo>")
    p.add_argument("--project-hub", help="Hub 工程 UUID 或 slug")
    p.add_argument("--ref", help="分支、标签或 commit OID")
    p.set_defaults(op="hub.knowledge_tree", handler=lambda a: hub_dom.hub_knowledge_tree(
        ctx.cfg(a), a.repo, project_hub=a.project_hub, ref=a.ref, server=a.server, token=a.token, timeout=a.timeout
    ))

    p = hub_sub.add_parser("knowledge-page", parents=[common, hub_common], help="读取 Hub 知识库指定 Markdown 页面")
    p.add_argument("repo", help="Hub 仓库 UUID、slug 或 <project>/<repo>")
    p.add_argument("--path", required=True, help="知识页相对路径（如 .hub/knowledge/overview.md）")
    p.add_argument("--project-hub", help="Hub 工程 UUID 或 slug")
    p.add_argument("--ref", help="分支或标签")
    p.add_argument("--oid", help="固定 commit OID")
    p.set_defaults(op="hub.knowledge_page", handler=lambda a: hub_dom.hub_knowledge_page(
        ctx.cfg(a), a.repo, path=a.path, project_hub=a.project_hub, ref=a.ref, oid=a.oid,
        server=a.server, token=a.token, timeout=a.timeout
    ))

    p = hub_sub.add_parser("publish", parents=[common, hub_common], help="将本地视觉工程按标准结构打包发布到 Hub（可选 --env-root 清单；默认预览，加 --apply 提交）")
    p.add_argument("project", help="本地视觉工程名或 .xml 路径")
    p.add_argument("--repo", required=True, help="目标 Hub 仓库 UUID、slug 或 <project>/<repo>")
    p.add_argument("--project-hub", help="目标 Hub 工程 UUID 或 slug")
    p.add_argument("--create-repo", action="store_true", help="目标仓库不存在时自动创建")
    p.add_argument("--branch", help="目标分支（Agent 令牌默认自动写 refs/heads/agent/<project>）")
    p.add_argument("--message", help="提交说明")
    p.add_argument("--goal", help="工程业务目标说明（写入 BRIEF.md 与知识库）")
    p.add_argument("--env-root", help="可选本地 MVP 环境根目录：只读生成 env.inventory.json，不上传运行时文件内容")
    p.add_argument("--target-platform", help="写入 .hub/pipeline*.json 的目标运行平台（如 windows-x64）")
    p.add_argument("--target-label", action="append", dest="target_labels", help="写入 pipeline 的目标标签 key=value（可重复）")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="hub.publish", handler=lambda a: hub_dom.hub_publish(
        ctx.cfg(a),
        a.project,
        repo=a.repo,
        project_hub=a.project_hub,
        create_repo=a.create_repo,
        branch=a.branch,
        message=a.message,
        goal=a.goal,
        env_root=a.env_root,
        target_platform=a.target_platform,
        target_labels=a.target_labels,
        server=a.server,
        token=a.token,
        timeout=a.timeout,
        apply=a.apply,
    ))

    p = hub_sub.add_parser("pull", parents=[common, hub_common], help="从 Hub 拉取视觉工程、核对依赖并导入本地工作区（默认预览，加 --apply 落盘）")
    p.add_argument("repo", help="源 Hub 仓库 UUID、slug 或 <project>/<repo>")
    p.add_argument("--project-hub", help="源 Hub 工程 UUID 或 slug")
    p.add_argument("--ref", help="指定分支、标签或 commit OID（默认取仓库默认分支）")
    p.add_argument("--as", dest="as_name", help="导入到本地工程目录时的重命名")
    p.add_argument("--overwrite", action="store_true", help="覆盖本地同名工程（自动备份旧文件）")
    p.add_argument("--no-memos", action="store_true", help="导入时不合并仓库内的 memos.json")
    p.add_argument("--with-deps", action="store_true", help="若本地缺少非可选 Com_dll，尝试从公共依赖仓库自动补齐")
    p.add_argument("--deps-repo", help="覆盖公共依赖仓库 UUID 或 slug")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="hub.pull", handler=lambda a: hub_dom.hub_pull(
        ctx.cfg(a),
        a.repo,
        project_hub=a.project_hub,
        ref=a.ref,
        as_name=a.as_name,
        overwrite=a.overwrite,
        with_memos=not a.no_memos,
        with_deps=a.with_deps,
        deps_repo=a.deps_repo,
        server=a.server,
        token=a.token,
        timeout=a.timeout,
        apply=a.apply,
    ))

    p = hub_sub.add_parser(
        "runtime-publish",
        parents=[_common_without_output_profile(common), hub_common],
        help="上传显式运行时制品包（默认预览，加 --apply 提交）",
    )
    p.add_argument("source_root", help="运行时源目录（按所选 profile 采集运行时文件）")
    p.add_argument("--repo", required=True, help="运行时仓库 UUID、slug 或 <project>/<repo>")
    p.add_argument("--project-hub")
    p.add_argument("--branch")
    p.add_argument("--message")
    p.add_argument(
        "--profile",
        dest="runtime_profile",
        choices=("minimal", "full"),
        default="minimal",
        help="运行时采集范围：minimal（默认，仅 MVP 必需运行时）或 full（广泛扫描但仍排除工程/日志等）",
    )
    p.add_argument("--apply", action="store_true")
    p.add_argument("--repack", action="store_true",
                   help="强制重新打包小文件为 16-32 MiB pack（用于把旧清单迁移到分块/pack 传输）")
    p.set_defaults(op="hub.runtime_publish", handler=lambda a: hub_dom.hub_runtime_publish(
        ctx.cfg(a), a.source_root, repo=a.repo, project_hub=a.project_hub, branch=a.branch,
        message=a.message, profile=a.runtime_profile, server=a.server, token=a.token,
        timeout=a.timeout, apply=a.apply, repack=a.repack))

    p = hub_sub.add_parser("runtime-pull", parents=[common, hub_common], help="拉取运行时制品到隔离目录（默认预览，加 --apply 落盘）")
    p.add_argument("repo", help="运行时仓库 UUID、slug 或 <project>/<repo>")
    p.add_argument("--target", dest="target_dir", required=True, help="隔离目标目录")
    p.add_argument("--project-hub")
    p.add_argument("--ref")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="hub.runtime_pull", handler=lambda a: hub_dom.hub_runtime_pull(
        ctx.cfg(a), a.repo, target_dir=a.target_dir, project_hub=a.project_hub, ref=a.ref,
        server=a.server, token=a.token, timeout=a.timeout, apply=a.apply))

    p = hub_sub.add_parser("assemble", parents=[common], help="将已拉取的工程和运行时组合成隔离 Workspace（默认预览，加 --apply 落盘）")
    p.add_argument("--project-source", dest="project_source", required=True, help="已拉取工程目录")
    p.add_argument("--runtime-dir", required=True, help="已拉取运行时目录")
    p.add_argument("--target", dest="target_dir", required=True, help="Workspace 隔离目标目录")
    p.add_argument("--environment", help="可选环境声明 JSON")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="hub.assemble", handler=lambda a: hub_dom.hub_assemble(
        ctx.cfg(a), project_dir=a.project_source, runtime_dir=a.runtime_dir,
        target_dir=a.target_dir, environment=a.environment, apply=a.apply))

    p = hub_sub.add_parser("deps-publish", parents=[common, hub_common], help="上传公共 Com_dll 依赖到 Hub 附件库并更新 deps-manifest.json（默认预览，加 --apply 生效）")
    p.add_argument("files", nargs="+", help="待上传的 DLL 或依赖文件路径")
    p.add_argument("--repo", help="公共依赖仓库 UUID 或 slug（默认取 hub auth 配置）")
    p.add_argument("--project-hub", help="Hub 工程 UUID 或 slug")
    p.add_argument("--branch", help="更新 deps-manifest.json 的分支")
    p.add_argument("--message", help="提交说明")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="hub.deps_publish", handler=lambda a: hub_dom.hub_deps_publish(
        ctx.cfg(a),
        a.files,
        repo=a.repo,
        project_hub=a.project_hub,
        branch=a.branch,
        message=a.message,
        server=a.server,
        token=a.token,
        timeout=a.timeout,
        apply=a.apply,
    ))

    p = hub_sub.add_parser("deps-sync", parents=[common, hub_common], help="检查并从 Hub 公共依赖仓库同步缺失的 Com_dll（默认预览，加 --apply 落盘）")
    p.add_argument("--project", help="仅检查同步指定本地工程声明的库文件（省略则同步依赖清单全部项）")
    p.add_argument("--repo", help="公共依赖仓库 UUID 或 slug（默认取 hub auth 配置）")
    p.add_argument("--project-hub", help="Hub 工程 UUID 或 slug")
    p.add_argument("--ref", help="deps-manifest.json 所在分支/OID")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="hub.deps_sync", handler=lambda a: hub_dom.hub_deps_sync(
        ctx.cfg(a),
        project=a.project,
        repo=a.repo,
        project_hub=a.project_hub,
        ref=a.ref,
        server=a.server,
        token=a.token,
        timeout=a.timeout,
        apply=a.apply,
    ))

    p = hub_sub.add_parser("runners", parents=[common, hub_common], help="列出已注册的 Hub Runner（需管理员）")
    p.set_defaults(op="hub.runners", handler=lambda a: hub_dom.hub_runners(
        ctx.cfg(a), server=a.server, token=a.token, timeout=a.timeout
    ))

    p = hub_sub.add_parser("runner-register", parents=[common, hub_common], help="注册现场 Runner 并可选保存 hub_runner_* 凭据（默认预览，加 --apply 生效）")
    p.add_argument("name", help="Runner 节点名称（如 line1-win64）")
    p.add_argument("--platform", default="", help="精确匹配平台标识（如 windows-x64）")
    p.add_argument("--label", action="append", dest="labels", help="Runner 能力标签 key=value（可重复）")
    p.add_argument("--save", action="store_true", help="将一次性 hub_runner_* 凭据保存至 .state/hub/runner.json")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="hub.runner_register", handler=lambda a: hub_dom.hub_runner_register(
        ctx.cfg(a),
        a.name,
        platform=a.platform,
        labels=a.labels,
        save=a.save,
        server=a.server,
        token=a.token,
        timeout=a.timeout,
        apply=a.apply,
    ))

    p = hub_sub.add_parser("runner-update", parents=[common, hub_common], help="更新 Hub Runner 名称/平台/标签/最大并发/状态（If-Match CAS，默认预览，加 --apply 生效）")
    p.add_argument("runner_id", help="Runner UUID")
    p.add_argument("--name", help="新名称")
    p.add_argument("--platform", help="新的 platform（可传空字符串清除）")
    p.add_argument("--label", action="append", dest="labels", help="替换后的完整标签 key=value（可重复；整体替换当前 labels）")
    p.add_argument("--clear-labels", action="store_true", help="清空全部 labels")
    p.add_argument("--max-concurrency", type=int, help="最大并发 1–64")
    p.add_argument("--status", choices=["ready", "draining", "disabled"], help="调度状态")
    p.add_argument("--version", type=int, help="显式 CAS 版本号（省略则自动读取当前版本）")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="hub.runner_update", handler=lambda a: hub_dom.hub_runner_update(
        ctx.cfg(a), a.runner_id, name=a.name, platform=a.platform, labels=a.labels,
        clear_labels=a.clear_labels, max_concurrency=a.max_concurrency, status=a.status,
        version=a.version, server=a.server, token=a.token, timeout=a.timeout, apply=a.apply,
    ))

    p = hub_sub.add_parser("runner-restore", parents=[common, hub_common], help="将 disabled 的 Hub Runner 恢复为 ready（默认预览，加 --apply 生效）")
    p.add_argument("runner_id", help="Runner UUID")
    p.add_argument("--version", type=int, help="显式 CAS 版本号（省略则自动读取当前版本）")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="hub.runner_restore", handler=lambda a: hub_dom.hub_runner_restore(
        ctx.cfg(a), a.runner_id, version=a.version, server=a.server, token=a.token,
        timeout=a.timeout, apply=a.apply,
    ))

    p = hub_sub.add_parser("runner-delete", parents=[common, hub_common], help="永久删除已停用且无运行中任务的 Hub Runner（默认预览，加 --apply 生效）")
    p.add_argument("runner_id", help="Runner UUID")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="hub.runner_delete", handler=lambda a: hub_dom.hub_runner_delete(
        ctx.cfg(a), a.runner_id, server=a.server, token=a.token,
        timeout=a.timeout, apply=a.apply,
    ))

    p = hub_sub.add_parser("runner-run", parents=[common, hub_common], help="在现场工控机运行机器级 Option A Hub Runner；支持多实例注册表、任务实例路由与 --default-instance")
    p.add_argument("--runner-token", help="覆盖 hub_runner_* 凭据（默认读 HUB_RUNNER_TOKEN 或 .state/hub/runner.json）")
    p.add_argument("--once", action="store_true", help="仅轮询并执行至多一个任务后退出")
    p.add_argument("--poll-seconds", type=float, default=2.0, help="空闲轮询间隔秒数（默认 2）")
    p.add_argument("--heartbeat-seconds", type=float, default=15.0, help="任务执行期间心跳间隔秒数（默认 15）")
    p.add_argument("--max-jobs", type=int, help="最多执行 N 个任务后退出")
    p.add_argument("--keep-workspace", action="store_true", help="保留临时工作目录用于排障")
    p.add_argument("--default-instance", default="main", help="任务未指定实例时使用的本机实例 ID 或名称（默认 main）")
    p.set_defaults(op="hub.runner_run", handler=lambda a: hub_dom.hub_runner_run(
        ctx.cfg(a),
        server=a.server,
        runner_token=a.runner_token,
        once=a.once,
        poll_seconds=a.poll_seconds,
        heartbeat_seconds=a.heartbeat_seconds,
        max_jobs=a.max_jobs,
        keep_workspace=a.keep_workspace,
        default_instance=a.default_instance,
    ))

    p = hub_sub.add_parser("deploy", parents=[common, hub_common], help="触发远端现场部署 Job（默认预览，加 --apply 入队，可选 --wait 拉取回执）")
    p.add_argument("repo", help="目标仓库 UUID、slug 或 <project>/<repo>")
    p.add_argument("--project-hub", help="Hub 工程 UUID 或 slug")
    p.add_argument("--ref", help="指定分支或标签（默认取仓库默认分支）")
    p.add_argument("--commit", dest="commit_oid", help="显式固定 40 位 commit OID")
    p.add_argument("--pipeline", default=".hub/pipelines/deploy.json", help="流水线路径（默认 .hub/pipelines/deploy.json）")
    p.add_argument("--wait", action="store_true", help="等待 Job 结束并返回日志与制品清单")
    p.add_argument("--poll-seconds", type=float, default=1.0)
    p.add_argument("--wait-timeout", type=float, default=300.0)
    p.add_argument("--download-artifacts", help="将产出的制品下载到指定目录")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="hub.deploy", handler=lambda a: hub_dom.hub_deploy(
        ctx.cfg(a),
        a.repo,
        project_hub=a.project_hub,
        ref=a.ref,
        commit_oid=a.commit_oid,
        pipeline_path=a.pipeline,
        wait=a.wait,
        poll_seconds=a.poll_seconds,
        timeout_seconds=a.wait_timeout,
        download_artifacts=a.download_artifacts,
        server=a.server,
        token=a.token,
        timeout=a.timeout,
        apply=a.apply,
    ))

    p = hub_sub.add_parser("remote-diagnose", parents=[common, hub_common], help="触发远端现场健康诊断与 NG 拼图采集 Job（默认预览，加 --apply 入队）")
    p.add_argument("repo", help="目标仓库 UUID、slug 或 <project>/<repo>")
    p.add_argument("--project-hub", help="Hub 工程 UUID 或 slug")
    p.add_argument("--ref", help="指定分支或标签")
    p.add_argument("--commit", dest="commit_oid", help="显式固定 40 位 commit OID")
    p.add_argument("--pipeline", default=".hub/pipelines/diagnose.json", help="流水线路径（默认 .hub/pipelines/diagnose.json）")
    p.add_argument("--wait", action="store_true", help="等待 Job 结束并拉取报告")
    p.add_argument("--poll-seconds", type=float, default=1.0)
    p.add_argument("--wait-timeout", type=float, default=300.0)
    p.add_argument("--download-artifacts", help="将诊断报告和 NG 拼图下载到指定目录")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="hub.remote_diagnose", handler=lambda a: hub_dom.hub_remote_diagnose(
        ctx.cfg(a),
        a.repo,
        project_hub=a.project_hub,
        ref=a.ref,
        commit_oid=a.commit_oid,
        pipeline_path=a.pipeline,
        wait=a.wait,
        poll_seconds=a.poll_seconds,
        timeout_seconds=a.wait_timeout,
        download_artifacts=a.download_artifacts,
        server=a.server,
        token=a.token,
        timeout=a.timeout,
        apply=a.apply,
    ))

    p = hub_sub.add_parser("jobs", parents=[common, hub_common], help="列出仓库关联的 Hub Job")
    p.add_argument("repo", help="Hub 仓库 UUID、slug 或 <project>/<repo>")
    p.add_argument("--project-hub", help="Hub 工程 UUID 或 slug")
    p.set_defaults(op="hub.jobs", handler=lambda a: hub_dom.hub_jobs(
        ctx.cfg(a), a.repo, project_hub=a.project_hub, server=a.server, token=a.token, timeout=a.timeout
    ))

    p = hub_sub.add_parser("job", parents=[common, hub_common], help="查询或等待单个 Job 状态、日志与制品")
    p.add_argument("job_id", help="Job UUID")
    p.add_argument("--wait", action="store_true", help="轮询等待直至终态")
    p.add_argument("--logs", action="store_true", help="拉取全部日志")
    p.add_argument("--poll-seconds", type=float, default=1.0)
    p.add_argument("--wait-timeout", type=float, default=300.0)
    p.add_argument("--download-artifacts", help="将产出的制品下载到指定目录")
    p.set_defaults(op="hub.job", handler=lambda a: hub_dom.hub_job(
        ctx.cfg(a),
        a.job_id,
        wait=a.wait,
        logs=a.logs,
        poll_seconds=a.poll_seconds,
        timeout_seconds=a.wait_timeout,
        download_artifacts=a.download_artifacts,
        server=a.server,
        token=a.token,
        timeout=a.timeout,
    ))

    p = hub_sub.add_parser("job-cancel", parents=[common, hub_common], help="取消排队或运行中的 Job（默认预览，加 --apply 请求取消）")
    p.add_argument("job_id", help="Job UUID")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="hub.job_cancel", handler=lambda a: hub_dom.hub_job_cancel(
        ctx.cfg(a), a.job_id, server=a.server, token=a.token, timeout=a.timeout, apply=a.apply
    ))

    p = hub_sub.add_parser("field-diagnose", parents=[common], help="在现场收集工程诊断、缓冲 NG 拼图与基线摘要到输出目录")
    p.add_argument("project", help="本地视觉工程名")
    p.add_argument("--out-dir", default="diag_report", help="报告输出目录（默认 diag_report）")
    p.add_argument("--live", action="store_true", help="尝试实时探测运行中宿主指标")
    p.add_argument("--no-collage", action="store_true", help="不生成 NG 拼图")
    p.add_argument("--no-baseline", action="store_true", help="不自动运行黄金样本基线")
    p.set_defaults(op="hub.field_diagnose", handler=lambda a: hub_dom.hub_field_diagnose(
        ctx.cfg(a),
        a.project,
        out_dir=a.out_dir,
        live=a.live,
        with_collage=not a.no_collage,
        with_baseline=not a.no_baseline,
    ))

    p = hub_sub.add_parser("field-deploy", parents=[common], help="在现场导入解压后的工程包、校验资源并产出部署报告（默认预览，加 --apply 生效）")
    p.add_argument("--bundle-dir", default="project", help="解压后的 share bundle 目录（默认 project）")
    p.add_argument("--as", dest="as_name", help="导入本地的工程名")
    p.add_argument("--out-dir", default="deploy_report", help="部署报告输出目录（默认 deploy_report）")
    p.add_argument("--no-overwrite", action="store_true", help="目标工程已存在时不覆盖")
    p.add_argument("--no-deps", action="store_true", help="跳过自动补齐缺失 Com_dll")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="hub.field_deploy", handler=lambda a: hub_dom.hub_field_deploy(
        ctx.cfg(a),
        bundle_dir=a.bundle_dir,
        as_name=a.as_name,
        out_dir=a.out_dir,
        overwrite=not a.no_overwrite,
        with_deps=not a.no_deps,
        apply=a.apply,
    ))

    p = hub_sub.add_parser("release-publish", parents=[common, hub_common], help="从已成功的 build Job 创建不可变 Release 快照（默认预览，加 --apply 生效）")
    p.add_argument("repo", help="目标仓库 UUID、slug 或 <project>/<repo>")
    p.add_argument("--job", required=True, dest="build_job_id", help="同仓库已成功 build Job UUID")
    p.add_argument("--version-label", required=True, help="发布版本号标签（如 v1.0.0）")
    p.add_argument("--project-hub", help="Hub 工程 UUID 或 slug")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="hub.release_publish", handler=lambda a: hub_dom.hub_release_publish(
        ctx.cfg(a),
        a.repo,
        build_job_id=a.build_job_id,
        version_label=a.version_label,
        project_hub=a.project_hub,
        server=a.server,
        token=a.token,
        timeout=a.timeout,
        apply=a.apply,
    ))

    p = hub_sub.add_parser("releases", parents=[common, hub_common], help="列出仓库下的 Release 发布快照")
    p.add_argument("repo", help="Hub 仓库 UUID、slug 或 <project>/<repo>")
    p.add_argument("--project-hub", help="Hub 工程 UUID 或 slug")
    p.set_defaults(op="hub.releases", handler=lambda a: hub_dom.hub_releases(
        ctx.cfg(a), a.repo, project_hub=a.project_hub, server=a.server, token=a.token, timeout=a.timeout
    ))

    p = hub_sub.add_parser("release-rollout", parents=[common, hub_common], help="将 Release 批量部署到匹配的 Hub 环境（默认预览，加 --apply 入队，可选 --wait）")
    p.add_argument("release_id", help="Release UUID")
    p.add_argument("--env", action="append", dest="env_refs", help="限定环境 UUID/slug/name（可重复；省略则匹配全部）")
    p.add_argument("--project-hub", help="Hub 工程 UUID 或 slug")
    p.add_argument("--platform", help="仅匹配 target_platform（如 windows-x64）")
    p.add_argument("--label", action="append", dest="labels", help="仅匹配 target_labels key=value（可重复）")
    p.add_argument("--wait", action="store_true", help="等待所有部署到达终态")
    p.add_argument("--poll-seconds", type=float, default=1.0, help="等待轮询间隔秒数")
    p.add_argument("--wait-timeout", type=float, default=300.0, help="单个部署等待超时秒数")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="hub.release_rollout", handler=lambda a: hub_dom.hub_release_rollout(
        ctx.cfg(a),
        a.release_id,
        env_refs=a.env_refs,
        project_hub=a.project_hub,
        platform=a.platform,
        labels=a.labels,
        wait=a.wait,
        poll_seconds=a.poll_seconds,
        wait_timeout_seconds=a.wait_timeout,
        server=a.server,
        token=a.token,
        timeout=a.timeout,
        apply=a.apply,
    ))

    p = hub_sub.add_parser("env-create", parents=[common, hub_common], help="创建 Hub 部署环境并绑定目标 platform/labels（默认预览，加 --apply 生效）")
    p.add_argument("slug", help="环境标识（小写字母/数字/短横线）")
    p.add_argument("--name", required=True, help="环境显示名称")
    p.add_argument("--project-hub", help="Hub 工程 UUID 或 slug")
    p.add_argument("--description", default="", help="环境说明")
    p.add_argument("--platform", default="", help="匹配 Runner platform（如 windows-x64）")
    p.add_argument("--label", action="append", dest="labels", help="匹配 Runner 标签 key=value（可重复）")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="hub.env_create", handler=lambda a: hub_dom.hub_env_create(
        ctx.cfg(a),
        a.slug,
        name=a.name,
        project_hub=a.project_hub,
        description=a.description,
        platform=a.platform,
        labels=a.labels,
        server=a.server,
        token=a.token,
        timeout=a.timeout,
        apply=a.apply,
    ))

    p = hub_sub.add_parser("envs", parents=[common, hub_common], help="列出 Hub 部署环境")
    p.add_argument("--project-hub", help="限定 Hub 工程 UUID 或 slug")
    p.set_defaults(op="hub.envs", handler=lambda a: hub_dom.hub_envs(
        ctx.cfg(a), project_hub=a.project_hub, server=a.server, token=a.token, timeout=a.timeout
    ))

    p = hub_sub.add_parser("env-update", parents=[common, hub_common], help="更新 Hub 部署环境配置/状态（CAS 保护，默认预览，加 --apply 生效）")
    p.add_argument("env", help="环境 UUID、slug 或 <project>/<env>")
    p.add_argument("--project-hub", help="Hub 工程 UUID 或 slug")
    p.add_argument("--name")
    p.add_argument("--description")
    p.add_argument("--platform", help="新的 target_platform")
    p.add_argument("--label", action="append", dest="labels", help="新的 target_labels key=value（可重复）")
    p.add_argument("--state", choices=["active", "blocked"])
    p.add_argument("--version", type=int, help="显式 CAS 版本号（省略则自动读取当前版本）")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="hub.env_update", handler=lambda a: hub_dom.hub_env_update(
        ctx.cfg(a),
        a.env,
        project_hub=a.project_hub,
        name=a.name,
        description=a.description,
        platform=a.platform,
        labels=a.labels,
        state=a.state,
        version=a.version,
        server=a.server,
        token=a.token,
        timeout=a.timeout,
        apply=a.apply,
    ))

    p = hub_sub.add_parser("env-delete", parents=[common, hub_common], help="删除 Hub 部署环境（默认预览，加 --apply 生效）")
    p.add_argument("env", help="环境 UUID、slug 或 <project>/<env>")
    p.add_argument("--project-hub", help="Hub 工程 UUID 或 slug")
    p.add_argument("--version", type=int)
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="hub.env_delete", handler=lambda a: hub_dom.hub_env_delete(
        ctx.cfg(a),
        a.env,
        project_hub=a.project_hub,
        version=a.version,
        server=a.server,
        token=a.token,
        timeout=a.timeout,
        apply=a.apply,
    ))

    p = hub_sub.add_parser("ssh", parents=[common, hub_common], help="通过 Hub 短期证书打开环境 SSH 会话（--print 仅打印命令，--dry-run 仅展示计划）")
    p.add_argument("environment", help="Hub 环境 UUID/slug；环境查询失败时按 SSH host 回退")
    p.add_argument("--ttl", type=int, default=600, help="证书有效期秒数（默认 600）")
    p.add_argument("--user", help="SSH 用户名（仅 host_fallback 生效；环境配置存在时必须匹配 username）")
    p.add_argument("--port", type=int, default=None, help="SSH 端口（仅 host_fallback；环境模式以证书响应 port 为准）")
    p.add_argument("--print", dest="print_command", action="store_true", help="仅打印等价 ssh 命令，不执行")
    p.add_argument("--dry-run", action="store_true", help="仅展示连接计划与证书元数据，不执行 ssh")
    p.add_argument("--identity", help="复用已有私钥（默认在临时目录生成 Ed25519 密钥对）")
    p.set_defaults(op="hub.ssh", handler=lambda a: hub_dom.hub_ssh(
        ctx.cfg(a),
        a.environment,
        ttl=a.ttl,
        user=a.user,
        port=a.port,
        print_command=a.print_command,
        dry_run=a.dry_run,
        identity=a.identity,
        server=a.server,
        token=a.token,
        timeout=a.timeout,
    ))

    p = hub_sub.add_parser("release-deploy", parents=[common, hub_common], help="将不可变 Release 部署到指定环境（执行 .hub/deploy.json + health_check）")
    p.add_argument("env", help="环境 UUID、slug 或 <project>/<env>")
    p.add_argument("--release", required=True, dest="release_id", help="Release UUID")
    p.add_argument("--project-hub", help="Hub 工程 UUID 或 slug")
    p.add_argument("--wait", action="store_true")
    p.add_argument("--poll-seconds", type=float, default=1.0)
    p.add_argument("--wait-timeout", type=float, default=300.0)
    p.add_argument("--download-artifacts", help="下载部署关联 Job 的制品到指定目录")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="hub.release_deploy", handler=lambda a: hub_dom.hub_release_deploy(
        ctx.cfg(a),
        a.env,
        release_id=a.release_id,
        project_hub=a.project_hub,
        wait=a.wait,
        poll_seconds=a.poll_seconds,
        timeout_seconds=a.wait_timeout,
        download_artifacts=a.download_artifacts,
        server=a.server,
        token=a.token,
        timeout=a.timeout,
        apply=a.apply,
    ))

    p = hub_sub.add_parser("deployments", parents=[common, hub_common], help="列出环境的部署历史")
    p.add_argument("env", help="环境 UUID、slug 或 <project>/<env>")
    p.add_argument("--project-hub", help="Hub 工程 UUID 或 slug")
    p.set_defaults(op="hub.deployments", handler=lambda a: hub_dom.hub_deployments(
        ctx.cfg(a), a.env, project_hub=a.project_hub, server=a.server, token=a.token, timeout=a.timeout
    ))

    p = hub_sub.add_parser("deployment", parents=[common, hub_common], help="查询或等待单个 Deployment 状态、关联 Job 日志与制品")
    p.add_argument("deployment_id", help="Deployment UUID")
    p.add_argument("--wait", action="store_true")
    p.add_argument("--logs", action="store_true")
    p.add_argument("--poll-seconds", type=float, default=1.0)
    p.add_argument("--wait-timeout", type=float, default=300.0)
    p.add_argument("--download-artifacts")
    p.set_defaults(op="hub.deployment", handler=lambda a: hub_dom.hub_deployment(
        ctx.cfg(a),
        a.deployment_id,
        wait=a.wait,
        logs=a.logs,
        poll_seconds=a.poll_seconds,
        timeout_seconds=a.wait_timeout,
        download_artifacts=a.download_artifacts,
        server=a.server,
        token=a.token,
        timeout=a.timeout,
    ))

    p = hub_sub.add_parser("deployment-rollback", parents=[common, hub_common], help="从已成功部署回滚到环境上一版本（默认预览，加 --apply 生效）")
    p.add_argument("deployment_id", help="已成功 Deployment UUID")
    p.add_argument("--version", type=int)
    p.add_argument("--wait", action="store_true")
    p.add_argument("--poll-seconds", type=float, default=1.0)
    p.add_argument("--wait-timeout", type=float, default=300.0)
    p.add_argument("--download-artifacts")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="hub.deployment_rollback", handler=lambda a: hub_dom.hub_deployment_rollback(
        ctx.cfg(a),
        a.deployment_id,
        version=a.version,
        wait=a.wait,
        poll_seconds=a.poll_seconds,
        timeout_seconds=a.wait_timeout,
        download_artifacts=a.download_artifacts,
        server=a.server,
        token=a.token,
        timeout=a.timeout,
        apply=a.apply,
    ))

    p = hub_sub.add_parser("deployment-cancel", parents=[common, hub_common], help="取消排队或运行中的部署（默认预览，加 --apply 生效）")
    p.add_argument("deployment_id", help="Deployment UUID")
    p.add_argument("--version", type=int)
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="hub.deployment_cancel", handler=lambda a: hub_dom.hub_deployment_cancel(
        ctx.cfg(a),
        a.deployment_id,
        version=a.version,
        server=a.server,
        token=a.token,
        timeout=a.timeout,
        apply=a.apply,
    ))

    p = hub_sub.add_parser("deployment-reconcile", parents=[common, hub_common], help="对账处于 unknown 状态的部署（默认预览，加 --apply 生效）")
    p.add_argument("deployment_id", help="处于 unknown 状态的 Deployment UUID")
    p.add_argument("--observed", required=True, choices=["succeeded", "failed", "rolled_back"], help="现场实际核查结果")
    p.add_argument("--release", dest="release_id", help="可选指定当前实际生效 Release UUID")
    p.add_argument("--version", type=int)
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="hub.deployment_reconcile", handler=lambda a: hub_dom.hub_deployment_reconcile(
        ctx.cfg(a),
        a.deployment_id,
        observed=a.observed,
        release_id=a.release_id,
        version=a.version,
        server=a.server,
        token=a.token,
        timeout=a.timeout,
        apply=a.apply,
    ))
