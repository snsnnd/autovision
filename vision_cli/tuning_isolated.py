"""Isolated-project tuning backend shell for ``algo live-tune --isolated``.

The shell materializes a runnable copy of the field runtime with the existing
Workspace core, starts a temporary host from that copy, and then reuses the
same live-host candidate/scoring core in :mod:`vision_cli.tuning_live`.

Safety contract:

* the source host must be stopped before starting the isolated host, because
  MVPlatform's native 18066 port and the project's WebApi port are fixed;
* plan-only mode (no ``--confirm-live``) never copies files or starts a host;
* the temporary host is stopped in ``finally``; ``--discard-workspace`` removes
  the materialized copy only after the host is gone.
"""

from __future__ import annotations

import shutil
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from . import env_snapshot, tune_run_store, workspace
from .config import RuntimeConfig
from .domains import algo as algo_dom
from .domains import host as host_dom
from .envelope import CommandResult
from .errors import ConflictError, RuntimeFailure, UsageError, ValidationError
from . import tuning_live

DEFAULT_CATEGORIES = ("project", "dependencies", "machine_config", "unknown")
LINK_MODES = ("copy", "hardlink")


def _workspace_target(root: Path, project: str) -> Path:
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    safe = "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in project)[:40] or "project"
    return (root / f"{stamp}_{safe}_{uuid.uuid4().hex[:6]}").resolve()


def _source_host_running(cfg: RuntimeConfig) -> bool:
    try:
        return bool(host_dom.host_state(cfg, target="mvp").data.get("running"))
    except Exception:  # noqa: BLE001 - unknown state is treated as not running
        return False


def _wait_host_ready(cfg: RuntimeConfig, *, timeout: float = 120.0) -> dict[str, Any]:
    deadline = time.monotonic() + max(0.1, timeout)
    last_error: Exception | None = None
    while time.monotonic() < deadline:
        try:
            state = host_dom.host_state(cfg, target="mvp").data
            if state.get("running") and (state.get("native_online") or state.get("webapi_online")):
                return state
        except Exception as exc:  # noqa: BLE001 - keep polling while the host loads
            last_error = exc
        time.sleep(0.5)
    raise RuntimeFailure(
        f"隔离宿主未在 {timeout:.0f}s 内就绪",
        details={"last_error": f"{type(last_error).__name__}: {last_error}" if last_error else None},
    )


def _force_kill_isolated_host(cfg: RuntimeConfig) -> dict[str, Any]:
    """Best-effort kill limited to the workspace copy's executable path."""
    try:
        import psutil
    except Exception:  # noqa: BLE001
        return {"ok": False, "error": "psutil unavailable"}
    target = str(cfg.exe_path.resolve()).casefold()
    killed: list[int] = []
    for proc in psutil.process_iter(["pid", "exe"]):
        try:
            exe = proc.info.get("exe")
            if not exe:
                continue
            if str(Path(exe).resolve()).casefold() != target:
                continue
            proc.kill()
            killed.append(int(proc.info["pid"]))
        except Exception:  # noqa: BLE001 - process may disappear mid-iteration
            continue
    return {"ok": bool(killed), "pids": killed}


def _stop_isolated_host(cfg: RuntimeConfig) -> dict[str, Any]:
    try:
        host_dom.host_stop(
            cfg,
            target="mvp",
            save=False,
            force=True,
            no_persist=True,
            timeout=15.0,
        )
        return {"ok": True, "forced": False}
    except Exception as exc:  # noqa: BLE001 - fall back to the isolated exe only
        killed = _force_kill_isolated_host(cfg)
        return {
            "ok": bool(killed.get("ok")),
            "forced": True,
            "error": f"{type(exc).__name__}: {exc}",
            "kill": killed,
        }


def _link_mode(raw: Any) -> str:
    if raw is None:
        return "copy"
    if not isinstance(raw, str) or raw not in LINK_MODES:
        raise UsageError(f"--link-mode 可选 copy / hardlink，收到: {raw!r}")
    return raw


