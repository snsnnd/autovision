"""Agent self-bootstrapping (onboard) and copy-pasteable task recipes."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

from .. import command_registry
from .. import history_store as hs
from .. import memo_store as ms
from ..buffer_store import RingBufferStore
from ..config import RuntimeConfig
from ..envelope import CommandResult
from ..errors import UsageError

VALID_TASKS = ("build", "script", "tune", "collect", "debug", "field")

# Internal recipe builders mark steps that need an explicit --apply. The markers
# are stripped before a spec is exposed/exported/executed, so exported flow JSON
# remains a plain, portable flow spec.
_APPLY_ARG = "_apply_arg"
_REQUIRE_APPLY = "_require_apply"

HARD_RULES = [
    "推荐追加 `--min-json`（单行极简 JSON，或 `--json`）；Windows PowerShell 5.1 不支持 `&&`，串行命令用 `; if ($LASTEXITCODE -eq 0) { ... }`，复杂 JSON/脚本优先用 stdin（`-` / `--from-stdin`）或 `flow run`。",
    "离线写 XML、C 脚本、`.mem` 挂载与 `flow` 宏默认只预览（previewed），必须显式加 `--apply` 才会落盘，且禁止修改 `D:\\vision_work\\bin_win64` 既有工程。",
    "在线 `attr set` 只改宿主内存，不会写回 XML；调参前建议 `attr checkpoint`，固化请加 `--strict --persist`（在 `host stop` 自动写回）。",
    "虚拟相机推进帧要求组件开启 `是否循环发送=true` 且 `组件管理器.工作状态 == 正在运行`；仅取最新渲染帧可传 `snap --wait 0`（支持 `--crop`/`--scale` 省识图 Token）。",
    "产线持续运行时采集请用 `collect start`（优先自动发现/挂载 `atomic-shm` 共享内存环零阻塞异步落盘，免 18066/WebApi 轮询；无 SHM 时回退 `--comp`/`--watch-dir`），禁止对运行中工程执行 `host eval` 或强关宿主。",
    "执行 `daemon start --json` 后，普通 CLI 与 `flow run` 会自动透明走常驻进程内 RPC（仅绕过时传 `--local`）。",
]


def _build_recipes(project: str | None) -> dict[str, dict[str, Any]]:
    proj = (project or "<工程名>").strip() or "<工程名>"
    return {
        "build": {
            "summary": "从零声明式搭建或修改工程（自动排版 + 正交连线 + 严格校验）",
            "when": "需要新建检测流程、增删算子工具或拓扑重构时",
            "steps": [
                "python -m vision_cli catalog list --summary --json",
                "python -m vision_cli algo list --category locate --compact --json",
                f"python -m vision_cli project blueprint-apply --spec bp.json --apply --json",
                f"python -m vision_cli project validate {proj} --strict --json",
                f"python -m vision_cli host eval {proj} --frames 5 --compact --json",
            ],
            "skill_topic": "project-build",
        },
        "script": {
            "summary": "编写、离线编译并挂载 C 脚本：区分「C语言工具(检测器内 OnImageProc)」与「C语言组件(画布槽位 OnRecvData)」",
            "when": "需要自定义图像算法（tool add C语言脚本对象）或流程逻辑/通讯桥接（comp add C语言脚本组件）时",
            "steps": [
                f"# [分支A: C语言工具 -> 检测器内] python -m vision_cli script scaffold {proj} pin_algo.c --mode tool --apply --json",
                f"#   挂入检测器: python -m vision_cli tool add {proj} 图像检测器-3 C语言脚本对象 --apply --json",
                f"#   绑定脚本: python -m vision_cli tool set {proj} C语言脚本对象-N 组件源代码文件=pin_algo.c --apply --json",
                f"# [分支B: C语言组件 -> 画布顶层] python -m vision_cli script scaffold {proj} flow_ctrl.c --mode component --apply --json",
                f"#   挂入画布: python -m vision_cli comp add {proj} C语言脚本组件 --apply --json",
                f"#   绑定脚本: python -m vision_cli comp set {proj} C语言脚本组件-N.组件源代码文件=flow_ctrl.c --apply --json",
                f"# [分支C: Win32 SHM 零竞态同帧原子发布(推荐数据面)] python -m vision_cli script scaffold {proj} atomic_pub.c --mode atomic-shm --shm cam1 --link-attr \"是否合格,Blob.数量\" --apply --json",
                f"python -m vision_cli script test pin_algo.c --project {proj} --compact --json",
                f"python -m vision_cli project validate {proj} --strict --json",
            ],
            "skill_topic": "c-script",
        },
        "tune": {
            "summary": "在线热调参数（带检查点回滚保护、SHM/多帧采样与持久化固化）",
            "when": "工程已在运行或可离线验证，需要安全调整阈值/匹配分数等参数时",
            "steps": [
                f"python -m vision_cli attr checkpoint 图像检测器-3 --project {proj} --name before_tune --json",
                "python -m vision_cli attr info 图像检测器-3 --compact --json",
                f"python -m vision_cli attr set 图像检测器-3.阈值=185 --strict --persist --project {proj} --json",
                f"python -m vision_cli attr sample --shm auto --project {proj} --frames 10 --warmup-frames 2 --compact --json",
                "# 无 atomic-shm 脚本时回退：python -m vision_cli attr sample 图像检测器-3.得分 --frames 10 --compact --json",
                "# 也可将以上步骤写入 `flow run` 搭配 `assert` + `on_error: attr rollback` 自动化闭环",
                "# 查已有检查点/回滚：python -m vision_cli attr checkpoint-list --json | attr rollback <checkpoint_id> --json",
            ],
            "skill_topic": "host-runtime",
        },
        "collect": {
            "summary": "产线不停机后台共享内存零竞态采集（daemon 异步落盘）、拼图审阅、Pin 锁定与隔离回放",
            "when": "机器持续运行时需要在后台以 exact 同帧语义留存样本供 Agent 异步分析并隔离复现 NG",
            "steps": [
                "python -m vision_cli daemon start --json",
                f"python -m vision_cli collect start --project {proj} --max-items 200 --json  # 自动绑定工程 atomic-shm 环（无 SHM 时可传 --comp/--watch-dir）",
                f"python -m vision_cli buffer list {proj} --status ng --limit 12 --json",
                f"python -m vision_cli buffer collage {proj} --status ng --limit 9 --json",
                f"python -m vision_cli buffer pin {proj} <capture_id> --note \"重点复核\" --json",
                f"python -m vision_cli buffer replay {proj} --pinned-only --apply --json",
            ],
            "skill_topic": "host-runtime",
        },
        "debug": {
            "summary": "四段式故障定位与离线日志分析",
            "when": "工程不出图、报错、计数不涨或结果异常时",
            "steps": [
                f"python -m vision_cli diagnose {proj} --live --tail 40 --json",
                "python -m vision_cli host state --json",
                "python -m vision_cli host logs --tail 50 --errors --compact --json",
                f"python -m vision_cli project validate {proj} --strict --json",
            ],
            "skill_topic": "host-runtime",
        },
        "field": {
            "summary": "工控机网卡、海康 MVS GigE 相机与串口/TCP 现场联调",
            "when": "部署新机台需要扫描配 IP、改相机名或测 PLC 通讯连通性时",
            "steps": [
                "python -m vision_cli cam nic-list --json",
                "python -m vision_cli cam scan --json",
                "python -m vision_cli comm serial-list --json",
                "python -m vision_cli comm tcp-test 192.168.1.10 502 --json",
            ],
            "skill_topic": "comms-qapp",
        },
    }


def _build_flow_recipes(project: str | None) -> dict[str, dict[str, Any]]:
    """Composable flow specs for the common paths.

    These are examples, not policy: every step is an ordinary flow step, agent
    or human may copy/export and freely edit them. Mutating steps either expose a
    native ``--apply`` flag (injected only when the caller passes ``--apply``) or
    are omitted entirely unless ``--apply`` is passed. Hosts are never started or
    stopped, and XML is never written by default.
    """
    # Unlike the human text recipe (which keeps the literal <工程名> placeholder),
    # flow vars default to an empty project so preview runs skip project steps.
    proj = (project or "").strip()
    return {
        "build": {
            "description": "声明式搭建/校验：目录发现 -> 可选蓝图编译 -> validate/acceptance + gate",
            "vars": {"project": proj, "blueprint": ""},
            "steps": [
                {"id": "catalog", "args": ["catalog", "list", "--summary", "--json"], "expose": True},
                {
                    "id": "blueprint",
                    "when": "${vars.blueprint} != ''",
                    "args": ["project", "blueprint-apply", "--spec", "${vars.blueprint}", "--json"],
                    _APPLY_ARG: True,
                    "expose": True,
                },
                {
                    "id": "validate",
                    "when": "${vars.project} != ''",
                    "args": ["project", "validate", "${vars.project}", "--strict", "--json"],
                    "expose": True,
                },
                {
                    "id": "gate_validate",
                    "when": "${vars.project} != ''",
                    "gate": {"from": "${steps.validate.data.ok}", "op": "==", "value": True},
                    "failure": "project validate --strict 未通过",
                    "on_fail": "stop",
                },
                {
                    "id": "acceptance",
                    "when": "${vars.project} != ''",
                    "args": ["project", "acceptance", "${vars.project}", "--json"],
                    "expose": True,
                },
                {
                    "id": "gate_acceptance",
                    "when": "${vars.project} != ''",
                    "gate": {"from": "${steps.acceptance.data.ok}", "op": "==", "value": True},
                    "failure": "project acceptance 未通过",
                    "on_fail": "stop",
                },
            ],
        },
        "script": {
            "description": "C 脚本最小闭环：脚本目录 -> 可选离线编译 -> 工程严格校验 + gate",
            "vars": {"project": proj, "script": ""},
            "steps": [
                {
                    "id": "scripts",
                    "args": ["catalog", "list", "--kind", "script", "--compact", "--json"],
                    "expose": True,
                },
                {
                    "id": "test",
                    "when": "${vars.script} != ''",
                    "args": ["script", "test", "${vars.script}", "--project", "${vars.project}", "--compact", "--json"],
                    "expose": True,
                },
                {
                    "id": "validate",
                    "when": "${vars.project} != ''",
                    "args": ["project", "validate", "${vars.project}", "--strict", "--json"],
                    "expose": True,
                },
                {
                    "id": "gate_validate",
                    "when": "${vars.project} != ''",
                    "gate": {"from": "${steps.validate.data.ok}", "op": "==", "value": True},
                    "failure": "project validate --strict 未通过",
                    "on_fail": "stop",
                },
            ],
        },
        "tune": {
            "description": "在线调参：可选检查点 -> 采样 -> 阈值 gate -> 可选 strict/persist 写入（检查点失败自动 rollback）",
            "vars": {"project": proj, "component": "", "frames": 10, "set_pairs": ""},
            "steps": [
                {
                    "id": "checkpoint",
                    _REQUIRE_APPLY: True,
                    "when": "${vars.component} != ''",
                    "args": [
                        "attr", "checkpoint", "${vars.component}",
                        "--project", "${vars.project}", "--name", "before_tune", "--json",
                    ],
                    "expose": True,
                    "compensate": [
                        {
                            "id": "rollback",
                            "args": ["attr", "rollback", "${steps.checkpoint.data.checkpoint_id}", "--json"],
                        }
                    ],
                },
                {
                    "id": "info",
                    "when": "${vars.component} != ''",
                    "args": ["attr", "info", "${vars.component}", "--compact", "--json"],
                    "expose": True,
                },
                {
                    "id": "sample",
                    "when": "${vars.component} != ''",
                    "args": [
                        "attr", "sample", "--shm", "auto", "--project", "${vars.project}",
                        "--frames", "${vars.frames}", "--warmup-frames", "2", "--compact", "--json",
                    ],
                    "expose": True,
                },
                {
                    "id": "gate_frames",
                    "when": "${vars.component} != ''",
                    "gate": {
                        "from": "${steps.sample.data.frames_collected}",
                        "op": ">=",
                        "value": "${vars.frames}",
                    },
                    "failure": "采样帧数不足，调参结果不可信",
                    "on_fail": "stop",
                },
                {
                    "id": "set",
                    _REQUIRE_APPLY: True,
                    "when": "${vars.set_pairs} != ''",
                    "args": [
                        "attr", "set", "${vars.set_pairs}", "--strict", "--persist",
                        "--project", "${vars.project}", "--json",
                    ],
                    "expose": True,
                },
            ],
        },
        "collect": {
            "description": "不停机采集：可选后台采集启动 -> daemon/collect 状态 -> NG 缓冲列表",
            "vars": {"project": proj},
            "steps": [
                {
                    "id": "start",
                    _REQUIRE_APPLY: True,
                    "when": "${vars.project} != ''",
                    "args": ["collect", "start", "--project", "${vars.project}", "--max-items", "200", "--json"],
                    "expose": True,
                },
                {"id": "daemon", "args": ["daemon", "status", "--json"], "expose": True},
                {"id": "collect", "args": ["collect", "status", "--json"], "expose": True},
                {
                    "id": "buffers",
                    "when": "${vars.project} != ''",
                    "args": ["buffer", "list", "${vars.project}", "--status", "ng", "--limit", "12", "--json"],
                    "expose": True,
                },
            ],
        },
        "debug": {
            "description": "四段式排障：diagnose -> host state/logs -> validate，静态检查失败以 advisory gate 报告",
            "vars": {"project": proj},
            "steps": [
                {
                    "id": "diagnose",
                    "when": "${vars.project} != ''",
                    "args": ["diagnose", "${vars.project}", "--tail", "40", "--json"],
                    "expose": True,
                },
                {"id": "host_state", "args": ["host", "state", "--json"], "expose": True},
                {
                    "id": "logs",
                    "args": ["host", "logs", "--tail", "50", "--errors", "--compact", "--json"],
                    "expose": True,
                },
                {
                    "id": "validate",
                    "when": "${vars.project} != ''",
                    "args": ["project", "validate", "${vars.project}", "--strict", "--json"],
                    "expose": True,
                },
                {
                    "id": "gate_static",
                    "when": "${vars.project} != ''",
                    "gate": {"from": "${steps.diagnose.data.static_ok}", "op": "==", "value": True},
                    "failure": "diagnose 静态检查未通过（仅提示，不中断排障）",
                    "on_fail": "continue",
                },
            ],
        },
        "field": {
            "description": "现场联调：网卡 -> GigE 相机 -> 串口 -> 可选 TCP 握手",
            "vars": {"tcp_host": "", "tcp_port": 0},
            "steps": [
                {"id": "nic", "args": ["cam", "nic-list", "--json"], "expose": True},
                {"id": "cameras", "args": ["cam", "scan", "--json"], "expose": True},
                {"id": "serial", "args": ["comm", "serial-list", "--json"], "expose": True},
                {
                    "id": "tcp",
                    "when": "${vars.tcp_host} != ''",
                    "args": ["comm", "tcp-test", "${vars.tcp_host}", "${vars.tcp_port}", "--json"],
                    "expose": True,
                },
            ],
        },
    }


def _materialize_steps(steps: list[Any], apply_enabled: bool) -> list[dict[str, Any]]:
    """Strip recipe markers and inject ``--apply`` only for explicit opt-in.

    Steps marked ``_require_apply`` are omitted entirely unless apply is enabled,
    which keeps ``recipe --run`` preview-only. Steps marked ``_apply_arg`` remain
    but only receive ``--apply`` when explicitly enabled.
    """
    out: list[dict[str, Any]] = []
    for raw in steps:
        if not isinstance(raw, dict):
            continue
        if raw.get(_REQUIRE_APPLY) and not apply_enabled:
            continue
        step = copy.deepcopy(raw)
        wants_apply = bool(step.pop(_APPLY_ARG, False))
        step.pop(_REQUIRE_APPLY, None)
        if wants_apply and apply_enabled:
            args = list(step.get("args") or [])
            if "--apply" not in args:
                if args and args[-1] in ("--json", "--min-json"):
                    args.insert(len(args) - 1, "--apply")
                else:
                    args.append("--apply")
            step["args"] = args
        for key in ("steps", "compensate"):
            if isinstance(step.get(key), list):
                step[key] = _materialize_steps(step[key], apply_enabled)
        out.append(step)
    return out


def _parse_recipe_vars(raw_vars: list[str] | None) -> dict[str, str]:
    out: dict[str, str] = {}
    for item in raw_vars or ():
        if "=" not in item:
            raise UsageError(f"--var 参数必须是 KEY=VALUE 格式: {item!r}")
        key, value = item.split("=", 1)
        key = key.strip()
        if not key:
            raise UsageError(f"--var 变量名不能为空: {item!r}")
        out[key] = value
    return out


def _build_flow_spec(
    task: str,
    project: str | None,
    *,
    apply: bool = False,
    var_overrides: dict[str, str] | None = None,
) -> dict[str, Any]:
    spec = copy.deepcopy(_build_flow_recipes(project)[task])
    variables = dict(spec.get("vars") or {})
    variables.update(var_overrides or {})
    spec["vars"] = variables
    spec["steps"] = _materialize_steps(spec.get("steps") or [], apply)
    return spec


def _path_within(path: Path, root: Path) -> bool:
    try:
        resolved = path.resolve()
        resolved_root = root.resolve()
    except OSError:
        return False
    return resolved == resolved_root or resolved_root in resolved.parents


def _safe_host_state(cfg: RuntimeConfig) -> dict[str, Any]:
    from . import host as host_dom

    try:
        res = host_dom.host_state(cfg)
        return dict(res.data)
    except Exception as exc:
        return {"error": f"{type(exc).__name__}: {exc}"}


def _safe_doctor(cfg: RuntimeConfig) -> dict[str, Any]:
    from . import doctor as doctor_dom

    try:
        res = doctor_dom.doctor(cfg)
        return {"ok": res.returncode == 0, **dict(res.data)}
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


def _safe_daemon(cfg: RuntimeConfig) -> dict[str, Any]:
    from . import daemon as daemon_dom

    try:
        res = daemon_dom.daemon_status(cfg)
        return dict(res.data)
    except Exception as exc:
        return {"running": False, "error": f"{type(exc).__name__}: {exc}"}


def _safe_projects(cfg: RuntimeConfig, *, limit: int = 12) -> dict[str, Any]:
    from . import project as proj_dom

    try:
        res = proj_dom.project_list(cfg)
        rows = list(res.data.get("projects") or [])
        return {
            "count": len(rows),
            "project_dir": res.data.get("project_dir"),
            "names": [r.get("name") for r in rows[:limit]],
            "truncated": len(rows) > limit,
        }
    except Exception as exc:
        return {"count": 0, "names": [], "error": f"{type(exc).__name__}: {exc}"}


def onboard(
    cfg: RuntimeConfig,
    *,
    task: str | None = None,
    project: str | None = None,
    compact: bool = False,
    lite: bool = False,
) -> CommandResult:
    """Single-call Agent onboarding: live environment posture, safety rules, and executable recipes."""
    if task is not None and task not in VALID_TASKS:
        raise UsageError(f"未知 task={task!r}，可选: {', '.join(VALID_TASKS)}")

    from . import skill as skill_dom

    doc_info = _safe_doctor(cfg)
    host_info = _safe_host_state(cfg)
    daemon_info = _safe_daemon(cfg)
    doc_checks = {c.get("name"): c for c in (doc_info.get("checks") or []) if isinstance(c, dict)}
    holders_detail = str((doc_checks.get("no_holders") or {}).get("detail") or "none")
    holders_list = [] if holders_detail == "none" else [h.strip() for h in holders_detail.split(",") if h.strip()]

    buffers = RingBufferStore.list_projects(cfg)

    if lite:
        next_actions: list[str] = []
        if host_info.get("host_running") and host_info.get("project"):
            p = str(host_info["project"])
            next_actions.append(f"python -m vision_cli collect start --project {p} --json")
        elif project:
            next_actions.append(f"python -m vision_cli project info {project} --json")
        else:
            next_actions.append("python -m vision_cli onboard --compact --json")
        mem = hs.recent_system_memory(cfg)
        memo_sum = ms.onboard_memo_summary(cfg, project=project or host_info.get("project"), limit=3)
        lite_data = {
            "doctor_ok": bool(doc_info.get("ok")),
            "holders": holders_list,
            "host_running": bool(host_info.get("host_running")),
            "active_project": host_info.get("project"),
            "work_state": host_info.get("work_state"),
            "webapi_online": bool(host_info.get("webapi_online")),
            "daemon_running": bool(daemon_info.get("running")),
            "collector_count": len(daemon_info.get("collectors") or []),
            "buffers_count": len(buffers),
            "next_actions": next_actions,
        }
        if mem.get("events_total", 0) > 0:
            lite_data["history_events"] = mem["events_total"]
            if mem.get("last_mutation"):
                lite_data["last_mutation"] = mem["last_mutation"]
            if mem.get("last_error"):
                lite_data["last_error"] = mem["last_error"]
        if memo_sum.get("count", 0) > 0:
            lite_data["memo_count"] = memo_sum["count"]
            lite_data["memos"] = memo_sum["highlights"]
        return CommandResult(
            data=lite_data,
            text=(
                f"onboard(lite): doctor={'OK' if lite_data['doctor_ok'] else 'WARN'} "
                f"host={lite_data['host_running']}({lite_data['active_project'] or '-'}) "
                f"daemon={lite_data['daemon_running']} buffers={lite_data['buffers_count']}"
            ),
        )

    proj_summary = _safe_projects(cfg, limit=8 if compact else 20)
    recipes = _build_recipes(project or host_info.get("project"))

    if task:
        selected_recipes = {task: recipes[task]}
    elif compact:
        selected_recipes = {k: {"summary": v["summary"], "first_cmd": v["steps"][0], "skill_topic": v["skill_topic"]} for k, v in recipes.items()}
    else:
        selected_recipes = recipes

    next_actions = []
    if not daemon_info.get("running"):
        next_actions.append("python -m vision_cli daemon start --json")
    if host_info.get("host_running") and host_info.get("project"):
        p = str(host_info["project"])
        next_actions.append(f"python -m vision_cli collect start --project {p} --comp <检测组件> --json")
    elif proj_summary.get("names"):
        next_actions.append(f"python -m vision_cli project info {proj_summary['names'][0]} --json")
    else:
        next_actions.append("python -m vision_cli recipe build --json")

    topics = list(skill_dom.skill_list(cfg).data.get("topics") or [])
    mem = hs.recent_system_memory(cfg)
    memo_sum = ms.onboard_memo_summary(cfg, project=project or host_info.get("project"), limit=5)
    data: dict[str, Any] = {
        "paths": {
            "bin_dir": str(cfg.bin_dir),
            "project_dir": str(cfg.project_dir),
            "state_dir": str(cfg.state_dir),
        },
        "environment": {
            "doctor_ok": bool(doc_info.get("ok")),
            "holders": holders_list,
            "com_dll_exists": bool((doc_checks.get("com_dll_dir") or {}).get("ok")),
        },
        "host": {
            "running": bool(host_info.get("host_running")),
            "project": host_info.get("project"),
            "work_state": host_info.get("work_state"),
            "webapi_online": bool(host_info.get("webapi_online")),
        },
        "daemon": {
            "running": bool(daemon_info.get("running")),
            "collector_count": len(daemon_info.get("collectors") or []),
        },
        "projects": proj_summary,
        "buffers": buffers,
        "history": mem,
        "memos": memo_sum,
        "available_skill_topics": topics,
        "hard_rules": HARD_RULES,
        "recipes": selected_recipes,
        "next_actions": next_actions,
        "command_capability_summary": command_registry.capability_summary(),
    }

    lines = [
        f"VisionCLI Agent 就绪检查: doctor={'OK' if data['environment']['doctor_ok'] else 'WARN'} | "
        f"host_running={data['host']['running']} ({data['host'].get('project') or '-'}) | "
        f"daemon_running={data['daemon']['running']} | projects={proj_summary['count']} | buffers={len(buffers)}",
        "建议下一步:",
    ]
    lines.extend(f"  - {cmd}" for cmd in next_actions)
    return CommandResult(data=data, text="\n".join(lines))


def recipe(
    cfg: RuntimeConfig,
    task: str,
    *,
    project: str | None = None,
    flow: bool = False,
    export: str | None = None,
    run: bool = False,
    vars_list: list[str] | None = None,
    apply: bool = False,
    strict_plan: bool = False,
    problems_only: bool = False,
) -> CommandResult:
    """Return one executable workflow recipe with platform guardrails.

    Default output (no flow flags) is byte-for-byte compatible with the original
    copy-paste recipe list. ``flow``/``export``/``run`` expose the same recipe as
    an ordinary, freely editable flow spec. ``run`` executes it through
    ``flow.flow_run``; without ``apply`` mutating steps receive no ``--apply`` and
    explicit-apply-only steps are omitted, so execution stays preview-only.
    """
    if task not in VALID_TASKS:
        raise UsageError(f"未知 recipe 类型 {task!r}，可选: {', '.join(VALID_TASKS)}")
    all_recipes = _build_recipes(project)
    chosen = dict(all_recipes[task])
    chosen["task"] = task
    chosen["hard_rules"] = HARD_RULES
    lines = [f"[{task}] {chosen['summary']}", f"适用场景: {chosen['when']}", "推荐步骤:"]
    lines.extend(f"  {i}. {step}" for i, step in enumerate(chosen["steps"], start=1))

    overrides = _parse_recipe_vars(vars_list)
    wants_spec = bool(flow or export or run)
    spec: dict[str, Any] | None = None
    if wants_spec:
        spec = _build_flow_spec(task, project, apply=apply, var_overrides=overrides)

    if spec is not None and (flow or export):
        chosen["flow"] = spec

    if export:
        path = Path(export).expanduser()
        if _path_within(path, cfg.bin_dir):
            raise UsageError(f"拒绝导出到 bin_dir（{cfg.bin_dir}）内: {path}")
        payload = json.dumps(spec, ensure_ascii=False, indent=2) + "\n"
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        try:
            tmp.write_text(payload, encoding="utf-8")
            tmp.replace(path)
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:  # pragma: no cover - best-effort temp cleanup
                    pass
        chosen["export"] = {
            "path": str(path),
            "applied": True,
            "effect_tier": "applied_to_disk",
            "bytes": len(payload.encode("utf-8")),
        }
        lines.append(f"已导出 flow 规格: {path}")

    if run:
        from . import flow as flow_dom

        result = flow_dom.flow_run(
            cfg,
            spec_json=json.dumps(spec, ensure_ascii=False),
            strict_plan=strict_plan,
            problems_only=problems_only,
        )
        if isinstance(result.data, dict):
            result.data.setdefault("recipe", task)
            # Keep the compact --problems-only contract free of the full spec.
            if not problems_only:
                result.data.setdefault("flow", spec)
        return result

    return CommandResult(data=chosen, text="\n".join(lines))
