"""Self-upgrade: run the interrupt-safe ``scripts/upgrade_vcli.ps1`` from a local zip or Hub Release."""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import subprocess
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any

from ..config import ASSET_ROOT, HARNESS_ROOT, RuntimeConfig
from ..envelope import CommandResult
from ..errors import RuntimeFailure, UsageError, ValidationError


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _safe_name(raw: str) -> str:
    name = str(raw or "").replace("\\", "/").rsplit("/", 1)[-1].strip()
    if not name or name in (".", ".."):
        raise ValidationError(f"非法制品文件名: {raw!r}")
    return name


def _decode_output(raw: bytes) -> str:
    for encoding in ("utf-8", "gbk", "utf-16"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _extract_json(text: str) -> dict[str, Any] | None:
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else None
    except ValueError:
        pass
    start = text.find("{")
    end = text.rfind("}")
    if start >= 0 and end > start:
        try:
            parsed = json.loads(text[start : end + 1])
            return parsed if isinstance(parsed, dict) else None
        except ValueError:
            return None
    return None


def _resolve_script(explicit: str | None) -> Path:
    candidates: list[Path] = []
    if explicit:
        candidates.append(Path(explicit).expanduser())
    candidates.extend(
        [
            ASSET_ROOT / "scripts" / "upgrade_vcli.ps1",
            HARNESS_ROOT / "scripts" / "upgrade_vcli.ps1",
            Path(__file__).resolve().parents[2] / "scripts" / "upgrade_vcli.ps1",
        ]
    )
    seen: set[str] = set()
    for candidate in candidates:
        key = str(candidate)
        if key in seen:
            continue
        seen.add(key)
        if candidate.is_file():
            return candidate.resolve()
    raise ValidationError(
        "找不到 scripts/upgrade_vcli.ps1；请用 --script 指定，或确认发布包内包含该脚本"
    )


def _artifact_entries(release: dict[str, Any]) -> list[dict[str, Any]]:
    artifacts = release.get("artifacts")
    if not isinstance(artifacts, list) or not artifacts:
        manifest = release.get("manifest")
        if isinstance(manifest, dict):
            artifacts = manifest.get("artifacts")
    if not isinstance(artifacts, list):
        return []
    return [item for item in artifacts if isinstance(item, dict)]


def _pick_artifact(
    artifacts: list[dict[str, Any]], pattern: str | None
) -> tuple[dict[str, Any], int]:
    matches: list[dict[str, Any]] = []
    if pattern:
        matches = [
            item
            for item in artifacts
            if fnmatch.fnmatch(str(item.get("name") or ""), pattern)
        ]
    if not matches:
        matches = [
            item
            for item in artifacts
            if "vcli" in str(item.get("name") or "").lower()
            and str(item.get("name") or "").lower().endswith(".zip")
        ]
    if not matches:
        names = ", ".join(str(item.get("name") or "?") for item in artifacts) or "(none)"
        raise ValidationError(
            f"Release 中没有匹配的 vcli 安装包（pattern={pattern or 'vcli*'}；artifacts={names}）"
        )
    matches.sort(key=lambda item: int(item.get("size") or 0), reverse=True)
    return matches[0], len(matches)


def _release_summary(release: dict[str, Any]) -> dict[str, Any]:
    return {
        key: release.get(key)
        for key in (
            "id",
            "version_label",
            "repository_id",
            "build_job_id",
            "state",
            "created_at",
        )
        if release.get(key) is not None
    }


def _artifact_summary(artifact: dict[str, Any]) -> dict[str, Any]:
    artifact_id = artifact.get("artifact_id") or artifact.get("id")
    return {
        "id": artifact_id,
        "name": artifact.get("name"),
        "size": artifact.get("size"),
        "sha256": artifact.get("sha256"),
    }


def _build_argv(
    script: Path,
    zip_path: str,
    *,
    root: str,
    state_dir: Path,
    apply: bool,
    migrate: bool,
    source_root: str | None,
    keep_releases: int | None,
    expected_version: str | None,
    skip_daemon: bool,
    skip_task: bool,
    no_elevation_check: bool,
) -> list[str]:
    powershell = os.environ.get("VCLI_POWERSHELL", "powershell.exe")
    argv = [
        powershell,
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        str(script),
        "-Root",
        root,
        "-Zip",
        zip_path,
        "-StateDir",
        str(state_dir),
        "-Json",
    ]
    if apply:
        argv.append("-Apply")
    if migrate:
        argv.append("-Migrate")
    if source_root:
        argv.extend(["-SourceRoot", source_root])
    if keep_releases is not None:
        argv.extend(["-KeepReleases", str(int(keep_releases))])
    if expected_version:
        argv.extend(["-ExpectedVersion", expected_version])
    if skip_daemon:
        argv.append("-SkipDaemon")
    if skip_task:
        argv.append("-SkipTask")
    if no_elevation_check:
        argv.append("-NoElevationCheck")
    return argv


def _load_hub_client(cfg: RuntimeConfig, *, server: str | None, token: str | None, timeout: float):
    from .. import hub_client as hc

    settings = hc.load_hub_settings(cfg, server_override=server, token_override=token)
    client = hc.HubClient.from_config(
        cfg, server=server, token=token, require_auth=True, timeout=timeout
    )
    return client, settings


def _resolve_release(
    client: Any,
    *,
    release_id: str | None,
    latest: bool,
    repo: str | None,
    artifact_name: str | None,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any] | None, int]:
    repo_obj: dict[str, Any] | None = None
    if latest:
        if not repo:
            raise UsageError("--latest 需要同时提供 --repo <仓库 slug 或 UUID>")
        repo_obj = client.resolve_repository(repo)
        releases = client.list_releases(str(repo_obj["id"]))
        if not releases:
            raise ValidationError(f"仓库 {repo} 还没有 Release")
        releases.sort(
            key=lambda item: str(item.get("created_at") or item.get("published_at") or ""),
            reverse=True,
        )
        release = releases[0]
    else:
        if not release_id:
            raise UsageError("需要 --release <release_id> 或 --latest --repo <repo>")
        release = client.get_release(release_id)
        repo_id = release.get("repository_id")
        if repo_id:
            try:
                repo_obj = client.get_repository(str(repo_id))
            except Exception:
                repo_obj = None
    artifact, candidates = _pick_artifact(_artifact_entries(release), artifact_name)
    return release, artifact, repo_obj, candidates


