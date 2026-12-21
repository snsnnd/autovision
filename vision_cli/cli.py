"""Streamlined CLI entry point for vision_cli."""

from __future__ import annotations

import argparse
import contextlib
import importlib
import io
import os
import sys
import uuid
from pathlib import Path
from typing import Any, Callable

from . import __version__, command_specs, command_registry, commands
from .config import RuntimeConfig
from .envelope import CommandResult, configure_streams, emit_json, run_command


class _LazyModule:
    """Import a heavy module on first attribute use (PEP 562 style proxy).

    Command handlers and ``main`` reference these proxies only at runtime, so
    ``--help``/``--version`` and unrelated commands no longer import catalog,
    daemon, host, script or MVS modules.
    """

    __slots__ = ("_dotted", "_module")

    def __init__(self, dotted: str) -> None:
        self._dotted = dotted
        self._module: Any = None

    def _load(self) -> Any:
        if self._module is None:
            self._module = importlib.import_module(self._dotted, __package__)
        return self._module

    def __getattr__(self, name: str) -> Any:
        return getattr(self._load(), name)


catalog = _LazyModule(".catalog")
daemon_mod = _LazyModule(".daemon")
elevate = _LazyModule(".elevate")
hs = _LazyModule(".history_store")
algo_dom = _LazyModule(".domains.algo")
buf_dom = _LazyModule(".domains.buffer")
cam_dom = _LazyModule(".domains.cam")
comm_dom = _LazyModule(".domains.comm")
comp_dom = _LazyModule(".domains.comp")
daemon_dom = _LazyModule(".domains.daemon")
diag_dom = _LazyModule(".domains.diagnose")
doc_dom = _LazyModule(".domains.doc")
doctor_dom = _LazyModule(".domains.doctor")
flow_dom = _LazyModule(".domains.flow")
hist_dom = _LazyModule(".domains.history")
host_dom = _LazyModule(".domains.host")
hub_dom = _LazyModule(".domains.hub")
memo_dom = _LazyModule(".domains.memo")
onboard_dom = _LazyModule(".domains.onboard")
proj_dom = _LazyModule(".domains.project")
route_dom = _LazyModule(".domains.route")
rt_dom = _LazyModule(".domains.runtime")
script_dom = _LazyModule(".domains.script")
skill_dom = _LazyModule(".domains.skill")
state_dom = _LazyModule(".domains.state")
tool_dom = _LazyModule(".domains.tool")
ui_dom = _LazyModule(".domains.ui")
upgrade_dom = _LazyModule(".domains.upgrade")
env_dom = _LazyModule(".domains.env")
experiment_dom = _LazyModule(".domains.experiment")
plugin_dom = _LazyModule(".domains.plugin")

# The exception class is tiny and is referenced in except clauses.
from .elevate import ElevationRequiredError  # noqa: E402
from .errors import CliError  # noqa: E402
from .runtime_route import use_route  # noqa: E402



def _json_object_arg(raw: str, label: str) -> dict:
    from .errors import UsageError

    try:
        value = __import__("json").loads(raw)
    except ValueError as exc:
        raise UsageError(f"{label} 不是合法 JSON: {exc}") from exc
    if not isinstance(value, dict):
        raise UsageError(f"{label} 必须是 JSON 对象")
    return value


def _cfg_from_args(args: argparse.Namespace) -> RuntimeConfig:
    base = RuntimeConfig.load(
        bin_dir=getattr(args, "bin_dir", None),
        project_dir=getattr(args, "project_dir", None),
        state_dir=getattr(args, "state_dir", None),
    )
    selector = getattr(args, "instance", None)
    if not selector:
        return base
    from . import machine_instances
    from .errors import UsageError

    if any(getattr(args, key, None) is not None for key in ("bin_dir", "project_dir")):
        raise UsageError("--instance 不能与 --bin-dir/--project-dir 同时指定")
    return machine_instances.resolve_instance(base, selector)["cfg"]


