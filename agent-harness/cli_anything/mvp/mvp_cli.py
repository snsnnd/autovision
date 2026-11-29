"""CLI-Anything adapter for VisionCLI.

Inspection and plan preview remain read-only. Plan writes are a separate explicit
``plan apply --confirm`` path and still delegate all mutations to VisionCLI.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Optional

from cli_anything.mvp.core import backend, plan


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cli-anything-mvp",
        description="通过安全外层调用现有 VisionCLI（第一、二阶段：查询和计划预览）。",
    )
    parser.add_argument(
        "--root", type=Path, default=None,
        help="VisionCLI 根目录；默认从环境变量或适配器位置推导。",
    )
    parser.add_argument(
        "--human", action="store_true",
        help="输出底层 VisionCLI 的可读文本，而不是适配器 JSON。",
    )
    commands = parser.add_subparsers(dest="command", required=True)

    commands.add_parser("status", help="查询 MVP/PCP/QApp 进程和工程持有状态。")
    commands.add_parser("state", help="查询 MVP 全局状态。")

    host = commands.add_parser("host", help="查询真实 MVP 宿主是否完成加载验收。")
    host_commands = host.add_subparsers(dest="host_command", required=True)
    verify = host_commands.add_parser("verify", help="检查进程、工程身份、WebApi 和组件树。")
    verify.add_argument("--project", default=None, help="期望的工程名。")
    verify.add_argument("--allow-empty", action="store_true",
                        help="允许组件树为空，仅适用于空工程。")

    catalog = commands.add_parser("catalog", help="查询可安装组件目录。")
    catalog_commands = catalog.add_subparsers(dest="catalog_command", required=True)
    catalog_commands.add_parser("list", help="列出组件类型、模板、库和缺失库。")
    catalog_list = catalog_commands.choices["list"]
    catalog_list.add_argument("--detail", action="store_true",
                              help="显示历史扫描字段；仍然只读。")
    catalog_show = catalog_commands.add_parser(
        "show", help="查看某组件类型的属性、槽位和模板来源。"
    )
    catalog_show.add_argument("name")
    catalog_show.add_argument("--runtime", action="store_true",
                              help="读取真实实例的运行时属性元数据。")
    catalog_show.add_argument("--instance", default=None,
                              help="运行时查询使用的明确实例名。")
    catalog_live = catalog_commands.add_parser(
        "live", help="读取当前 WebApi 实例及其版本属性（只读）。"
    )
    catalog_live.add_argument("--url", default=None,
                              help="WebApi base URL；不填则自动发现。")
    catalog_live.add_argument("--limit", type=int, default=0,
                              help="最多查询多少个实例，0=全部。")

    backend_parser = commands.add_parser("backend", help="查询接口清单和静态 Native 环境信息。")
    backend_commands = backend_parser.add_subparsers(dest="backend_command", required=True)
    for name, help_text in (
        ("inventory", "汇总 SDK、命令数量、ABI、运行验证和覆盖统计。"),
        ("commands", "列出已知组件子命令及当前 CLI 覆盖。"),
        ("gaps", "报告 Native SDK 和组件命令缺口。"),
        ("probe", "静态检查本机 DLL 导出，不加载、不调用。"),
    ):
        backend_commands.add_parser(name, help=help_text)
    backend_commands.choices["commands"].add_argument(
        "--gaps", action="store_true", help="只显示尚未完整封装的命令。")
    for name in ("inventory", "commands", "gaps", "probe"):
        backend_commands.choices[name].add_argument("--file", type=Path, default=None,
                                                     help="接口清单 JSON。")
    backend_commands.choices["probe"].add_argument(
        "--dll", default=None, help="只检查指定 DLL 名称。")

    native_parser = backend_commands.add_parser(
        "native", help="实验性 Native 只读探针（必须显式 --call）。")
    native_commands = native_parser.add_subparsers(dest="native_command", required=True)
    local_flag = native_commands.add_parser(
        "local-flag", help="调用 MVP_GetLocalFlag；不初始化工程。")
    local_flag.add_argument("--file", type=Path, default=None, help="接口清单 JSON。")
    local_flag.add_argument("--dll", default=None, help="只调用指定 DLL 名称。")
    local_flag.add_argument("--call", action="store_true", help="确认执行实验性调用。")
    initial = native_commands.add_parser(
        "initial", help="调用 MVP_Initial，并在成功后 MVP_Clear。")
    initial.add_argument("--file", type=Path, default=None, help="接口清单 JSON。")
    initial.add_argument("--dll", default=None, help="只调用指定 DLL 名称。")
    initial.add_argument("--call", action="store_true", help="确认执行实验性初始化。")
    initial_endpoint = initial.add_mutually_exclusive_group()
    initial_endpoint.add_argument("--local", action="store_true", help="连接本地 MVP 后端。")
    initial_endpoint.add_argument("--server", default=None, help="连接远程 MVP 地址。")
    initial.add_argument("--check-local-flag", action="store_true",
                         help="初始化后在同一会话读取 MVP_GetLocalFlag。")
    initial.add_argument("--tree", action="store_true",
                         help="初始化后读取 MVP_GetComponentTree 的消息头。")
    initial.add_argument("--project", default=None,
                         help="在 Native 会话中设置组件管理器当前工程。")
    initial.add_argument("--licence-path", default=None,
                         help="显式调用许可证初始化目录。")

    project = commands.add_parser("project", help="查询工程清单、结构和资源。")
    project_commands = project.add_subparsers(dest="project_command", required=True)
    project_commands.add_parser("list", help="列出工程及 VerifyFileLen 状态。")
    validate = project_commands.add_parser("validate", help="校验一个工程，不写盘。")
    validate.add_argument("name")
    validate.add_argument("--strict", action="store_true",
                          help="启用登记、路由和编号严格校验。")
    resources = project_commands.add_parser(
        "resources", help="检查工程声明的 DLL、输入目录和明确资源。"
    )
    resources.add_argument("name")

    plan_parser = commands.add_parser("plan", help="校验和预览结构化操作计划（不写盘）。")
    plan_commands = plan_parser.add_subparsers(dest="plan_command", required=True)
    plan_validate = plan_commands.add_parser("validate", help="只做计划格式和安全边界校验。")
    plan_validate.add_argument("file", type=Path)
    plan_preview = plan_commands.add_parser("preview", help="编译计划并执行其中的只读检查。")
    plan_preview.add_argument("file", type=Path)
    plan_apply = plan_commands.add_parser("apply", help="显式确认后执行计划中的允许写操作。")
    plan_apply.add_argument("file", type=Path)
    plan_apply.add_argument("--confirm", action="store_true",
                            help="确认执行；缺少此项时绝不写盘。")
    return parser


def _emit(payload: dict, human: bool) -> None:
    if human:
        if payload.get("stdout"):
            print(payload["stdout"], end="" if payload["stdout"].endswith("\n") else "\n")
        elif payload.get("result") is not None:
            print(json.dumps(payload["result"], ensure_ascii=False, indent=2))
        if payload.get("stderr"):
            print(payload["stderr"], end="" if payload["stderr"].endswith("\n") else "\n",
                  file=sys.stderr)
        return
    print(json.dumps(payload, ensure_ascii=True, indent=2))


def _command_args(namespace: argparse.Namespace) -> list[str]:
    if namespace.command == "status":
        return ["status"]
    if namespace.command == "state":
        return ["mvp", "state"]
    if namespace.command == "host":
        args = ["mvp", "host", namespace.host_command]
        if namespace.project:
            args.extend(["--project", namespace.project])
        if namespace.allow_empty:
            args.append("--allow-empty")
        return args
    if namespace.command == "catalog":
        if namespace.catalog_command == "list":
            return ["mvp", "cat", "list"] + (["--detail"] if namespace.detail else [])
        if namespace.catalog_command == "live":
            args = ["mvp", "cat", "live"]
            if namespace.url:
                args.extend(["--url", namespace.url])
            if namespace.limit:
                args.extend(["--limit", str(namespace.limit)])
            return args
        args = ["mvp", "cat", "show", namespace.name]
        if namespace.runtime:
            args.append("--runtime")
        if namespace.instance:
            args.extend(["--instance", namespace.instance])
        return args
    if namespace.command == "backend":
        args = ["mvp", "backend", namespace.backend_command]
        if namespace.backend_command == "native":
            args.append(namespace.native_command)
            if namespace.native_command == "initial":
                if namespace.call:
                    args.append("--call")
                if namespace.local:
                    args.append("--local")
                if namespace.server:
                    args.extend(["--server", namespace.server])
                if namespace.check_local_flag:
                    args.append("--check-local-flag")
                if namespace.tree:
                    args.append("--tree")
                if namespace.project:
                    args.extend(["--project", namespace.project])
                if namespace.licence_path:
                    args.extend(["--licence-path", namespace.licence_path])
            else:
                if namespace.call:
                    args.append("--call")
            if namespace.file:
                args.extend(["--file", str(namespace.file)])
            if namespace.dll:
                args.extend(["--dll", namespace.dll])
            return args
        if namespace.backend_command == "commands" and getattr(namespace, "gaps", False):
            args.append("--gaps")
        if namespace.file:
            args.extend(["--file", str(namespace.file)])
        if namespace.backend_command == "probe" and namespace.dll:
            args.extend(["--dll", namespace.dll])
        return args
    if namespace.command == "project":
        if namespace.project_command == "list":
            return ["project", "list"]
        if namespace.project_command == "validate":
            return ["project", "validate", namespace.name] + (["--strict"] if namespace.strict else [])
        return ["mvp", "resources", namespace.name]
    raise backend.VisionCLIError("未知适配器命令")


def _handle_plan(namespace: argparse.Namespace) -> tuple[dict, int]:
    try:
        if namespace.plan_command == "validate":
            payload = plan.read_and_validate(namespace.file)
            return payload, 0 if payload["ok"] else 2
        data = plan.load(namespace.file)
        if namespace.plan_command == "apply":
            payload = plan.apply(data, root=namespace.root, confirm=namespace.confirm)
            payload["file"] = str(namespace.file)
            return payload, 0 if payload["ok"] else (4 if namespace.confirm else 2)
        payload = plan.preview(data, root=namespace.root)
        payload["file"] = str(namespace.file)
        return payload, 0 if payload["ok"] else 4
    except (plan.PlanError, backend.VisionCLIError) as exc:
        return {
            "ok": False,
            "mode": "plan",
            "file": str(namespace.file),
            "errors": [str(exc)],
            "operations": [],
        }, 2


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    namespace = parser.parse_args(argv)
    if namespace.command == "plan":
        payload, returncode = _handle_plan(namespace)
        _emit(payload, namespace.human)
        return returncode
    args = _command_args(namespace)
    try:
        payload = backend.run_readonly(args, root=namespace.root)
    except backend.VisionCLIError as exc:
        payload = {
            "ok": False,
            "returncode": 2,
            "command": ["mvpcli", *args],
            "visioncli_root": str(namespace.root or ""),
            "result": None,
            "stdout": "",
            "stderr": str(exc),
        }
    _emit(payload, namespace.human)
    return int(payload["returncode"] if not payload["ok"] else 0)


if __name__ == "__main__":
    raise SystemExit(main())
