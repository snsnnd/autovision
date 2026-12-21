"""Parser registration for the self-upgrade command (`upgrade`)."""

from __future__ import annotations

import argparse

from . import CommandContext


def register(
    sub: argparse._SubParsersAction,
    common: argparse.ArgumentParser,
    ctx: CommandContext,
) -> None:
    upgrade_dom = ctx.domain("upgrade")

    p = sub.add_parser(
        "upgrade",
        parents=[common],
        help="从本地 zip 或 Hub Release 下载并执行中断安全的 vcli 升级（默认预览；--apply 需管理员）",
    )
    p.add_argument("--zip", dest="zip_path", help="本地 vcli 发布包 zip")
    p.add_argument("--release", dest="release_id", help="Hub Release ID")
    p.add_argument("--latest", action="store_true", help="使用 --repo 指定仓库的最新 Release")
    p.add_argument("--repo", help="配合 --latest 的 Hub 仓库 UUID 或 slug")
    p.add_argument(
        "--artifact-name",
        default="vcli-*-win64-*.zip",
        help="Release 中 vcli 安装包的名称匹配模式（默认 vcli-*-win64-*.zip）",
    )
    p.add_argument("--root", default=r"D:\vcli", help=r"版本化安装根目录（默认 D:\vcli）")
    p.add_argument("--migrate", action="store_true", help="把扁平安装迁移成 releases/+current（一次性）")
    p.add_argument("--source-root", help="迁移源目录（配合 --migrate；默认当前 -Root）")
    p.add_argument("--keep-releases", type=int, help="保留的 release 数量（默认 2）")
    p.add_argument("--expected-version", help="期望的新版本号；不匹配则失败并回滚")
    p.add_argument("--script", dest="script_path", help="覆盖 scripts/upgrade_vcli.ps1 路径")
    p.add_argument("--timeout", type=float, default=900.0, help="升级脚本超时秒数（默认 900）")
    p.add_argument("--server", help="覆盖 Hub 服务地址")
    p.add_argument("--token", help="覆盖 Hub 令牌")
    p.add_argument("--hub-timeout", type=float, default=30.0, help="Hub HTTP 超时秒数")
    p.add_argument("--skip-daemon", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--skip-task", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--no-elevation-check", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--apply", action="store_true", help="真正下载并执行升级")
    p.set_defaults(
        op="upgrade.run",
        handler=lambda a: upgrade_dom.upgrade(
            ctx.cfg(a),
            zip_path=a.zip_path,
            release_id=a.release_id,
            latest=a.latest,
            repo=a.repo,
            artifact_name=a.artifact_name,
            root=a.root,
            apply=a.apply,
            migrate=a.migrate,
            source_root=a.source_root,
            keep_releases=a.keep_releases,
            expected_version=a.expected_version,
            script_path=a.script_path,
            timeout_seconds=a.timeout,
            skip_daemon=a.skip_daemon,
            skip_task=a.skip_task,
            no_elevation_check=a.no_elevation_check,
            server=a.server,
            token=a.token,
            hub_timeout=a.hub_timeout,
        ),
    )

    p = sub.add_parser(
        "edge-update",
        parents=[common],
        help="按清单校验并切换 AutoVision Edge 版本化运行包（默认预览；--apply 才下载替换；--restart 延迟重启客户端）",
    )
    p.add_argument("--manifest", required=True, help="更新清单 latest.json 的本地路径或 HTTPS/HTTP URL")
    p.add_argument("--root", help=r"Edge 安装根目录（默认 %%LOCALAPPDATA%%\AutoVisionEdge）")
    p.add_argument("--keep-releases", type=int, default=2, help="保留的 release 数量（默认 2）")
    p.add_argument("--apply", action="store_true", help="下载运行包、校验 SHA-256 并切换 current.txt")
    p.add_argument("--restart", action="store_true", help="切换后延迟重启正在运行的 Edge 客户端")
    p.add_argument("--restart-delay", type=float, default=6.0, help="重启前等待秒数（默认 6）")
    p.set_defaults(
        op="edge-update.run",
        handler=lambda a: upgrade_dom.edge_update(
            ctx.cfg(a),
            manifest=a.manifest,
            root=a.root,
            keep_releases=a.keep_releases,
            apply=a.apply,
            restart=a.restart,
            restart_delay_seconds=a.restart_delay,
        ),
    )