def _route_from_args(args: argparse.Namespace):
    """Normalize --transport/--execution/--runtime-target and legacy aliases."""
    from .runtime_route import normalize_route

    return normalize_route(
        transport=getattr(args, "transport", None),
        execution=getattr(args, "execution", None),
        target=getattr(args, "runtime_target", None),
        local=bool(getattr(args, "local", False)),
        via_daemon=bool(getattr(args, "via_daemon", False)),
    )


# Check/validation-style operations whose *successful* output is silent under
# ``--profile agent``. Queries (list/info/stats) are deliberately excluded so
# they still return data; mutating commands keep their minimal receipt.
# ``flow.run`` is not listed: its compactness comes from ``--problems-only``.
QUIET_CHECK_OPERATIONS = frozenset({
    "project.validate",
    "project.acceptance",
    "project.resources",
    "route.check",
    "host.verify",
    "doctor",
    "diagnose",
    "flow.validate",
    "workspace.verify",
    "buffer.baseline_run",
    "watch.scan",
})


def _resolve_profile(value: str | None) -> str:
    """Normalize ``--profile`` / ``VCLI_PROFILE``; unknown values fall back to human."""
    return "agent" if str(value or "").strip().lower() == "agent" else "human"


def _output_settings(
    args: argparse.Namespace, operation: str
) -> tuple[str, bool, bool, bool, str | None]:
    """Derive (profile, as_json, compact_json, quiet, fields) once, centrally."""
    profile = _resolve_profile(
        getattr(args, "profile", None) or os.environ.get("VCLI_PROFILE", "human")
    )
    agent = profile == "agent"
    fields = getattr(args, "fields", None)
    compact_json = bool(getattr(args, "min_json", False)) or agent
    as_json = bool(getattr(args, "json", False)) or bool(fields) or compact_json
    quiet = bool(getattr(args, "quiet", False)) or (
        agent and operation in QUIET_CHECK_OPERATIONS
    )
    return profile, as_json, compact_json, quiet, fields


def _apply_agent_profile(
    args: argparse.Namespace, operation: str, profile: str
) -> list[str]:
    """Inject agent-only per-command defaults; return extra argv for daemon dispatch."""
    if profile != "agent":
        return []
    extra: list[str] = []
    if operation == "flow.run":
        setattr(args, "problems_only", True)
        extra.append("--problems-only")
    if operation == "diagnose" and hasattr(args, "errors_only"):
        setattr(args, "errors_only", True)
        extra.append("--errors-only")
    return extra


def _raw_profile(raw: list[str]) -> str:
    for index, token in enumerate(raw):
        if token == "--profile" and index + 1 < len(raw):
            return _resolve_profile(raw[index + 1])
        if token.startswith("--profile="):
            return _resolve_profile(token.split("=", 1)[1])
    return _resolve_profile(os.environ.get("VCLI_PROFILE", "human"))


def _raw_has_flag(raw: list[str], flag: str) -> bool:
    return any(token == flag or token.startswith(flag + "=") for token in raw)


def _flow_operation_metadata() -> dict[str, dict[str, Any]]:
    """Expose static command effects to Flow planning without importing handlers."""
    out: dict[str, dict[str, Any]] = {}
    for spec in command_registry.list_command_specs():
        cap = spec.capability
        required: list[str] = []
        if cap.requires_host:
            required.append("host")
        if cap.requires_native:
            required.append("native")
        if cap.supports_sandbox:
            required.append("sandbox")
        out[spec.operation] = {
            "mutating": spec.mutating,
            "effect_tier": spec.effect_tier,
            "required_capabilities": required,
            "side_effects": list(spec.side_effects),
            "supports_apply": spec.supports_apply,
            "supports_rollback": spec.supports_rollback,
            "cleanup": spec.action in {"stop", "rollback", "clear", "unpin", "gc"},
        }
    return out


