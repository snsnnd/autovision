"""Parser registration for declarative post-command automation rules.

Only read-only inspection lives here.  The engine (``vision_cli.automation``)
runs configured rules from the ``cli``/``daemon`` execution hooks; these
subcommands never modify the rules file.
"""

from __future__ import annotations

import argparse

from . import CommandContext


def _run(args: argparse.Namespace, ctx: CommandContext, action: str):
    from .. import automation as automation_mod

    cfg = ctx.cfg(args)
    rules_path = getattr(args, "automation_rules", None)
    if action == "list":
        return automation_mod.automation_list(cfg, rules_path=rules_path)
    return automation_mod.automation_validate(cfg, rules_path=rules_path)


def register(
    sub: argparse._SubParsersAction,
    common: argparse.ArgumentParser,
    ctx: CommandContext,
) -> None:
    parser = sub.add_parser(
        "automation",
        parents=[common],
        help="声明式自动跟随规则：查看与校验（只读；规则执行由公共钩子完成）",
    )
    actions = parser.add_subparsers(dest="action", required=True)

    p = actions.add_parser(
        "list", parents=[common], help="列出已配置的自动跟随规则（只读）"
    )
    p.set_defaults(
        op="automation.list",
        handler=lambda a: _run(a, ctx, "list"),
    )

    p = actions.add_parser(
        "validate", parents=[common], help="校验自动跟随规则文件（只读）"
    )
    p.set_defaults(
        op="automation.validate",
        handler=lambda a: _run(a, ctx, "validate"),
    )
