"""Environment inventory and isolated-restore CLI commands."""

from __future__ import annotations

import argparse

from . import CommandContext


def register(
    subparsers: argparse._SubParsersAction,
    common: argparse.ArgumentParser,
    ctx: CommandContext,
) -> None:
    env_dom = ctx.domain("env")
    p = subparsers.add_parser(
        "env", parents=[common], help="MVP 环境清点、恢复计划与隔离恢复"
    )
    env_sub = p.add_subparsers(dest="action", required=True)

    p = env_sub.add_parser(
        "inventory",
        parents=[common],
        help="只读扫描 MVP 部署目录，按 project/dependencies/machine_config/evidence/unknown 生成环境清单",
    )
    p.add_argument("root", help="MVP 部署根目录（如 bin_V2646-binCCD3）")
    p.add_argument("--no-hash", dest="no_hash", action="store_true", help="只记录大小/mtime，不计算 SHA-256")
    p.add_argument("--hash-max-bytes", dest="hash_max_bytes", type=int,
                   help="超过该字节数的文件跳过 hash（仍记录 size）")
    p.add_argument("--role-overrides", dest="role_overrides",
                   help="JSON 文件：相对路径到 runtime/dependencies/unknown 的显式覆盖")
    p.set_defaults(op="env.inventory", handler=lambda a: env_dom.env_inventory(
        ctx.cfg(a), a.root, hash_files=not getattr(a, "no_hash", False),
        max_hash_bytes=getattr(a, "hash_max_bytes", None),
        role_overrides=env_dom._load_role_overrides(getattr(a, "role_overrides", None)),
    ))

    p = env_sub.add_parser(
        "plan", parents=[common],
        help="读取环境清单并生成恢复计划（只读，不复制文件）",
    )
    p.add_argument("inventory_file")
    p.add_argument("--category", action="append", dest="categories",
                   help="恢复类别（project/dependencies/machine_config；可重复）")
    p.set_defaults(op="env.plan", handler=lambda a: env_dom.env_plan(
        ctx.cfg(a), a.inventory_file, categories=a.categories,
    ))

    p = env_sub.add_parser(
        "restore", parents=[common],
        help="按环境清单恢复 project/dependencies/machine_config 到隔离目录（默认预览，加 --apply 复制）",
    )
    p.add_argument("inventory_file")
    p.add_argument("--to", dest="target", required=True, help="隔离目标目录")
    p.add_argument("--category", action="append", dest="categories",
                   help="恢复类别（project/dependencies/machine_config；可重复）")
    p.add_argument("--no-verify", dest="no_verify", action="store_true",
                   help="跳过复制后的 SHA-256 复检（不推荐）")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="env.restore", handler=lambda a: env_dom.env_restore(
        ctx.cfg(a), a.inventory_file, a.target,
        categories=a.categories, apply=a.apply,
        verify_hashes=not getattr(a, "no_verify", False),
    ))