def _flow_parser_and_operations() -> tuple[argparse.ArgumentParser, dict[str, dict[str, Any]]]:
    """Build an isolated parser view for static Flow validation/planning."""
    return build_parser(), _flow_operation_metadata()


def _run_flow_planning_action(args: argparse.Namespace, handler: Callable[..., CommandResult]) -> CommandResult:
    parser, operations = _flow_parser_and_operations()
    return handler(
        _cfg_from_args(args),
        parser=parser,
        operations=operations,
        spec_file=args.spec_file,
        spec_json=args.spec_json,
        name=args.name,
        vars_list=args.vars,
    )


def _build_common_parser() -> argparse.ArgumentParser:
    """Build the shared flags inherited by every domain/subcommand."""
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="输出统一机器可读 JSON 信封")
    common.add_argument("--min-json", dest="min_json", action="store_true", default=argparse.SUPPRESS, help="输出极简无缩进单行 JSON 信封（自动隐含 --json 并省略空字段）")
    common.add_argument("--quiet", action="store_true", default=argparse.SUPPRESS, help="成功时抑制标准输出（失败仍输出错误并保留退出码）")
    common.add_argument("--fields", default=argparse.SUPPRESS, metavar="PATHS",
                        help="逗号分隔的 data 点路径，仅投影这些字段（自动隐含 --json；缺失路径省略）")
    common.add_argument("--profile", choices=["human", "agent"], default=argparse.SUPPRESS,
                        help="全局输出档案：human（默认）或 agent（JSON+min-json，只读成功静默）；默认取 VCLI_PROFILE")
    common.add_argument("--bin-dir", default=argparse.SUPPRESS, help="覆盖 MVPlatform 运行目录（默认 D:\\vision_work\\bin_win64）")
    common.add_argument("--project-dir", default=argparse.SUPPRESS, help="覆盖工程 XML 目录（默认 <bin-dir>\\Project）")
    common.add_argument("--state-dir", default=argparse.SUPPRESS, help="覆盖备份/证据存储目录（默认 D:\\vision_work\\harness\\.state）")
    common.add_argument("--instance", default=argparse.SUPPRESS, metavar="ID_OR_NAME",
                        help="选择本机 MVP 实例（默认 main；由主状态目录 ipc_client.json 注册表解析）")
    common.add_argument("--elevate", action="store_true", default=argparse.SUPPRESS, help="显式通过 Windows UAC 以管理员身份执行当前命令")
    common.add_argument("--no-elevate", action="store_true", default=argparse.SUPPRESS, help="禁用自动 UAC 提权重试（遇到 WinError 740/5 直接报错）")
    common.add_argument("--via-daemon", action="store_true", default=argparse.SUPPRESS, help="强制通过常驻 daemon 进程内 RPC 执行（若 daemon 未运行则报错）")
    common.add_argument("--local", action="store_true", default=argparse.SUPPRESS, help="禁用自动 daemon 路由，强制在当前进程本地执行")
    common.add_argument("--transport", choices=["auto", "native", "http"], default=argparse.SUPPRESS,
                        help="运行时访问通道：auto（native 优先，HTTP 回退）、native（18066/bridge）、http（WebApi）")
    common.add_argument("--execution", choices=["auto", "direct", "daemon"], default=argparse.SUPPRESS,
                        help="执行位置：auto、direct（当前进程）或 daemon（常驻 session）")
    common.add_argument("--runtime-target", dest="runtime_target", choices=["auto", "host", "sandbox"],
                        default=argparse.SUPPRESS,
                        help="操作目标：auto、host（真实宿主）或 sandbox（隔离无头内核）；避免与 host 的 --target 冲突")
    common.add_argument("--automation-rules", dest="automation_rules", default=argparse.SUPPRESS,
                        metavar="PATH", help="声明式自动跟随规则 JSON 文件（默认 <state-dir>/automation/rules.json）")
    common.add_argument("--no-auto", dest="no_auto", action="store_true", default=argparse.SUPPRESS,
                        help="禁用自动跟随规则（等同 VCLI_NO_AUTO=1）")
    return common