def _link_counts(payload: dict[str, Any]) -> dict[str, Any]:
    totals = payload.get("totals") or {}
    return {
        "copy_count": int(totals.get("copy_count") or len(payload.get("copied") or [])),
        "hardlink_count": int(totals.get("hardlink_count") or len(payload.get("hardlinked") or [])),
        "already_present_count": int(totals.get("already_present_count")
                                     or len(payload.get("already_present") or [])),
        "copy_size": int(totals.get("copy_size") or 0),
        "hardlink_size": int(totals.get("hardlink_size") or 0),
    }


def _workspace_plan(
    cfg: RuntimeConfig,
    project: str,
    *,
    source_bin_dir: str | None,
    workspace_root: str | None,
    link_mode: str = "copy",
) -> tuple[Path, Path, dict[str, Any], dict[str, Any]]:
    mode = _link_mode(link_mode)
    source_bin = Path(source_bin_dir).expanduser().resolve() if source_bin_dir else cfg.bin_dir.resolve()
    if not source_bin.is_dir():
        raise UsageError(f"--source-bin-dir 不存在或不是目录: {source_bin}")
    if not cfg.resolve_project_file(project).is_file():
        raise UsageError(f"源工程不存在: {cfg.resolve_project_file(project)}")
    root = Path(workspace_root).expanduser().resolve() if workspace_root else (cfg.state_dir / "tune_workspaces").resolve()
    target = _workspace_target(root, project)
    inventory = env_snapshot.build_inventory(source_bin)
    manifest = workspace.build_workspace_manifest(
        inventory=inventory,
        categories=DEFAULT_CATEGORIES,
        link_mode=mode,
    )
    plan = workspace.plan_workspace(manifest, target, link_mode=mode)
    summary = {
        "ok": bool(plan.get("ok")),
        "source_bin_dir": str(source_bin),
        "target_dir": str(target),
        "link_mode": mode,
        "file_count": len(plan.get("files") or []),
        "totals": plan.get("totals"),
        **_link_counts(plan),
        "categories": DEFAULT_CATEGORIES,
        "inventory_total": len(inventory.get("files") or []),
        "inventory_categories": inventory.get("categories"),
        "errors": plan.get("errors") or [],
    }
    return source_bin, target, manifest, summary