def upgrade(
    cfg: RuntimeConfig,
    *,
    zip_path: str | None = None,
    release_id: str | None = None,
    latest: bool = False,
    repo: str | None = None,
    artifact_name: str | None = "vcli-*-win64-*.zip",
    root: str = r"D:\vcli",
    apply: bool = False,
    migrate: bool = False,
    source_root: str | None = None,
    keep_releases: int | None = None,
    expected_version: str | None = None,
    script_path: str | None = None,
    timeout_seconds: float = 900.0,
    skip_daemon: bool = False,
    skip_task: bool = False,
    no_elevation_check: bool = False,
    server: str | None = None,
    token: str | None = None,
    hub_timeout: float = 30.0,
) -> CommandResult:
    """Preview or execute a self-upgrade from a local zip or a Hub Release artifact."""
    if os.name != "nt":
        raise UsageError("vcli upgrade 仅支持 Windows")
    sources = [bool(zip_path), bool(release_id), bool(latest)]
    if sum(sources) != 1:
        raise UsageError("--zip、--release、--latest 必须三选一")
    if no_elevation_check and not (skip_daemon and skip_task):
        raise UsageError("-NoElevationCheck 只能与 -SkipDaemon -SkipTask 同时使用（仅测试）")
    if timeout_seconds <= 0:
        raise UsageError("--timeout-seconds 必须大于 0")
    if not str(root or "").strip():
        raise UsageError("--root 不能为空")

    if apply and not no_elevation_check:
        from ..elevate import ElevationRequiredError, is_admin

        if not is_admin():
            raise ElevationRequiredError(
                "vcli upgrade --apply 需要管理员权限；请使用全局 --elevate、已提升的 daemon 或计划任务运行"
            )

    script = _resolve_script(script_path)
    root_text = str(root)
    stamp = datetime.now(timezone(timedelta(hours=8))).strftime("%Y%m%d_%H%M%S")
    source: dict[str, Any]
    release_obj: dict[str, Any] | None = None
    artifact_obj: dict[str, Any] | None = None
    client = None
    candidate_count = 0

    if zip_path:
        local = Path(zip_path).expanduser()
        if not local.is_file():
            raise ValidationError(f"本地升级包不存在: {local}")
        local = local.resolve()
        source = {
            "kind": "zip",
            "path": str(local),
            "bytes": local.stat().st_size,
            "sha256": _sha256_file(local),
        }
        planned_zip = str(local)
    else:
        client, _settings = _load_hub_client(
            cfg, server=server, token=token, timeout=hub_timeout
        )
        release_obj, artifact_obj, repo_obj, candidate_count = _resolve_release(
            client,
            release_id=release_id,
            latest=latest,
            repo=repo,
            artifact_name=artifact_name,
        )
        artifact_id = artifact_obj.get("artifact_id") or artifact_obj.get("id")
        if not artifact_id:
            raise ValidationError("Release 制品缺少 artifact id，无法下载")
        name = _safe_name(str(artifact_obj.get("name") or "vcli-upgrade.zip"))
        planned_zip = str(cfg.state_dir / "upgrades" / stamp / name)
        source = {
            "kind": "release",
            "release_id": release_obj.get("id"),
            "version_label": release_obj.get("version_label"),
            "repository": (
                {"id": repo_obj.get("id"), "slug": repo_obj.get("slug")}
                if isinstance(repo_obj, dict)
                else None
            ),
            "artifact": _artifact_summary(artifact_obj),
            "candidates": candidate_count,
        }

    argv = _build_argv(
        script,
        planned_zip,
        root=root_text,
        state_dir=cfg.state_dir,
        apply=apply,
        migrate=migrate,
        source_root=source_root,
        keep_releases=keep_releases,
        expected_version=expected_version,
        skip_daemon=skip_daemon,
        skip_task=skip_task,
        no_elevation_check=no_elevation_check,
    )

    if not apply:
        return CommandResult(
            data={
                "applied": False,
                "effect_tier": "previewed",
                "source": source,
                "release": _release_summary(release_obj) if release_obj else None,
                "root": root_text,
                "script": str(script),
                "zip": planned_zip,
                "command_argv": argv,
                "note": "预览：未下载、未执行；加 --apply 才会下载制品并运行升级脚本",
            },
            text=(
                f"预览 vcli 升级: source={source.get('kind')} root={root_text} "
                f"script={script.name}"
            ),
        )

    downloaded_zip = Path(planned_zip)
    if client is not None:
        expected_sha = str(artifact_obj.get("sha256") or "") or None
        artifact_id = str(artifact_obj.get("artifact_id") or artifact_obj.get("id"))
        raw = client.download_artifact_bytes(artifact_id, expected_sha256=expected_sha)
        expected_size = int(artifact_obj.get("size") or 0)
        if expected_size and len(raw) != expected_size:
            raise RuntimeFailure(
                f"下载制品大小不一致: {len(raw)} != {expected_size}",
                details={"artifact": _artifact_summary(artifact_obj)},
            )
        downloaded_zip.parent.mkdir(parents=True, exist_ok=True)
        tmp = downloaded_zip.with_suffix(downloaded_zip.suffix + ".tmp")
        tmp.write_bytes(raw)
        os.replace(tmp, downloaded_zip)
        source["downloaded_path"] = str(downloaded_zip)
        source["downloaded_sha256"] = _sha256_file(downloaded_zip)
        argv = _build_argv(
            script,
            str(downloaded_zip),
            root=root_text,
            state_dir=cfg.state_dir,
            apply=True,
            migrate=migrate,
            source_root=source_root,
            keep_releases=keep_releases,
            expected_version=expected_version,
            skip_daemon=skip_daemon,
            skip_task=skip_task,
            no_elevation_check=no_elevation_check,
        )

    try:
        proc = subprocess.run(
            argv,
            capture_output=True,
            text=False,
            timeout=max(1.0, float(timeout_seconds)),
            cwd=str(script.parent.parent),
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeFailure(
            f"升级脚本超时（{timeout_seconds}s）；下次运行 -Recover/-Apply 会依据 journal 回滚",
            code="UPGRADE_TIMEOUT",
            details={"command_argv": argv, "timeout_seconds": timeout_seconds},
        ) from exc
    except OSError as exc:
        raise RuntimeFailure(
            f"无法启动升级脚本: {exc}",
            code="UPGRADE_SPAWN_FAILED",
            details={"command_argv": argv},
        ) from exc

    stdout = _decode_output(proc.stdout or b"")
    stderr = _decode_output(proc.stderr or b"")
    parsed = _extract_json(stdout)
    code = int(proc.returncode)
    ok = code == 0 and (parsed is None or bool(parsed.get("ok", True)))
    error = None
    if not ok:
        if parsed and parsed.get("error"):
            error = str(parsed.get("error"))
        elif stderr.strip():
            error = stderr.strip().splitlines()[-1]
        elif stdout.strip():
            error = stdout.strip().splitlines()[-1]
        else:
            error = f"升级脚本退出码 {code}"
    phase = "ok"
    if not ok:
        phase = "manual" if code == 3 else "check"

    data = {
        "applied": True,
        "effect_tier": "applied_to_disk",
        "source": source,
        "release": _release_summary(release_obj) if release_obj else None,
        "root": root_text,
        "script": str(script),
        "zip": str(downloaded_zip),
        "command_argv": argv,
        "exit_code": code,
        "upgrade": parsed,
        "stdout_tail": "\n".join(stdout.strip().splitlines()[-40:]),
        "stderr_tail": "\n".join(stderr.strip().splitlines()[-20:]),
    }
    if ok:
        target = (parsed or {}).get("to_release") or (parsed or {}).get("mode") or "completed"
        return CommandResult(
            data=data,
            text=f"vcli 升级完成: root={root_text} {target}",
        )
    return CommandResult(
        data=data,
        text=f"vcli 升级未成功 (exit={code})",
        returncode=code if code in (2, 3) else 1,
        phase=phase,
        error=error,
    )


def edge_update(
    cfg: RuntimeConfig,
    *,
    manifest: str,
    root: str | None = None,
    keep_releases: int = 2,
    apply: bool = False,
    restart: bool = False,
    restart_delay_seconds: float = 6.0,
) -> CommandResult:
    """Preview or apply a versioned AutoVision Edge runtime package update."""
    from .. import edge_update as edge_update_mod

    data = edge_update_mod.apply_update(
        root, manifest, apply=apply, keep_releases=keep_releases
    )
    if restart and apply:
        from .. import edge_restart

        scheduled = edge_restart.schedule_edge_restart(
            data.get("root") or root,
            delay_seconds=restart_delay_seconds,
        )
        data = {
            **data,
            "restart_requested": True,
            "restart_scheduled": True,
            **{f"restart_{k}": v for k, v in scheduled.items() if k != "scheduled"},
        }
    elif restart:
        data = {**data, "restart_requested": True, "restart_scheduled": False}
    if not data.get("applied"):
        if data.get("already_current") or not data.get("update_available"):
            text = f"AutoVision Edge 已是最新版本: {data.get('current_version') or '未安装'}"
        else:
            text = (
                f"预览 Edge 更新: {data.get('current_version') or '未安装'} -> "
                f"{data.get('latest_version')} (加 --apply 执行)"
            )
        if data.get("restart_scheduled"):
            text += f"；将在 {data.get('restart_delay_seconds')} 秒后重启客户端"
        elif restart and not apply:
            text += "；重启需配合 --apply"
        return CommandResult(data=data, text=text)
    text = (
        f"AutoVision Edge 已切换运行包: {data.get('previous_version') or '未安装'} -> "
        f"{data.get('current_version')}"
    )
    if data.get("restart_scheduled"):
        text += f"；将在 {data.get('restart_delay_seconds')} 秒后重启客户端"
    return CommandResult(data=data, text=text)
