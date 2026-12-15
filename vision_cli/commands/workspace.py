"""Independent Workspace parser registration (no storage logic)."""

from .registry import WORKSPACE_CATEGORIES, WORKSPACE_COMMANDS, validate_workspace_parser
from ..domains import workspace as workspace_dom


def register(subparsers, common, cfg_from_args) -> None:
    root = subparsers.add_parser("workspace", parents=[common], help="本地隔离工作区：计划、复制、完整性校验与状态")
    actions = root.add_subparsers(dest="action", required=True)
    parsers = {}
    help_text = {
        "plan": "只读生成本地目录复制计划（不写盘）",
        "create": "创建本地目录副本，默认预览；--apply 才复制",
        "verify": "只读核对工作区清单和文件 SHA-256（非宿主验证）",
        "status": "只读查看工作区清单状态（不访问 Hub 或宿主）",
    }
    for item in WORKSPACE_COMMANDS:
        action = item["action"]
        parser = actions.add_parser(action, parents=[common], help=help_text[action])
        parser.add_argument("name", help="工作区名称（单一路径段）")
        parser.add_argument("--root", help="工作区父目录（默认 <state-dir>/workspaces）")
        if action in {"plan", "create"}:
            parser.add_argument("--source", help="split 源目录（project/dependencies/machine_config/...）；有 inventory 时覆盖其 root")
            parser.add_argument("--inventory", help="env_snapshot v1 inventory JSON；与 --source 至少提供一项")
            parser.add_argument("--category", choices=WORKSPACE_CATEGORIES, action="append", dest="categories",
                                help="复制类别，可重复；默认 project/dependencies/machine_config")
            parser.add_argument("--environment", help="可选环境声明 JSON 文件（runtime/architecture/required_files 等；仅写入交付元数据）")
        if item["supports_apply"]:
            parser.add_argument("--apply", action="store_true", help="显式授权复制；同内容保留，不覆盖不同内容")
        handler = getattr(workspace_dom, f"workspace_{action}")
        parser.set_defaults(op=item["operation"], handler=lambda args, fn=handler: fn(cfg_from_args(args), args))
        parsers[action] = parser
    validate_workspace_parser(parsers)
