"""Parser registration for remote-access bootstrap (`remote`)."""

from __future__ import annotations

import argparse
from typing import Any

from . import CommandContext


def _domain():
    """Import the light bootstrap module lazily so ``--help`` stays fast."""
    from .. import ssh_bootstrap

    return ssh_bootstrap


def _run(args: argparse.Namespace) -> Any:
    from ..envelope import CommandResult

    data = _domain().ssh_bootstrap(
        apply=bool(args.apply),
        components=args.components,
        port=args.port,
        force=bool(args.force),
        include_admin_membership=bool(args.include_admin_membership),
    )
    if data.get("preview"):
        pending = len(data.get("commands") or [])
        text = f"OpenSSH 预览: pending={pending} (加 --apply 才会安装/启用)"
    else:
        comps = ",".join(data.get("components") or [])
        text = f"OpenSSH bootstrap 完成: components={comps} ok={data.get('ok')}"
    return CommandResult(data=data, text=text)


def register(
    sub: argparse._SubParsersAction,
    common: argparse.ArgumentParser,
    ctx: CommandContext,
) -> None:
    del ctx  # this domain only needs global/common flags
    remote_p = sub.add_parser(
        "remote",
        parents=[common],
        help="远程访问引导：Windows OpenSSH 检测/按需安装（默认预览）",
    )
    remote_sub = remote_p.add_subparsers(dest="action", required=True)

    p = remote_sub.add_parser(
        "ssh-bootstrap",
        parents=[common],
        help="检测并按需安装 Windows OpenSSH（默认预览；--apply 需管理员；默认仅 client）",
    )
    p.add_argument(
        "--components",
        choices=["client", "server", "both"],
        default="client",
        help="安装组件（默认 client；server/both 会启用 sshd 与 22 端口防火墙规则）",
    )
    p.add_argument("--port", type=int, default=22, help="sshd 端口（仅 server/both 生效）")
    p.add_argument("--force", action="store_true", help="已安装时也重新执行安装/启用命令")
    p.add_argument(
        "--include-admin-membership",
        dest="include_admin_membership",
        action="store_true",
        help="回执附带 Administrators 组成员只读探测（不修改成员）",
    )
    p.add_argument(
        "--apply",
        action="store_true",
        help="显式执行安装/启用命令（需要管理员权限；默认只预览）",
    )
    p.set_defaults(op="remote.ssh_bootstrap", handler=_run)