def algo_isolated_tune(
    cfg: RuntimeConfig,
    *,
    project: str,
    component: str,
    space: dict[str, list[str]] | None = None,
    space_schema: dict[str, Any] | None = None,
    objective: dict[str, Any],
    metrics: list[str] | None = None,
    constraints: list[dict[str, Any]] | None = None,
    strategy: str = "grid",
    max_evals: int = 8,
    seed: int = 0,
    early_stop_patience: int = 0,
    min_delta: float = 0.0,
    frames: int = 3,
    warmup_frames: int = 1,
    interval: float = 0.2,
    settle_ms: int = 100,
    confirm_live: bool = False,
    apply_best: bool = False,
    no_run_record: bool = False,
    source_bin_dir: str | None = None,
    workspace_root: str | None = None,
    link_mode: str = "copy",
    discard_workspace: bool = False,
    cli_argv: list[str] | None = None,
    progress: Callable[[str], None] | None = None,
    control: Any | None = None,
) -> CommandResult:
    """Search a component in an isolated project copy and temporary host.

    ``control`` (or the thread-local daemon context) is checked between
    stages: workspace materialize, temp-host start, tuning, stop. Pause blocks
    at the next stage boundary; cancel raises a structured
    :class:`vision_cli.tuning_live.TuneCancelled` after the ``finally`` stops
    the temporary host (and discards the workspace when requested).
    """
    project_text = str(project or "").strip()
    component_text = str(component or "").strip()
    if not project_text or not component_text:
        raise UsageError("--project 与 --component 不能为空")
    if apply_best:
        raise UsageError("--isolated 不支持 --apply-best；隔离宿主停止后参数不会回写生产工程")
    if max_evals <= 0:
        raise UsageError("--max-evals 必须大于 0")
    if frames < 1:
        raise UsageError("--frames 必须大于等于 1")
    if warmup_frames < 0:
        raise UsageError("--warmup-frames 不能小于 0")
    if interval <= 0:
        raise UsageError("--interval 必须大于 0")
    if settle_ms < 0:
        raise UsageError("--settle-ms 不能小于 0")
    strategy_key = algo_dom._canonical_auto_tune_strategy(strategy)
    if strategy_key not in algo_dom._AUTO_TUNE_SEQUENTIAL_STRATEGIES:
        raise UsageError(
            "--strategy 可选 grid / coordinate / random / tpe / evolution / gp（隔离模式不支持多保真策略）"
        )
    schema, space_fingerprint, space_source = algo_dom._normalize_auto_tune_space(
        space, space_schema
    )
    link_mode = _link_mode(link_mode)

    context = algo_dom._resolve_component_tune_context(
        cfg, project_text, component_text, allow_non_algorithm=True
    )
    normalized_objective = algo_dom._normalize_objective(objective)
    constraints = list(constraints or [])
    candidates = algo_dom._auto_tune_initial_candidates(
        schema, strategy_key, max_evals, seed, legacy_space=space
    )
    source_bin, target, manifest, workspace_summary = _workspace_plan(
        cfg, project_text, source_bin_dir=source_bin_dir, workspace_root=workspace_root,
        link_mode=link_mode,
    )
    tuning_live._emit_progress(
        progress,
        f"isolated-tune: workspace plan target={target} "
        f"files={workspace_summary.get('file_count')} link_mode={link_mode} "
        f"candidates={len(candidates)}",
    )
    plan = {
        "backend": "isolated_project",
        "project": project_text,
        "component": component_text,
        "algo": context.get("algo"),
        "source_bin_dir": str(source_bin),
        "workspace_dir": str(target),
        "link_mode": link_mode,
        "workspace_plan": workspace_summary,
        "candidates": candidates,
        "candidates_count": len(candidates),
        "objective_normalized": normalized_objective,
        "constraints": constraints,
        "space_schema": schema,
        "space_fingerprint": space_fingerprint,
        "space_source": space_source,
        "strategy": strategy_key,
        "adaptive": strategy_key in algo_dom._AUTO_TUNE_ADAPTIVE_STRATEGIES,
        "max_evals": max_evals,
        "early_stop_patience": early_stop_patience,
        "min_delta": min_delta,
        "frames": frames,
        "warmup_frames": warmup_frames,
        "interval": interval,
        "settle_ms": settle_ms,
        "discard_workspace": bool(discard_workspace),
        "requires_confirmation": True,
        "source_host_must_be_stopped": True,
    }
    if not confirm_live:
        return CommandResult(
            data={
                "project": project_text,
                "component": component_text,
                "algo": context.get("algo"),
                "context": context,
                "objective": objective,
                "objective_normalized": normalized_objective,
                "constraints": constraints,
                "candidates": candidates,
                "plan": plan,
                "space_schema": schema,
                "space_fingerprint": space_fingerprint,
                "space_source": space_source,
                "link_mode": link_mode,
                "workspace_link_counts": _link_counts(workspace_summary),
                "requires_confirmation": True,
                "execution_mode": "isolated_plan",
                "results": [],
                "best": None,
                "run_id": None,
                "run_dir": None,
            },
            text=(
                f"isolated-tune plan [{context.get('algo')}] component={component_text} "
                f"workspace={target} files={workspace_summary.get('file_count')} "
                f"link_mode={link_mode} "
                f"candidates={len(candidates)} (plan_only, requires --confirm-live)"
            ),
        )

    if _source_host_running(cfg):
        raise ConflictError(
            "源宿主仍在运行；隔离调参需要先停止源宿主（18066/WebApi 端口冲突）",
            details={"source_bin_dir": str(cfg.bin_dir)},
        )
    if not workspace_summary.get("ok"):
        raise ValidationError(
            "隔离工作区计划不可用",
            details={"workspace_plan": workspace_summary},
        )

    control = tuning_live._resolve_control(control)
    tuning_live._control_boundary(control, progress, "workspace materialize")
    tuning_live._emit_progress(
        progress,
        f"isolated-tune: workspace materialize target={target}",
    )
    created = workspace.create_workspace(manifest, target, apply=True, link_mode=link_mode)
    if not created.get("ok"):
        raise ValidationError(
            "隔离工作区物化失败",
            details={
                "target_dir": str(target),
                "link_mode": link_mode,
                "errors": created.get("errors") or [],
                "state": created.get("state"),
            },
        )
    workspace_summary = {
        **workspace_summary,
        "link_mode": link_mode,
        "totals": created.get("totals", workspace_summary.get("totals")),
        **_link_counts(created),
        "fallback_count": len(created.get("fallbacks") or []),
        "fallbacks": list(created.get("fallbacks") or []),
    }

    tuning_live._emit_progress(
        progress,
        f"isolated-tune: workspace ready target={target} "
        f"link_mode={link_mode} "
        f"copied={workspace_summary.get('copy_count')} "
        f"hardlinked={workspace_summary.get('hardlink_count')}",
    )
    # MVPlatform expects its runtime evidence dirs to exist before loading a
    # project; Workspace intentionally excludes evidence-category files.
    for runtime_dir in ("log", "Crash", "BackupProject"):
        (target / runtime_dir).mkdir(parents=True, exist_ok=True)

    iso_project_dir = target / "Project"
    iso_cfg = RuntimeConfig.load(
        bin_dir=target,
        project_dir=iso_project_dir,
        state_dir=target / ".state",
    )
    started_at = time.monotonic()
    start_payload: dict[str, Any] | None = None
    start_error: str | None = None
    host_state: dict[str, Any] | None = None
    stop_result: dict[str, Any] | None = None
    live_result: CommandResult | None = None
    result_data: dict[str, Any] = {}
    host_attempted = False
    cancel_exc: BaseException | None = None
    try:
        tuning_live._control_boundary(control, progress, "temp host start")
        host_attempted = True
        tuning_live._emit_progress(
            progress,
            f"isolated-tune: temp host start project={project_text}",
        )
        try:
            started = host_dom.host_start(
                iso_cfg,
                project=project_text,
                run=True,
                window_mode="minimized",
            )
            start_payload = dict(started.data or {})
        except Exception as exc:  # noqa: BLE001 - host_start may time out while loading
            start_error = f"{type(exc).__name__}: {exc}"
        host_state = _wait_host_ready(iso_cfg)
        tuning_live._emit_progress(
            progress,
            f"isolated-tune: temp host ready "
            f"running={bool((host_state or {}).get('running'))} "
            f"native_online={bool((host_state or {}).get('native_online'))} "
            f"webapi_online={bool((host_state or {}).get('webapi_online'))}",
        )
        tuning_live._control_boundary(control, progress, "live tuning")
        tuning_live._emit_progress(
            progress,
            f"isolated-tune: live tuning candidates={len(candidates)}",
        )
        live_result = tuning_live.algo_live_tune(
            iso_cfg,
            project=project_text,
            component=component_text,
            space=space,
            space_schema=space_schema,
            objective=objective,
            metrics=metrics,
            constraints=constraints,
            strategy=strategy_key,
            max_evals=max_evals,
            seed=seed,
            early_stop_patience=early_stop_patience,
            min_delta=min_delta,
            frames=frames,
            warmup_frames=warmup_frames,
            interval=interval,
            settle_ms=settle_ms,
            confirm_live=True,
            apply_best=False,
            no_run_record=True,
            cli_argv=cli_argv,
            progress=progress,
            control=control,
        )
        result_data = dict(live_result.data or {})
    except tuning_live.TuneCancelled as exc:
        # Defer the raise until the ``finally`` has stopped the temp host and
        # (optionally) discarded the workspace; attach that evidence below.
        cancel_exc = exc
    finally:
        if host_attempted:
            stop_result = _stop_isolated_host(iso_cfg)
            tuning_live._emit_progress(
                progress,
                f"isolated-tune: host stop "
                f"{'ok' if stop_result.get('ok') else 'FAILED'} "
                f"forced={bool(stop_result.get('forced'))}",
            )
        else:
            stop_result = {"ok": True, "skipped": True, "reason": "host not started"}
        if discard_workspace:
            try:
                shutil.rmtree(target, ignore_errors=False)
                workspace_summary = {**workspace_summary, "discarded": True}
            except OSError as exc:
                workspace_summary = {
                    **workspace_summary,
                    "discarded": False,
                    "discard_error": f"{type(exc).__name__}: {exc}",
                }
            tuning_live._emit_progress(
                progress,
                f"isolated-tune: workspace discard "
                f"{'ok' if workspace_summary.get('discarded') else 'FAILED'} target={target}",
            )

    if cancel_exc is not None:
        if hasattr(cancel_exc, "details"):
            cancel_exc.details.update({  # type: ignore[attr-defined]
                "execution_mode": "isolated_project",
                "isolated": {
                    "source_bin_dir": str(source_bin),
                    "workspace_dir": str(target),
                    "link_mode": link_mode,
                    "workspace": workspace_summary,
                    "host_started": start_payload,
                    "host_start_error": start_error,
                    "host_state": host_state,
                    "host_stop": stop_result,
                    "discarded": bool(workspace_summary.get("discarded")),
                },
            })
        raise cancel_exc

    duration_ms = (time.monotonic() - started_at) * 1000
    status = "ok" if live_result is not None and live_result.returncode == 0 else "failed"
    run_id: str | None = None
    run_dir: str | None = None
    if not no_run_record:
        record = tune_run_store.write_run_record(
            state_dir=cfg.state_dir,
            kind=tune_run_store.KIND_ISOLATED_TUNE,
            algo=result_data.get("algo"),
            args={
                "project": project_text,
                "component": component_text,
                "source_bin_dir": str(source_bin),
                "workspace_dir": str(target),
                "link_mode": link_mode,
                "workspace_link_counts": _link_counts(workspace_summary),
                "space": space,
                "space_schema": schema,
                "space_fingerprint": space_fingerprint,
                "space_source": space_source,
                "objective": objective,
                "metrics": list(metrics or []),
                "constraints": constraints,
                "strategy": strategy_key,
                "max_evals": max_evals,
                "seed": seed,
                "early_stop_patience": early_stop_patience,
                "min_delta": min_delta,
                "frames": frames,
                "warmup_frames": warmup_frames,
                "interval": interval,
                "settle_ms": settle_ms,
                "confirm_live": True,
                "apply_best": False,
                "isolated": True,
                "discard_workspace": bool(discard_workspace),
            },
            dataset=None,
            duration_ms=duration_ms,
            status=status,
            metrics={
                "candidates": len(result_data.get("results") or []),
                "valid": result_data.get("valid_count"),
                "best": result_data.get("best"),
                "workspace": workspace_summary,
                "host_start_error": start_error,
                "host_state": host_state,
                "stop": stop_result,
            },
            seed=seed,
            cli_argv=cli_argv,
            results=list(result_data.get("results") or []),
        )
        run_id = record.get("run_id")
        run_dir = record.get("run_dir")
        tuning_live._emit_progress(
            progress,
            f"isolated-tune: run record {run_id} -> {run_dir}",
        )

    data = {
        **result_data,
        "execution_mode": "isolated_project",
        "link_mode": link_mode,
        "workspace_link_counts": _link_counts(workspace_summary),
        "isolated": {
            "source_bin_dir": str(source_bin),
            "workspace_dir": str(target),
            "link_mode": link_mode,
            "workspace": workspace_summary,
            "host_started": start_payload,
            "host_start_error": start_error,
            "host_state": host_state,
            "host_stop": stop_result,
            "duration_ms": round(duration_ms, 2),
            "discarded": bool(workspace_summary.get("discarded")),
        },
        "run_id": run_id,
        "run_dir": run_dir,
    }
    base_text = live_result.text if live_result is not None else ""
    text = "\n".join(
        line
        for line in (
            base_text,
            f"ISOLATED workspace={target} host_stop={'ok' if stop_result and stop_result.get('ok') else 'FAILED'}",
            f"ISOLATED run={run_id} -> {run_dir}" if run_id else "",
        )
        if line
    )
    return CommandResult(
        data=data,
        text=text,
        returncode=live_result.returncode if live_result is not None else 5,
        phase=live_result.phase if live_result is not None else "runtime",
        partial=bool(live_result.partial) if live_result is not None else False,
        error=live_result.error if live_result is not None else "隔离调参未产生结果",
    )