def _command_context() -> commands.CommandContext:
    """Collect lazy domain proxies and shared helpers for command modules."""
    return commands.CommandContext(
        specs=command_specs,
        cfg=_cfg_from_args,
        json_object=_json_object_arg,
        flow_planning=_run_flow_planning_action,
        catalog_list=_catalog_list,
        catalog_show=_catalog_show,
        catalog_native_refresh=_catalog_native_refresh,
        snap=_snap,
        domains={
            "doctor": doctor_dom,
            "onboard": onboard_dom,
            "algo": algo_dom,
            "script": script_dom,
            "skill": skill_dom,
            "project": proj_dom,
            "comp": comp_dom,
            "tool": tool_dom,
            "route": route_dom,
            "host": host_dom,
            "runtime": rt_dom,
            "diagnose": diag_dom,
            "doc": doc_dom,
            "cam": cam_dom,
            "comm": comm_dom,
            "buffer": buf_dom,
            "daemon": daemon_dom,
            "flow": flow_dom,
            "experiment": experiment_dom,
            "history": hist_dom,
            "memo": memo_dom,
            "state": state_dom,
            "hub": hub_dom,
            "env": env_dom,
            "plugin": plugin_dom,
            "ui": ui_dom,
            "upgrade": upgrade_dom,
        },
    )


def build_parser() -> argparse.ArgumentParser:
    common = _build_common_parser()
    root = argparse.ArgumentParser(
        prog="vcli",
        description="精简重构版 MVP 视觉工程 CLI（工程编辑 / 宿主控制 / 在线属性 / 取图）",
        parents=[common],
    )
    root.add_argument("--version", action="version", version=f"vcli {__version__}")
    sub = root.add_subparsers(dest="domain", required=True)
    commands.register_all(sub, common, _command_context())
    return root


def _catalog_list(cfg: RuntimeConfig, args: argparse.Namespace) -> CommandResult:
    rows = catalog.list_types(
        cfg,
        kind=args.kind,
        include_internal=args.include_internal,
        category=getattr(args, "category", None),
        search=getattr(args, "search", None),
    )
    if getattr(args, "ready_only", False):
        rows = [r for r in rows if r.get("status") == "ready"]

    if getattr(args, "summary", False):
        summary = catalog.summarize_catalog(rows)
        lines = [
            f"{c['category']:12s} count={c['count']:3d} ready={c['ready']:3d} ui={c['with_ui']:3d}"
            for c in summary["categories"]
        ]
        return CommandResult(data=summary, text="\n".join(lines) or "(空目录)")

    if getattr(args, "names_only", False):
        names = [r["name"] for r in rows]
        return CommandResult(data={"count": len(names), "names": names}, text="\n".join(names))

    compact = bool(getattr(args, "compact", False))
    out_rows = [catalog.compact_type_row(r) for r in rows] if compact else rows
    lines = [
        f"{r['name']:24s} {r['kind']:8s} [{r.get('category', '-'):10s}] {r['status']:16s} "
        f"libs={','.join(r.get('library_dlls') or r.get('libs') or [])}"
        for r in out_rows
    ]
    return CommandResult(data={"count": len(out_rows), "types": out_rows}, text="\n".join(lines))


def _catalog_show(cfg: RuntimeConfig, comp_type: str, *, compact: bool = False) -> CommandResult:
    info = catalog.show_type(cfg, comp_type)
    data = catalog.compact_type_detail(info) if compact else info
    lines = [
        f"类型: {data['name']} ({data['kind']}, {data.get('category', '-')})",
        f"模板: {data.get('template') if compact else data.get('templates')}",
    ]
    return CommandResult(data=data, text="\n".join(lines))


