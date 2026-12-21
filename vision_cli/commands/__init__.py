"""Parser registration modules for ``vision_cli``.

:func:`vision_cli.cli.build_parser` owns only the common flags and assembly;
each module in this package registers one functional domain of subcommands via
``register(subparsers, common, ctx)``.  Modules must stay import-light: they may
import stdlib and this package, but never runtime domains.  Domain access goes
through :class:`CommandContext`, whose lazy proxies avoid importing heavy code
while ``--help`` is being built.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from typing import Any, Callable, Mapping


@dataclass(frozen=True)
class CommandContext:
    """Helpers and lazy domain handles injected by ``cli.build_parser``."""

    specs: Any
    cfg: Callable[..., Any]
    json_object: Callable[..., dict]
    flow_planning: Callable[..., Any]
    catalog_list: Callable[..., Any]
    catalog_show: Callable[..., Any]
    catalog_native_refresh: Callable[..., Any]
    snap: Callable[..., Any]
    domains: Mapping[str, Any]

    def domain(self, name: str) -> Any:
        return self.domains[name]


def register_all(
    subparsers: argparse._SubParsersAction,
    common: argparse.ArgumentParser,
    ctx: CommandContext,
) -> None:
    """Register every domain in its historical top-level ``--help`` order."""
    from . import discovery, editing, project, host, runtime
    from . import field, flow, experiment, misc, hub, remote, upgrade, watch, env, automation
    from . import plugin, ui, workspace

    for module in (
        discovery,
        editing,
        project,
        host,
        runtime,
        field,
        flow,
        experiment,
        misc,
        hub,
        remote,
        upgrade,
        watch,
        env,
        automation,
        plugin,
    ):
        module.register(subparsers, common, ctx)
    workspace.register(subparsers, common, ctx.cfg)
    ui.register(subparsers, common, ctx)
