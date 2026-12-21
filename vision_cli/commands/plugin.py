"""Parser registration for the drop-in external plugin (`plugin`) domain."""

from __future__ import annotations

import argparse

from . import CommandContext


def register(sub: argparse._SubParsersAction, common: argparse.ArgumentParser, ctx: CommandContext) -> None:
    plugin_dom = ctx.domain("plugin")
    parser = sub.add_parser(
        "plugin",
        parents=[common],
        help="外挂小工具插件：发现、校验与执行（drop-in 目录，无需修改源码）",
    )
    actions = parser.add_subparsers(dest="action", required=True)

    p = actions.add_parser(
        "list", parents=[common], help="列出外挂插件及可用小工具动作（只读）"
    )
    p.set_defaults(op="plugin.list", handler=lambda a: plugin_dom.plugin_list(ctx.cfg(a)))

    p = actions.add_parser(
        "show", parents=[common], help="查看外挂插件/动作的说明、参数与危险级别（只读）"
    )
    p.add_argument("target", help="插件 id 或完整动作 id（如 firewall 或 firewall.status）")
    p.set_defaults(op="plugin.show", handler=lambda a: plugin_dom.plugin_show(ctx.cfg(a), a.target))

    p = actions.add_parser(
        "validate", parents=[common], help="校验外挂插件清单与入口（只读）"
    )
    p.set_defaults(op="plugin.validate", handler=lambda a: plugin_dom.plugin_validate(ctx.cfg(a)))

    p = actions.add_parser(
        "run", parents=[common], help="执行外挂插件动作（mutating 动作必须显式 --apply）"
    )
    p.add_argument("action_id", help="完整动作 id（如 firewall.status）")
    p.add_argument("--param", action="append", dest="params", metavar="KEY=VALUE",
                   help="动作参数，可重复（按 schema 自动转换类型）")
    p.add_argument("--params-json", dest="params_json",
                   help="动作参数 JSON 对象（传 - 从 stdin 读取）")
    p.add_argument("--timeout", type=float,
                   help="覆盖动作默认超时秒数（0.1..600）")
    p.add_argument("--apply", action="store_true",
                   help="确认执行 mutating 动作（只读动作不需要）")
    p.set_defaults(
        op="plugin.run",
        handler=lambda a: plugin_dom.plugin_run(
            ctx.cfg(a),
            a.action_id,
            param_items=a.params,
            params_json=a.params_json,
            apply=bool(a.apply),
            timeout=a.timeout,
        ),
    )

    def add_hub_options(q):
        q.add_argument("--server", help="覆盖 Hub 服务地址（默认读取 hub auth 配置 / HUB_URL）")
        q.add_argument("--token", help="覆盖 Hub 令牌（默认读取 hub auth 配置 / HUB_TOKEN）")
        q.add_argument("--timeout", type=float, default=60.0, help="Hub 请求超时秒数")

    p = actions.add_parser(
        "market", parents=[common], help="浏览 Hub 插件市场列表（只读）"
    )
    p.add_argument("--query", "-q", help="按插件 id / 名称 / 描述搜索")
    p.add_argument("--category", help="按分类过滤")
    p.add_argument("--limit", type=int, default=50, help="返回数量（1..200）")
    p.add_argument("--cursor", help="下一页 cursor（上一个插件 id）")
    p.add_argument("--server", help="覆盖 Hub 服务地址")
    p.add_argument("--token", help="覆盖 Hub 令牌")
    p.add_argument("--timeout", type=float, default=30.0, help="Hub 请求超时秒数")
    p.set_defaults(op="plugin.market", handler=lambda a: plugin_dom.plugin_market(
        ctx.cfg(a),
        query=a.query,
        category=a.category,
        limit=a.limit,
        cursor=a.cursor,
        server=a.server,
        token=a.token,
        timeout=a.timeout,
    ))

    p = actions.add_parser(
        "publish", parents=[common], help="打包本地插件目录并发布到 Hub 插件市场（默认预览，加 --apply 上传）"
    )
    p.add_argument("plugin_dir", help="插件目录（包含 plugin.json）")
    add_hub_options(p)
    p.add_argument("--apply", action="store_true", help="上传并发布到 Hub")
    p.set_defaults(op="plugin.publish", handler=lambda a: plugin_dom.plugin_publish(
        ctx.cfg(a),
        a.plugin_dir,
        server=a.server,
        token=a.token,
        timeout=a.timeout,
        apply=bool(a.apply),
    ))

    p = actions.add_parser(
        "install", parents=[common], help="从 Hub 插件市场安装插件（默认预览，加 --apply 下载解压）"
    )
    p.add_argument("spec", help="插件 id 或 id@version")
    p.add_argument("--version", help="可选：指定版本（默认市场最新版本）")
    p.add_argument("--dest", help="安装目标插件根目录（默认 Edge/仓库 plugins 目录）")
    p.add_argument("--replace", action="store_true", help="已安装不同版本时允许覆盖安装")
    add_hub_options(p)
    p.add_argument("--apply", action="store_true", help="下载、校验并安装到本地")
    p.set_defaults(op="plugin.install", handler=lambda a: plugin_dom.plugin_install(
        ctx.cfg(a),
        a.spec,
        version=a.version,
        dest=a.dest,
        server=a.server,
        token=a.token,
        timeout=a.timeout,
        apply=bool(a.apply),
        replace=bool(a.replace),
    ))

    p = actions.add_parser(
        "update", parents=[common], help="从 Hub 插件市场更新已安装插件（默认预览，加 --apply 替换）"
    )
    p.add_argument("spec", help="插件 id 或 id@version")
    p.add_argument("--version", help="可选：指定版本（默认市场最新版本）")
    p.add_argument("--dest", help="安装目标插件根目录（默认 Edge/仓库 plugins 目录）")
    add_hub_options(p)
    p.add_argument("--apply", action="store_true", help="下载、校验并替换本地版本")
    p.set_defaults(op="plugin.update", handler=lambda a: plugin_dom.plugin_update(
        ctx.cfg(a),
        a.spec,
        version=a.version,
        dest=a.dest,
        server=a.server,
        token=a.token,
        timeout=a.timeout,
        apply=bool(a.apply),
    ))

    p = actions.add_parser(
        "uninstall", parents=[common], help="卸载本地插件目录（默认预览，加 --apply 删除）"
    )
    p.add_argument("plugin_id", help="插件 id")
    p.add_argument("--dest", help="插件根目录（默认 Edge/仓库 plugins 目录）")
    p.add_argument("--apply", action="store_true", help="删除本地插件目录")
    p.set_defaults(op="plugin.uninstall", handler=lambda a: plugin_dom.plugin_uninstall(
        ctx.cfg(a),
        a.plugin_id,
        dest=a.dest,
        apply=bool(a.apply),
    ))