def _catalog_native_refresh(
    cfg: RuntimeConfig,
    *,
    types: list[str] | None = None,
    libs: str = "BasePackage;PowerCV;HKDriver;DHDriver;BaslerDriver;ITekDriver;AVTDriver;AuxCom;",
    include_all: bool = False,
) -> CommandResult:
    data = catalog.refresh_native_catalog(cfg, types=types, libs=libs, include_all=include_all)
    text = (
        f"原生 Schema 缓存已刷新: updated={data['updated_count']}/{data['requested_count']} "
        f"failed={data['failed_count']} -> {data['cache_path']}"
    )
    return CommandResult(data=data, text=text, partial=bool(data["failed_count"] and data["updated_count"]))


def _snap(cfg: RuntimeConfig, args: argparse.Namespace) -> CommandResult:
    from .errors import UsageError

    comp = (getattr(args, "comp_flag", None) or getattr(args, "comp", None) or "").strip()
    shm = getattr(args, "shm", None)
    project = getattr(args, "project", None)
    if not comp and not shm and not project:
        raise UsageError("snap 需要提供目标组件名（位置参数 comp / --comp）、--shm <共享内存名> 或 --project <工程名>")
    attrs = None
    if args.attrs is not None:
        attrs = [x.strip() for x in args.attrs.split(",") if x.strip()]
    return rt_dom.snap(
        cfg,
        comp,
        attrs=attrs,
        image_attr=args.image,
        out=args.out,
        png=args.png,
        wait=args.wait,
        sync_comp=args.sync_comp,
        compact=bool(getattr(args, "compact", False)),
        crop=getattr(args, "crop", None),
        scale=getattr(args, "scale", None),
        full_shape=bool(getattr(args, "full_shape", False)),
        shape_only=bool(getattr(args, "shape_only", False)),
        shm=shm,
        project=project,
        url=args.url,
    )


_GLOBAL_VALUE_FLAGS = frozenset({
    "--fields", "--bin-dir", "--project-dir", "--state-dir", "--profile",
    "--transport", "--execution", "--runtime-target", "--automation-rules",
})


def _positional_tokens(raw: list[str]) -> list[str]:
    """Positional tokens only, skipping global flags and their values."""
    tokens: list[str] = []
    skip_next = False
    for token in raw:
        if skip_next:
            skip_next = False
            continue
        if token in _GLOBAL_VALUE_FLAGS:
            skip_next = True
            continue
        if token.startswith("-"):
            continue
        tokens.append(token)
    return tokens


def _parse_error_data(raw: list[str], text: str) -> dict[str, object]:
    """Structure an argparse failure so agents can retry without parsing prose."""
    data: dict[str, object] = {"issue": "parse_error"}
    tokens = _positional_tokens(raw)
    if tokens:
        data["domain"] = tokens[0]
    if len(tokens) > 1:
        data["action"] = tokens[1]
    marker = "the following arguments are required:"
    if marker in text:
        names = text.split(marker, 1)[1].strip().rstrip(".")
        data["issue"] = "missing_required"
        data["missing"] = [part.strip() for part in names.split(",") if part.strip()]
    elif "unrecognized arguments:" in text:
        names = text.split("unrecognized arguments:", 1)[1].strip()
        data["issue"] = "unrecognized_arguments"
        data["unrecognized"] = names.split()
    elif "invalid choice:" in text:
        data["issue"] = "invalid_choice"
    return data


def main(argv: list[str] | None = None) -> int:
    configure_streams()
    raw = list(sys.argv[1:] if argv is None else argv)
    parser = build_parser()
    parse_err = io.StringIO()
    try:
        with contextlib.redirect_stderr(parse_err):
            args = parser.parse_args(raw)
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 2
        profile_agent = _raw_profile(raw) == "agent"
        compact_parse = "--min-json" in raw or profile_agent
        fields_parse = None
        for index, token in enumerate(raw):
            if token == "--fields" and index + 1 < len(raw):
                fields_parse = raw[index + 1]
                break
            if token.startswith("--fields="):
                fields_parse = token.split("=", 1)[1]
                break
        wants_json = (
            _raw_has_flag(raw, "--json") or compact_parse or fields_parse is not None
        )
        if wants_json and code != 0:
            lines = parse_err.getvalue().strip().splitlines()
            text = lines[-1] if lines else "参数解析失败"
            payload = {
                "ok": False,
                "returncode": code,
                "operation": "cli.parse",
                "phase": "parse",
                "code": "USAGE_ERROR",
                "data": _parse_error_data(raw, text),
                "error": text,
            }
            from .envelope import attach_error_meta, attach_write_state

            attach_error_meta(payload, code="USAGE_ERROR")

            attach_write_state(
                payload,
                operation="cli.parse",
                data=payload["data"],
                returncode=code,
                error_type="UsageError",
            )
            emit_json(payload, compact=compact_parse, fields=fields_parse)
            return code
        if parse_err.getvalue():
            print(parse_err.getvalue(), file=sys.stderr, end="")
        return code

    op = getattr(args, "op", "cli")
    profile, as_json, compact_json, quiet, fields = _output_settings(args, op)
    extra_args = _apply_agent_profile(args, op, profile)
    if extra_args:
        # Keep daemon/elevated dispatches (which replay ``raw``) profile-consistent.
        raw = raw + extra_args
    try:
        route = _route_from_args(args)
    except CliError as exc:
        if as_json:
            emit_json({
                "ok": False,
                "returncode": exc.returncode,
                "operation": op,
                "phase": exc.phase,
                "code": getattr(exc, "code", "USAGE_ERROR"),
                "data": exc.details,
                "error": str(exc),
            }, compact=compact_json, fields=fields)
        else:
            print(str(exc), file=sys.stderr)
        return exc.returncode
    explicit_route_daemon = route.execution.value == "daemon"
    explicit_route_direct = route.execution.value == "direct" or route.target.value == "sandbox"
    no_elevate = bool(getattr(args, "no_elevate", False)) or (
        os.environ.get(elevate.NO_ELEVATE_ENV) == "1"
        or os.environ.get(elevate.ELEVATED_CHILD_ENV) == "1"
    )
    can_elevate = os.name == "nt" and not elevate.is_admin() and not no_elevate

    def _run_elevated(reason: str | None = None) -> int:
        rc, err, _captured = elevate.relaunch(raw, as_json=as_json)
        if err:
            phase = "cancelled" if rc == 1223 else "runtime"
            if as_json:
                data: dict[str, object] = {"uac_cancelled": rc == 1223}
                if reason:
                    data["trigger"] = reason
                emit_json({
                    "ok": False,
                    "returncode": rc,
                    "operation": op,
                    "phase": phase,
                    "data": data,
                    "error": err,
                }, compact=compact_json, fields=fields)
            else:
                print(err, file=sys.stderr)
        return rc

    if can_elevate and bool(getattr(args, "elevate", False)):
        return _run_elevated("explicit --elevate")

    if can_elevate and op in ("daemon.start", "daemon.run"):
        already_up = (
            op == "daemon.start"
            and daemon_mod.connect_running_daemon(_cfg_from_args(args), timeout=0.6) is not None
        )
        if not already_up:
            return _run_elevated(f"auto-elevate {op}")

    explicit_via_daemon = bool(getattr(args, "via_daemon", False)) or explicit_route_daemon
    force_local = bool(getattr(args, "local", False)) or explicit_route_direct
    # ``--progress`` no longer forces ``--local``: daemon RPC requests carry a
    # per-request progress file that the client tails to stderr while the RPC
    # is still running (see ``progress_channel`` / ``daemon_exec``).
    cfg_for_dispatch: RuntimeConfig | None = None
    use_daemon = False
    if explicit_via_daemon and not force_local and op not in (
        "daemon.run",
        "daemon.start",
        "daemon.stop",
        "daemon.exec",
    ):
        cfg_for_dispatch = _cfg_from_args(args)
        use_daemon = True
    elif (
        not force_local
        and os.environ.get("VCLI_NO_AUTO_DAEMON") != "1"
        and op not in (
            "daemon.run",
            "daemon.start",
            "daemon.stop",
            "daemon.exec",
            "daemon.status",
            "collect.start",
            "collect.stop",
            "collect.status",
            "plugin.run",
            "ui.launch",
        )
    ):
        cfg_cand = _cfg_from_args(args)
        if daemon_mod.connect_for_auto_dispatch(cfg_cand, timeout=0.6) is not None:
            cfg_for_dispatch = cfg_cand
            use_daemon = True

    if use_daemon and cfg_for_dispatch is not None:
        long_daemon_ops = {"algo.live_tune", "algo.auto_tune", "algo.bench", "host.eval", "flow.run"}
        default_timeout = "600" if op in long_daemon_ops else "60"
        daemon_timeout = float(os.environ.get("VCLI_DAEMON_TIMEOUT", default_timeout))
        progress_path: Path | None = None
        request_id: str | None = None
        if bool(getattr(args, "progress", False)):
            # One uuid drives both the SSE request id and the fallback file.
            request_id = uuid.uuid4().hex
            progress_path = (
                cfg_for_dispatch.state_dir
                / "daemon"
                / "progress"
                / f"{request_id}.jsonl"
            )
            # Discovery hint: record the request id for tools (Tune Lab) and
            # print it to stderr so scripts can capture it. stdout JSON stays
            # untouched.
            daemon_mod.write_last_request(cfg_for_dispatch, request_id, raw)
            try:
                print(f"progress request_id={request_id}", file=sys.stderr, flush=True)
            except Exception:
                pass
        handler: Callable[[], CommandResult] = lambda: daemon_dom.daemon_exec(
            cfg_for_dispatch,
            raw,
            timeout=daemon_timeout,
            progress_file=progress_path,
            request_id=request_id,
        )
    else:
        from . import memo_store as ms

        def _local_handler() -> CommandResult:
            res = args.handler(args)
            if isinstance(res.data, dict):
                try:
                    ms.inject_layered_memo_hints(
                        _cfg_from_args(args), op=op, args=args, data=res.data
                    )
                except Exception:
                    pass
            try:
                from . import automation as automation_mod

                res = automation_mod.apply_after(
                    res,
                    args=args,
                    op=op,
                    cfg=_cfg_from_args(args),
                    argv=raw,
                )
            except Exception:
                pass
            return res

        handler = _local_handler
    on_complete_cb = None
    if not (use_daemon and cfg_for_dispatch is not None):
        def _record_local(rc: int, phase: str, data: object, err: str | None, dur_ms: float, out_bytes: int) -> None:
            try:
                local_cfg = _cfg_from_args(args)
            except Exception:
                return
            hs.record_event(
                local_cfg,
                op=op,
                dispatch="local",
                argv=raw,
                args=args,
                returncode=rc,
                phase=phase,
                data=data if isinstance(data, dict) else {},
                error=err,
                duration_ms=dur_ms,
                output_bytes=out_bytes,
            )

        on_complete_cb = _record_local

    evidence_cfg: RuntimeConfig | None = cfg_for_dispatch
    if evidence_cfg is None:
        try:
            evidence_cfg = _cfg_from_args(args)
        except Exception:
            evidence_cfg = None

    try:
        with use_route(route):
            return run_command(
                op,
                as_json,
                handler,
                compact_json=compact_json,
                quiet=quiet,
                fields=fields,
                rethrow=(ElevationRequiredError,) if can_elevate else (),
                on_complete=on_complete_cb,
                evidence_cfg=evidence_cfg,
                argv=raw,
            )
    except ElevationRequiredError as exc:
        return _run_elevated(str(exc))


def entrypoint() -> int:
    return main(sys.argv[1:])
