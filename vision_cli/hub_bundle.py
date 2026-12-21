"""Standard Hub vision repository layout, knowledge generation, publish/pull, and DLL dependency sync."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import stat as stat_module
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping, Sequence

from . import catalog, env_snapshot, share_bundle
from . import xml_store as xs
from .config import RuntimeConfig
from .errors import CliError, UsageError, ValidationError
from .hub_client import (
    MAX_REST_BLOB_BYTES,
    MAX_ATTACHMENT_BYTES,
    HubClient,
    git_blob_sha1,
    sha256_file,
)
from .xml_store import atomic_write_bytes

ENV_MANIFEST_PATH = "env.manifest.json"
ENV_INVENTORY_PATH = "env.inventory.json"
WORKSPACE_DELIVERY_PATH = "workspace.delivery.json"
DEPS_MANIFEST_PATH = "deps-manifest.json"
PIPELINE_PATH = ".hub/pipeline.json"
DEPLOY_MANIFEST_PATH = ".hub/deploy.json"
DEPLOY_PIPELINE_PATH = ".hub/pipelines/deploy.json"
DIAGNOSE_PIPELINE_PATH = ".hub/pipelines/diagnose.json"


def slugify_name(name: str, *, fallback: str = "vision-project") -> str:
    s = re.sub(r"[^a-z0-9-]+", "-", str(name or "").strip().lower())
    s = re.sub(r"-{2,}", "-", s).strip("-")
    if not s:
        return fallback
    return s[:63].strip("-") or fallback


def _is_text_file(rel_path: str, raw: bytes) -> bool:
    ext = Path(rel_path).suffix.lower()
    if ext in (".xml", ".json", ".md", ".txt", ".c", ".h", ".cpp", ".hpp", ".ui", ".csv", ".ini", ".cfg"):
        try:
            raw.decode("utf-8")
            return True
        except UnicodeDecodeError:
            return False
    return False


def _make_commit_change(path: str, raw: bytes) -> dict[str, Any]:
    if _is_text_file(path, raw):
        return {"op": "upsert", "path": path, "text": raw.decode("utf-8")}
    return {"op": "upsert", "path": path, "content_base64": base64.b64encode(raw).decode("ascii")}


def build_env_manifest(cfg: RuntimeConfig, proj_path: Path, brief: dict[str, Any]) -> dict[str, Any]:
    """Build `env.manifest.json` summarizing required Com_dlls (with SHA-256) and host bindings."""
    libs_meta: list[dict[str, Any]] = []
    for lib in brief.get("libraries") or []:
        fname = lib if str(lib).lower().endswith(".dll") else f"{lib}.dll"
        optional = Path(fname).stem.casefold() == "webapi"
        dll_path = cfg.com_dll_dir / fname
        exists = catalog.com_dll_exists(cfg.com_dll_dir, str(lib))
        entry: dict[str, Any] = {
            "name": str(lib),
            "filename": fname,
            "optional": optional,
            "local_exists": bool(exists),
            "sha256": sha256_file(dll_path) if dll_path.is_file() else None,
            "size": dll_path.stat().st_size if dll_path.is_file() else None,
        }
        libs_meta.append(entry)

    return {
        "schema_version": 1,
        "project": proj_path.stem,
        "xml_file": proj_path.name,
        "libraries": libs_meta,
        "companion_files": list(brief.get("companion_files") or []),
        "env_bindings": list(brief.get("env_bindings") or []),
    }


def build_knowledge_pages(
    brief: dict[str, Any],
    env_manifest: dict[str, Any],
) -> dict[str, str]:
    """Derive `.hub/knowledge/*.md` pages from `build_project_brief` and `env_manifest`."""
    proj = brief["project"]
    md = str(brief.get("markdown") or "")

    # 1. overview.md
    libs_lines = []
    for lib in env_manifest.get("libraries") or []:
        opt = " (可选)" if lib.get("optional") else ""
        sha = lib.get("sha256") or "未在本机计算"
        libs_lines.append(f"- `{lib['filename']}`{opt} — sha256: `{sha}`")

    overview_lines = [
        f"# 视觉工程总览：{proj}",
        "",
        "## 基本信息",
        f"- 工程名：`{proj}`",
        f"- XML 文件：`project/{env_manifest['xml_file']}`",
        f"- 蓝图定义：`project/blueprint.json`",
        f"- 伴生文件数：`{len(env_manifest.get('companion_files') or [])}`",
        "",
        "## 依赖算子库（Com_dll）",
        *(libs_lines or ["- （未声明外部算子库）"]),
        "",
        "## 完整结构与拓扑简报",
        md,
    ]

    # 2. tuning-notes.md
    memos = brief.get("memos") or []
    memo_lines: list[str] = []
    for m in memos:
        pin = "[置顶] " if m.get("pinned") else ""
        scope = m.get("scope") or "project"
        target = f" `{m['target']}`" if m.get("target") else ""
        key_lbl = f" (`{m['key']}`)" if m.get("key") else ""
        memo_lines.append(f"- {pin}**[{m.get('tag', 'tip')}]** ({scope}{target}){key_lbl}: {m.get('text', '')}")

    tuning_lines = [
        f"# 调参经验与算子说明：{proj}",
        "",
        "## 经验笔记与红线（来自 `vcli memo`）",
        *(memo_lines or ["- （暂无记录，可用 `vcli memo set` 补充后重新 `vcli hub publish`）"]),
        "",
        "## 推荐心跳监控属性",
        f"- `{brief.get('monitor_heartbeat') or '（待定）'}`",
    ]

    # 3. troubleshooting.md
    env_rows = [
        f"| `{b['component']}` | `{b['property']}` | `{b['value']}` |"
        for b in (env_manifest.get("env_bindings") or [])
    ]
    recent_err_lines: list[str] = []
    for ev in brief.get("recent_events") or []:
        if not ev.get("ok"):
            recent_err_lines.append(f"- {ev.get('ts', '-')} `{ev.get('op', '-')}`: {ev.get('error') or ev.get('returncode')}")

    trouble_lines = [
        f"# 现场部署与排查指南：{proj}",
        "",
        "## 跨环境绑定项（新工控机需核对或重绑定）",
    ]
    if env_rows:
        trouble_lines.extend(["| 组件 | 属性 | 开发机原值 |", "|---|---|---|", *env_rows])
    else:
        trouble_lines.append("- （无显式环境绑定属性）")

    trouble_lines.extend([
        "",
        "## 最近操作异常记录",
        *(recent_err_lines or ["- （最近历史记录无失败事件）"]),
        "",
        "## 现场快速导入与诊断命令",
        "```powershell",
        f"python -m vision_cli hub pull <repo> --with-deps --apply --json",
        f"python -m vision_cli project validate {proj} --strict --with-resources --json",
        f"python -m vision_cli diagnose {proj} --compact --json",
        "```",
    ])

    return {
        ".hub/knowledge/overview.md": "\n".join(overview_lines).rstrip() + "\n",
        ".hub/knowledge/tuning-notes.md": "\n".join(tuning_lines).rstrip() + "\n",
        ".hub/knowledge/troubleshooting.md": "\n".join(trouble_lines).rstrip() + "\n",
    }


def _attach_runner_constraints(
    pipeline: dict[str, Any],
    *,
    platform: str | None = None,
    labels: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    if platform and str(platform).strip():
        pipeline["platform"] = str(platform).strip()
    if labels:
        clean_labels = {str(k).strip(): str(v).strip() for k, v in labels.items() if str(k).strip()}
        if clean_labels:
            pipeline["labels"] = clean_labels
    return pipeline


def build_default_pipeline(
    project_name: str,
    *,
    platform: str | None = None,
    labels: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Generate `.hub/pipeline.json` strictly matching Hub's v1 runner validation schema."""
    return _attach_runner_constraints(
        {
            "version": 1,
            "steps": [
                {
                    "executable": "vcli",
                    "args": [
                        "project",
                        "validate",
                        f"project/{project_name}.xml",
                        "--strict",
                        "--json",
                    ],
                    "timeout_seconds": 120,
                }
            ],
            "artifact_paths": [
                "BRIEF.md",
                ENV_MANIFEST_PATH,
            ],
        },
        platform=platform,
        labels=labels,
    )


def build_deploy_pipeline(
    project_name: str,
    *,
    platform: str | None = None,
    labels: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Generate `.hub/pipelines/deploy.json` for field deployment + resource verification."""
    return _attach_runner_constraints(
        {
            "version": 1,
            "steps": [
                {
                    "executable": "vcli",
                    "args": [
                        "hub",
                        "field-deploy",
                        "--bundle-dir",
                        "project",
                        "--as",
                        project_name,
                        "--out-dir",
                        "deploy_report",
                        "--apply",
                        "--json",
                    ],
                    "timeout_seconds": 300,
                }
            ],
            "artifact_paths": [
                "deploy_report",
            ],
        },
        platform=platform,
        labels=labels,
    )


def build_deploy_manifest(project_name: str) -> dict[str, Any]:
    """Generate `.hub/deploy.json` strictly matching Hub schema 15 `ValidateDeployManifest`."""
    return {
        "version": 1,
        "steps": [
            {
                "executable": "vcli",
                "args": [
                    "hub",
                    "field-deploy",
                    "--bundle-dir",
                    "project",
                    "--as",
                    project_name,
                    "--out-dir",
                    "deploy_report",
                    "--apply",
                    "--json",
                ],
                "timeout_seconds": 300,
            }
        ],
        "health_check": {
            "executable": "vcli",
            "args": [
                "project",
                "validate",
                project_name,
                "--strict",
                "--with-resources",
                "--json",
            ],
            "timeout_seconds": 120,
        },
    }


def build_diagnose_pipeline(
    project_name: str,
    *,
    platform: str | None = None,
    labels: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Generate `.hub/pipelines/diagnose.json` for remote field health & NG collage collection."""
    return _attach_runner_constraints(
        {
            "version": 1,
            "steps": [
                {
                    "executable": "vcli",
                    "args": [
                        "hub",
                        "field-diagnose",
                        project_name,
                        "--out-dir",
                        "diag_report",
                        "--json",
                    ],
                    "timeout_seconds": 180,
                }
            ],
            "artifact_paths": [
                "diag_report",
            ],
        },
        platform=platform,
        labels=labels,
    )


def _delivery_id_from_inventory(root: Path, inventory: Mapping[str, Any]) -> str:
    """Derive a stable delivery id without embedding local absolute paths."""
    workspace_manifest = root / ".workspace" / "manifest.json"
    if workspace_manifest.is_file():
        try:
            manifest = json.loads(workspace_manifest.read_text(encoding="utf-8"))
            if isinstance(manifest, dict) and isinstance(manifest.get("delivery_id"), str):
                return manifest["delivery_id"]
        except (OSError, UnicodeDecodeError, ValueError):
            pass
    files = []
    for item in inventory.get("files") or []:
        if isinstance(item, Mapping):
            files.append({key: item.get(key) for key in ("category", "path", "size", "sha256")})
    payload = {"schema_version": 1, "files": sorted(files, key=lambda x: (str(x.get("path")), str(x.get("category"))))}
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def build_repo_snapshot_files(
    cfg: RuntimeConfig,
    project: str,
    *,
    goal: str | None = None,
    history_limit: int = 15,
    platform: str | None = None,
    labels: Mapping[str, str] | None = None,
    env_root: str | Path | None = None,
) -> dict[str, Any]:
    """Build project files plus an optional metadata-only environment inventory."""
    proj_path = cfg.resolve_project_file(project)
    inventory_data: dict[str, Any] = {}
    if env_root is not None:
        if not str(env_root).strip():
            raise UsageError("--env-root 不能为空")
        try:
            inventory = env_snapshot.build_inventory(env_root)
        except env_snapshot.InventoryError as exc:
            raise UsageError(f"--env-root 无效: {exc}") from exc
        # Keep repeated publishes stable; the commit provides the capture time.
        inventory.pop("generated_at", None)
        inventory_data = {
            "env_inventory_path": ENV_INVENTORY_PATH,
            "env_inventory": inventory,
            "workspace_delivery": {
                "schema_version": 1,
                "delivery_id": _delivery_id_from_inventory(Path(env_root).resolve(), inventory),
                "env_inventory_path": ENV_INVENTORY_PATH,
                "acceptance_next_steps": [
                    "workspace verify <target>",
                    "project acceptance <project> --workspace <target>",
                    "project acceptance <project> --workspace <target> --live",
                ],
            },
        }
    brief = share_bundle.build_project_brief(
        cfg,
        proj_path.stem,
        goal=goal,
        history_limit=history_limit,
        exclude_op_prefixes=("hub.",),
    )
    env_manifest = build_env_manifest(cfg, proj_path, brief)

    with tempfile.TemporaryDirectory() as tmp_dir:
        stage = Path(tmp_dir) / "bundle"
        share_res = share_bundle.export_share_bundle(
            cfg,
            proj_path.stem,
            out=str(stage),
            zip_output=False,
            goal=goal,
            history_limit=history_limit,
            exclude_op_prefixes=("hub.",),
        )

        files: dict[str, bytes] = {}
        for fpath in sorted(p for p in stage.rglob("*") if p.is_file()):
            rel = fpath.relative_to(stage).as_posix()
            raw = fpath.read_bytes()
            if rel == "BRIEF.md":
                files["BRIEF.md"] = raw
            else:
                files[f"project/{rel}"] = raw

    files[ENV_MANIFEST_PATH] = (json.dumps(env_manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    for kpath, ktext in build_knowledge_pages(brief, env_manifest).items():
        files[kpath] = ktext.encode("utf-8")
    files[PIPELINE_PATH] = (
        json.dumps(build_default_pipeline(proj_path.stem, platform=platform, labels=labels), ensure_ascii=False, indent=2) + "\n"
    ).encode("utf-8")
    files[DEPLOY_MANIFEST_PATH] = (
        json.dumps(build_deploy_manifest(proj_path.stem), ensure_ascii=False, indent=2) + "\n"
    ).encode("utf-8")
    files[DEPLOY_PIPELINE_PATH] = (
        json.dumps(build_deploy_pipeline(proj_path.stem, platform=platform, labels=labels), ensure_ascii=False, indent=2) + "\n"
    ).encode("utf-8")
    files[DIAGNOSE_PIPELINE_PATH] = (
        json.dumps(build_diagnose_pipeline(proj_path.stem, platform=platform, labels=labels), ensure_ascii=False, indent=2) + "\n"
    ).encode("utf-8")

    if inventory_data:
        # Only serialize metadata: never add environment files to the bundle.
        files[ENV_INVENTORY_PATH] = (
            json.dumps(inventory_data["env_inventory"], ensure_ascii=False, indent=2) + "\n"
        ).encode("utf-8")
        # Delivery metadata is returned in the receipt; keep the historical
        # bundle file set unchanged for existing consumers.

    oversized = [
        {"path": p, "size": len(raw)}
        for p, raw in sorted(files.items())
        if len(raw) > MAX_REST_BLOB_BYTES
    ]

    return {
        "project": proj_path.stem,
        "xml_file": proj_path.name,
        "files": files,
        "oversized": oversized,
        "env_manifest": env_manifest,
        "workspace_delivery": inventory_data.get("workspace_delivery"),
        "brief": brief,
        "share_summary": share_res,
        **inventory_data,
    }


def _resolve_branch_head(client: HubClient, repo_id: str, branch_full: str) -> str | None:
    short = branch_full.removeprefix("refs/heads/")
    for ref in client.list_refs(repo_id):
        if ref.get("type") == "branch" and ref.get("name") in (short, branch_full):
            return str(ref["oid"])
    return None


def _publish_commit_plan(
    client: HubClient, changes: Sequence[Mapping[str, Any]], *, branch: str,
    expected_head_oid: str | None, message: str,
) -> dict[str, Any]:
    """Read-only preflight shared by previews and apply, before creating refs/repos."""
    batches = client.plan_commit_changes(branch=branch, expected_head_oid=expected_head_oid,
                                         message=message, changes=changes) if changes else []
    return {
        "max_request_bytes": client.max_commit_request_bytes,
        "batches_count": len(batches),
        "atomic": len(batches) <= 1,
        "batches": [{"changes_count": len(batch["changes"]), "request_bytes": len(client.json_bytes(batch))}
                    for batch in batches],
    }


def _only_share_metadata_churn(
    client: HubClient, repo_id: str, existing_blobs: Mapping[str, str],
    files: Mapping[str, bytes], upserts: Sequence[str],
) -> bool:
    """Skip timestamp churn only if the existing manifest still verifies its tree.

    An interrupted publish may have uploaded all data but not the final manifest.
    That manifest-only remainder must never be mistaken for a timestamp-only noop.
    """
    manifest_path = "project/share_manifest.json"
    try:
        remote_manifest = json.loads(client.get_blob_bytes(repo_id, existing_blobs[manifest_path]).decode("utf-8"))
        local_manifest = json.loads(files[manifest_path].decode("utf-8"))
        ignore = {"created_at", "import_cmd", "checksums"}
        if ({k: v for k, v in remote_manifest.items() if k not in ignore}
                != {k: v for k, v in local_manifest.items() if k not in ignore}):
            return False
        checksums = dict(local_manifest["checksums"])
        if "project/memos.json" in upserts:
            remote_raw = client.get_blob_bytes(repo_id, existing_blobs["project/memos.json"])
            remote_memos = json.loads(remote_raw.decode("utf-8"))
            local_memos = json.loads(files["project/memos.json"].decode("utf-8"))
            if remote_memos.get("memos") != local_memos.get("memos"):
                return False
            checksums["memos.json"] = hashlib.sha256(remote_raw).hexdigest()
        return remote_manifest.get("checksums") == checksums
    except (CliError, KeyError, TypeError, AttributeError, ValueError, UnicodeDecodeError):
        return False


def publish_project_to_hub(
    cfg: RuntimeConfig,
    client: HubClient,
    project: str,
    *,
    repo_ref: str,
    project_hub: str | None = None,
    create_repo: bool = False,
    branch: str | None = None,
    message: str | None = None,
    goal: str | None = None,
    platform: str | None = None,
    labels: Mapping[str, str] | None = None,
    is_agent_token: bool = False,
    apply: bool = False,
    env_root: str | Path | None = None,
) -> dict[str, Any]:
    """Package a local MVPlatform project into standard Hub repo layout, preview or commit via REST."""
    snapshot = build_repo_snapshot_files(
        cfg, project, goal=goal, platform=platform, labels=labels, env_root=env_root
    )
    inventory_data = {
        key: snapshot[key]
        for key in ("env_inventory_path", "env_inventory", "workspace_delivery")
        if key in snapshot
    }
    if snapshot["oversized"]:
        names = ", ".join(f"{x['path']}({x['size']}B)" for x in snapshot["oversized"])
        raise ValidationError(
            f"以下文件超过 Hub REST 单文件 2 MiB 上限，请拆分或移入附件/公共依赖库: {names}",
            code="HUB_BLOB_TOO_LARGE",
            details={"oversized": snapshot["oversized"]},
        )

    files: dict[str, bytes] = snapshot["files"]
    commit_msg = (message or f"publish vision project {snapshot['project']}").strip()
    repo_obj: dict[str, Any] | None = None
    will_create_repo = False
    target_proj_obj: dict[str, Any] | None = None

    try:
        repo_obj = client.resolve_repository(repo_ref, project_ref=project_hub)
    except UsageError:
        if not create_repo:
            raise
        if not project_hub:
            raise UsageError("使用 --create-repo 创建新仓库时必须指定 --project-hub（或配置 default_project）")
        target_proj_obj = client.resolve_project(project_hub)
        will_create_repo = True

    if will_create_repo:
        slug = slugify_name(repo_ref.split("/")[-1], fallback=slugify_name(snapshot["project"]))
        target_branch = (
            branch if branch and branch.startswith("refs/heads/")
            else (f"refs/heads/{branch}" if branch else (f"refs/heads/agent/{slug}" if is_agent_token else "refs/heads/main"))
        )
        planned_upserts = sorted(files.keys())
        planned_changes = [_make_commit_change(path, files[path])
                           for path in sorted(files, key=lambda p: (p == "project/share_manifest.json", p))]
        commit_plan = _publish_commit_plan(client, planned_changes, branch=target_branch,
                                           expected_head_oid=None, message=commit_msg)
        if apply:
            assert target_proj_obj is not None
            repo_obj = client.create_repository(
                str(target_proj_obj["id"]),
                slug=slug,
                name=snapshot["project"],
                description=goal or f"MVPlatform vision project {snapshot['project']}",
            )
            will_create_repo = False
        else:
            return {
                "applied": False,
                "effect_tier": "previewed",
                "persisted_to_hub": False,
                "project": snapshot["project"],
                "create_repo": True,
                "target_hub_project": target_proj_obj,
                "target_repo_slug": slug,
                "branch": target_branch,
                "expected_head_oid": None,
                "upserts": planned_upserts,
                "deletes": [],
                "unchanged": [],
                "changes_count": len(planned_upserts),
                "commit_plan": commit_plan,
                "env_manifest": snapshot["env_manifest"],
                **inventory_data,
            }

    assert repo_obj is not None
    repo_id = str(repo_obj["id"])
    default_branch = str(repo_obj.get("default_branch") or "main")
    if branch:
        target_branch = branch if branch.startswith("refs/heads/") else f"refs/heads/{branch}"
    elif is_agent_token:
        target_branch = f"refs/heads/agent/{slugify_name(snapshot['project'])}"
    else:
        target_branch = f"refs/heads/{default_branch}"

    head_oid = _resolve_branch_head(client, repo_id, target_branch)
    create_branch_from_oid: str | None = None
    if is_agent_token and head_oid is None:
        base_oid = _resolve_branch_head(client, repo_id, f"refs/heads/{default_branch}")
        if not base_oid:
            raise UsageError(
                "目标仓库默认分支尚未初始化，Agent 令牌无法提供非空 expected_head_oid；请先由人类账号完成首次 `hub publish`"
            )
        create_branch_from_oid = base_oid

    tree_ref = head_oid or create_branch_from_oid
    existing_blobs: dict[str, str] = {}
    if tree_ref:
        for entry in client.walk_tree_blobs(repo_id, ref=tree_ref):
            existing_blobs[str(entry["path"])] = str(entry["oid"])

    changes: list[dict[str, Any]] = []
    upsert_paths: list[str] = []
    unchanged_paths: list[str] = []
    delete_paths: list[str] = []

    for rel_path, raw in sorted(files.items()):
        local_oid = git_blob_sha1(raw)
        if existing_blobs.get(rel_path) == local_oid:
            unchanged_paths.append(rel_path)
            continue
        changes.append(_make_commit_change(rel_path, raw))
        upsert_paths.append(rel_path)

    # Prune stale files previously under `project/` or `.hub/knowledge/` that were removed locally
    for old_path in sorted(existing_blobs.keys()):
        if old_path not in files and (old_path.startswith("project/") or old_path.startswith(".hub/knowledge/")):
            changes.append({"op": "delete", "path": old_path})
            delete_paths.append(old_path)

    # The checksum manifest completes the snapshot, after all upserts/deletes.
    # Multi-request REST commits remain non-atomic; only the final head is usable.
    changes.sort(key=lambda change: change["path"] == "project/share_manifest.json")

    volatile_paths = {"project/memos.json", "project/share_manifest.json"}
    if (not delete_paths and upsert_paths and set(upsert_paths).issubset(volatile_paths)
            and _only_share_metadata_churn(client, repo_id, existing_blobs, files, upsert_paths)):
        unchanged_paths.extend(upsert_paths)
        upsert_paths.clear()
        changes.clear()

    commit_plan = _publish_commit_plan(client, changes, branch=target_branch,
                                       expected_head_oid=head_oid or create_branch_from_oid, message=commit_msg)

    if not apply:
        res_prev: dict[str, Any] = {
            "applied": False,
            "effect_tier": "previewed",
            "persisted_to_hub": False,
            "project": snapshot["project"],
            "repository": {
                "id": repo_id,
                "slug": repo_obj.get("slug"),
                "name": repo_obj.get("name"),
                "project_id": repo_obj.get("project_id"),
            },
            "branch": target_branch,
            "expected_head_oid": head_oid or create_branch_from_oid,
            "upserts": upsert_paths,
            "deletes": delete_paths,
            "unchanged": unchanged_paths,
            "changes_count": len(changes),
            "commit_plan": commit_plan,
            "env_manifest": snapshot["env_manifest"],
            **inventory_data,
        }
        if create_branch_from_oid:
            res_prev["create_branch_from"] = f"refs/heads/{default_branch}"
            res_prev["create_branch_oid"] = create_branch_from_oid
        return res_prev

    if create_branch_from_oid and changes:
        client.create_ref(repo_id, name=target_branch, oid=create_branch_from_oid)
        head_oid = create_branch_from_oid

    if not changes:
        return {
            "applied": True,
            "effect_tier": "applied_to_hub_noop",
            "persisted_to_hub": False,
            "project": snapshot["project"],
            "repository": {
                "id": repo_id,
                "slug": repo_obj.get("slug"),
                "name": repo_obj.get("name"),
                "project_id": repo_obj.get("project_id"),
            },
            "branch": target_branch,
            "head_oid": head_oid,
            "upserts": [],
            "deletes": [],
            "unchanged": unchanged_paths,
            "changes_count": 0,
            "commit_plan": commit_plan,
            "receipts": [],
            **inventory_data,
        }

    receipts = client.commit_changes(
        repo_id,
        branch=target_branch,
        expected_head_oid=head_oid,
        message=commit_msg,
        changes=changes,
    )
    final_head = receipts[-1]["head_oid"] if receipts else head_oid
    return {
        "applied": True,
        "effect_tier": "applied_to_hub",
        "persisted_to_hub": True,
        "project": snapshot["project"],
        "repository": {
            "id": repo_id,
            "slug": repo_obj.get("slug"),
            "name": repo_obj.get("name"),
            "project_id": repo_obj.get("project_id"),
        },
        "branch": target_branch,
        "previous_head_oid": head_oid,
        "head_oid": final_head,
        "commit_oid": receipts[-1]["commit_oid"] if receipts else None,
        "upserts": upsert_paths,
        "deletes": delete_paths,
        "unchanged": unchanged_paths,
        "changes_count": len(changes),
        "commit_plan": commit_plan,
        "receipts": receipts,
        **inventory_data,
    }


def _check_local_dll_dependencies(
    cfg: RuntimeConfig,
    libraries: Sequence[dict[str, Any]],
) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for lib in libraries:
        fname = str(lib.get("filename") or f"{lib.get('name', '')}.dll")
        optional = bool(lib.get("optional", Path(fname).stem.casefold() == "webapi"))
        expected_sha = lib.get("sha256")
        dll_path = cfg.com_dll_dir / fname
        exists = catalog.com_dll_exists(cfg.com_dll_dir, str(lib.get("name") or fname))
        if not exists or not dll_path.is_file():
            results.append({
                "filename": fname,
                "optional": optional,
                "status": "optional-missing" if optional else "missing",
                "expected_sha256": expected_sha,
                "local_sha256": None,
                "target_path": str(dll_path),
            })
            continue
        actual_sha = sha256_file(dll_path)
        if expected_sha and actual_sha.lower() != str(expected_sha).lower():
            results.append({
                "filename": fname,
                "optional": optional,
                "status": "hash-mismatch",
                "expected_sha256": expected_sha,
                "local_sha256": actual_sha,
                "target_path": str(dll_path),
            })
        else:
            results.append({
                "filename": fname,
                "optional": optional,
                "status": "ok",
                "expected_sha256": expected_sha,
                "local_sha256": actual_sha,
                "target_path": str(dll_path),
            })
    return results


def _load_deps_manifest(
    client: HubClient,
    deps_repo_id: str,
    *,
    ref: str | None = None,
) -> dict[str, dict[str, Any]]:
    blobs = client.walk_tree_blobs(deps_repo_id, ref=ref)
    hit = next((b for b in blobs if b.get("path") == DEPS_MANIFEST_PATH), None)
    if hit is None:
        return {}
    raw = client.get_blob_bytes(deps_repo_id, str(hit["oid"]))
    try:
        parsed = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValidationError(f"依赖仓库 {DEPS_MANIFEST_PATH} 格式非法: {exc}", code="HUB_BAD_DEPS_MANIFEST") from exc
    files = parsed.get("files") if isinstance(parsed, dict) else None
    if not isinstance(files, list):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for item in files:
        if isinstance(item, dict) and item.get("filename"):
            out[str(item["filename"]).casefold()] = item
    return out


def pull_project_from_hub(
    cfg: RuntimeConfig,
    client: HubClient,
    repo_ref: str,
    *,
    project_hub: str | None = None,
    ref: str | None = None,
    as_name: str | None = None,
    overwrite: bool = False,
    with_memos: bool = True,
    with_deps: bool = False,
    deps_repo_ref: str | None = None,
    apply: bool = False,
) -> dict[str, Any]:
    """Fetch a vision project snapshot from Hub, check/sync DLL deps, and import via `share_bundle`."""
    from .domains import project as proj_dom

    repo_obj = client.resolve_repository(repo_ref, project_ref=project_hub)
    repo_id = str(repo_obj["id"])
    effective_ref = ref or f"refs/heads/{repo_obj.get('default_branch') or 'main'}"

    all_blobs = client.walk_tree_blobs(repo_id, ref=effective_ref)
    if not all_blobs:
        raise UsageError(f"仓库 {repo_obj.get('slug') or repo_id} 在 {effective_ref} 下为空")

    blob_by_path = {str(b["path"]): b for b in all_blobs if b.get("path")}
    project_blobs = {p: b for p, b in blob_by_path.items() if p.startswith("project/")}
    if not project_blobs:
        raise ValidationError(
            f"仓库 {repo_obj.get('slug') or repo_id} 不符合视觉工程规范（缺少 project/ 目录）",
            code="HUB_INVALID_VISION_REPO",
        )

    env_manifest: dict[str, Any] = {}
    if ENV_MANIFEST_PATH in blob_by_path:
        raw_env = client.get_blob_bytes(repo_id, str(blob_by_path[ENV_MANIFEST_PATH]["oid"]))
        try:
            parsed_env = json.loads(raw_env.decode("utf-8-sig"))
            if isinstance(parsed_env, dict):
                env_manifest = parsed_env
        except (UnicodeDecodeError, ValueError):
            env_manifest = {}

    workspace_delivery: dict[str, Any] = {}
    if WORKSPACE_DELIVERY_PATH in blob_by_path:
        raw_delivery = client.get_blob_bytes(repo_id, str(blob_by_path[WORKSPACE_DELIVERY_PATH]["oid"]))
        try:
            parsed_delivery = json.loads(raw_delivery.decode("utf-8-sig"))
            if isinstance(parsed_delivery, dict):
                workspace_delivery = parsed_delivery
        except (UnicodeDecodeError, ValueError):
            workspace_delivery = {}
    elif ENV_INVENTORY_PATH in blob_by_path:
        try:
            raw_inventory = client.get_blob_bytes(repo_id, str(blob_by_path[ENV_INVENTORY_PATH]["oid"]))
            parsed_inventory = json.loads(raw_inventory.decode("utf-8-sig"))
            if isinstance(parsed_inventory, dict):
                workspace_delivery = {
                    "schema_version": 1,
                    "delivery_id": _delivery_id_from_inventory(Path("."), parsed_inventory),
                    "env_inventory_path": ENV_INVENTORY_PATH,
                    "acceptance_next_steps": [
                        "workspace verify <target>",
                        "project acceptance <project> --workspace <target>",
                        "project acceptance <project> --workspace <target> --live",
                    ],
                }
        except (OSError, UnicodeDecodeError, ValueError):
            workspace_delivery = {}

    deps_checks = _check_local_dll_dependencies(cfg, env_manifest.get("libraries") or [])
    deps_actions: list[dict[str, Any]] = []
    if with_deps:
        need_deps = [d for d in deps_checks if d["status"] in ("missing", "hash-mismatch") and not d["optional"]]
        if need_deps:
            if not deps_repo_ref:
                raise UsageError("启用 --with-deps 补齐缺失 DLL 时，请指定 --deps-repo 或在 hub auth 中配置默认依赖仓库")
            deps_repo = client.resolve_repository(deps_repo_ref, project_ref=project_hub)
            deps_map = _load_deps_manifest(client, str(deps_repo["id"]))
            for dep in need_deps:
                fname = dep["filename"]
                entry = deps_map.get(fname.casefold())
                if not entry or not entry.get("attachment_id"):
                    deps_actions.append({"filename": fname, "status": "not-found-in-deps-repo", "downloaded": False})
                    continue
                att_id = str(entry["attachment_id"])
                exp_sha = str(dep.get("expected_sha256") or entry.get("sha256") or "") or None
                dest = cfg.com_dll_dir / fname
                if apply:
                    xs.assert_no_holders()
                    raw_dll = client.download_attachment_bytes(att_id, expected_sha256=exp_sha)
                    atomic_write_bytes(dest, raw_dll)
                    deps_actions.append({
                        "filename": fname,
                        "attachment_id": att_id,
                        "sha256": exp_sha,
                        "target_path": str(dest),
                        "status": "downloaded",
                        "downloaded": True,
                    })
                else:
                    deps_actions.append({
                        "filename": fname,
                        "attachment_id": att_id,
                        "sha256": exp_sha,
                        "target_path": str(dest),
                        "status": "planned-download",
                        "downloaded": False,
                    })
            if apply:
                deps_checks = _check_local_dll_dependencies(cfg, env_manifest.get("libraries") or [])

    with tempfile.TemporaryDirectory() as tmp_dir:
        bundle_dir = Path(tmp_dir) / "pulled_bundle"
        bundle_dir.mkdir(parents=True, exist_ok=True)
        for rel_path, entry in sorted(project_blobs.items()):
            inner_rel = rel_path.removeprefix("project/")
            if not inner_rel:
                continue
            dest = (bundle_dir / inner_rel).resolve()
            if bundle_dir.resolve() not in dest.parents:
                raise ValidationError(f"仓库包含越界路径: {rel_path!r}")
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(client.get_blob_bytes(repo_id, str(entry["oid"])))

        if "BRIEF.md" in blob_by_path and not (bundle_dir / "BRIEF.md").exists():
            (bundle_dir / "BRIEF.md").write_bytes(client.get_blob_bytes(repo_id, str(blob_by_path["BRIEF.md"]["oid"])))

        import_res = share_bundle.import_share_bundle(
            cfg,
            str(bundle_dir),
            as_name=as_name,
            overwrite=overwrite,
            with_memos=with_memos,
            apply=apply,
        )

    resources_res: dict[str, Any] | None = None
    if apply:
        res_cmd = proj_dom.project_resources(cfg, import_res["project"])
        resources_res = dict(res_cmd.data)

    return {
        **import_res,
        "repository": {
            "id": repo_id,
            "slug": repo_obj.get("slug"),
            "name": repo_obj.get("name"),
            "ref": effective_ref,
        },
        "env_bindings": env_manifest.get("env_bindings") or [],
        "workspace_delivery": workspace_delivery,
        "acceptance_next_steps": workspace_delivery.get("acceptance_next_steps") or [
            "project validate <project> --strict --with-resources",
            "project acceptance <project> --live",
        ],
        "dependencies": deps_checks,
        "deps_sync_actions": deps_actions,
        "resources": resources_res,
    }


def publish_deps_to_hub(
    client: HubClient,
    dll_paths: Sequence[str | Path],
    *,
    repo_ref: str,
    project_hub: str | None = None,
    branch: str | None = None,
    message: str | None = None,
    apply: bool = False,
) -> dict[str, Any]:
    """Upload custom DLL dependencies as Hub attachments and record them in `deps-manifest.json`."""
    resolved_files: list[Path] = []
    for raw in dll_paths:
        p = Path(raw).resolve()
        if not p.is_file():
            raise UsageError(f"依赖文件不存在: {p}")
        resolved_files.append(p)
    if not resolved_files:
        raise UsageError("请至少提供一个依赖文件")

    repo_obj = client.resolve_repository(repo_ref, project_ref=project_hub)
    repo_id = str(repo_obj["id"])
    default_branch = str(repo_obj.get("default_branch") or "main")
    target_branch = (
        branch if branch and branch.startswith("refs/heads/") else f"refs/heads/{branch or default_branch}"
    )

    head_oid = _resolve_branch_head(client, repo_id, target_branch)
    existing_map = _load_deps_manifest(client, repo_id, ref=head_oid) if head_oid else {}

    planned: list[dict[str, Any]] = []
    for fpath in resolved_files:
        sha = sha256_file(fpath)
        size = fpath.stat().st_size
        prev = existing_map.get(fpath.name.casefold())
        unchanged = bool(prev and str(prev.get("sha256") or "").lower() == sha.lower() and prev.get("attachment_id"))
        planned.append({
            "filename": fpath.name,
            "path": str(fpath),
            "sha256": sha,
            "size": size,
            "action": "skip_unchanged" if unchanged else "upload_attachment",
            "existing_attachment_id": prev.get("attachment_id") if prev else None,
        })

    if not apply:
        return {
            "applied": False,
            "effect_tier": "previewed",
            "persisted_to_hub": False,
            "repository": {"id": repo_id, "slug": repo_obj.get("slug")},
            "branch": target_branch,
            "expected_head_oid": head_oid,
            "items": planned,
        }

    updated_map = dict(existing_map)
    uploaded: list[dict[str, Any]] = []
    for item, fpath in zip(planned, resolved_files):
        if item["action"] == "skip_unchanged":
            uploaded.append(item)
            continue
        att = client.upload_attachment(repo_id, fpath, display_name=fpath.name)
        entry = {
            "filename": fpath.name,
            "sha256": item["sha256"],
            "size": item["size"],
            "attachment_id": att["id"],
            "updated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        }
        updated_map[fpath.name.casefold()] = entry
        uploaded.append({**item, "attachment_id": att["id"], "uploaded": True})

    manifest_obj = {
        "schema_version": 1,
        "updated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "files": sorted(updated_map.values(), key=lambda x: str(x["filename"]).casefold()),
    }
    raw_manifest = (json.dumps(manifest_obj, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    commit_msg = (message or f"update {DEPS_MANIFEST_PATH} ({len(resolved_files)} files)").strip()
    receipts = client.commit_changes(
        repo_id,
        branch=target_branch,
        expected_head_oid=head_oid,
        message=commit_msg,
        changes=[_make_commit_change(DEPS_MANIFEST_PATH, raw_manifest)],
    )
    return {
        "applied": True,
        "effect_tier": "applied_to_hub",
        "persisted_to_hub": True,
        "repository": {"id": repo_id, "slug": repo_obj.get("slug")},
        "branch": target_branch,
        "head_oid": receipts[-1]["head_oid"] if receipts else head_oid,
        "commit_oid": receipts[-1]["commit_oid"] if receipts else None,
        "items": uploaded,
        "manifest_files_count": len(manifest_obj["files"]),
    }


RUNTIME_MANIFEST_PATH = "runtime.manifest.json"
RUNTIME_SCHEMA_VERSION = 2
RUNTIME_PACK_SCHEMA_VERSION = 3
# Hub attachments are capped at 100 MiB. Larger runtime files are split into
# <=64 MiB parts so each attachment stays comfortably below that ceiling.
RUNTIME_CHUNK_BYTES = 64 * 1024 * 1024
# Small runtime files are packed into contiguous blobs of roughly 24 MiB. This
# turns hundreds/thousands of per-file attachment requests into a few dozen
# requests while keeping each pack comfortably below the attachment ceiling.
RUNTIME_PACK_TARGET_BYTES = 24 * 1024 * 1024
RUNTIME_PACK_MAX_ENTRY_BYTES = 16 * 1024 * 1024
RUNTIME_PACK_MAX_FILES = 512
# Avoid changing legacy single/small-file manifests until there are enough
# files (or bytes) to make packing worthwhile.
RUNTIME_PACK_MIN_FILES = 8
RUNTIME_TRANSFER_WORKERS = 6
RUNTIME_PROGRESS_MIN_BYTES = 4 * 1024 * 1024
RUNTIME_PROGRESS_INTERVAL_SECONDS = 1.0

# Runtime asset extensions. These are only accepted inside the selected
# profile paths (minimal) or outside excluded directories (full).
RUNTIME_EXTENSIONS = frozenset({
    ".exe", ".dll", ".pyd", ".py", ".pyc", ".tdk", ".cfg", ".json", ".dat",
    ".map", ".bin", ".xml", ".ui", ".qml", ".ico", ".png",
    # UI template assets needed by a complete runtime environment.
    ".jpg", ".jpeg", ".bmp", ".gif", ".svg", ".ttf", ".otf",
})

# Essential root-level MVP launchers and runtime libraries.
_ROOT_RUNTIME_FILES = frozenset({
    "mvplatform.exe",
    "mvp_console.exe",
    "mvp_qapp.exe",
    "mvp_qapp.dll",
    "qappsimulator.exe",
    "qappsimulator.dll",
    "qappscripttest.exe",
    "qappscripttest.dll",
    "mvp_paratuning.exe",
    "mvp_paratuning.dll",
    "mvpscripttest.exe",
    "mvpscripttest.dll",
    "mvpusermanager.exe",
    "mvpusermanager.dll",
    "mvp_baselib.dll",
    "mvp_imgproclib.dll",
    "webapi.dll",
})
_ROOT_RUNTIME_PREFIXES = (
    "opencv", "onnxruntime", "onnx", "tcc", "libtcc",
    "mvp_baselib", "mvp_imgproclib",
)
# Root DLLs the platform or component DLLs may load at any time (camera SDK
# wrappers, vendor runtimes, PCP, PythonQt, Qt copies, OpenGL fallback...).
# Keep the whole root DLL set except explicit developer/debug helpers so a
# clean machine does not lose an indirect dependency of Com_dll components.
_ROOT_DLL_DENY = frozenset({"vld_x64.dll"})
_ROOT_RUNTIME_EXTS = frozenset({".cfg", ".tdk", ".map", ".bin"})
_ROOT_RUNTIME_XML_FILES = frozenset({
    # Generic camera parameter maps loaded by 通用相机组件 at runtime.
    "hikpara.xml", "dahuapara.xml", "microviewpara.xml", "itek.xml",
})
_ROOT_CONFIG_RULE_PREFIX = "configrule"

# Runtime-only top-level directories. Each is included only when it actually
# exists in the source root; Project/log/Crash and similar names are still
# rejected at any depth.
_MINIMAL_TOP_DIRS = frozenset({
    "com_dll", "com_depend", "tcc", "pylib",
    "uitemplate", "lib", "dlls", "locatorwrap", "pcp",
    "mvp_baselib", "mvp_imgproclib",
    # Qt plugin trees that MVPlatform resolves relative to the executable's
    # directory (not just beside the Qt DLLs). Missing platforms/qwindows.dll
    # makes MVPlatform start without a usable window.
    "platforms", "imageformats", "iconengines", "sqldrivers", "styles",
})
_QT_RUNTIME_PREFIX = ("qt", "qt5.9.9", "5.9.9", "msvc2017_64")
_QT_RUNTIME_SUBDIRS = frozenset({"bin"})
_QT_PLUGIN_DIRS = frozenset({"platforms", "imageformats", "styles", "sqldrivers", "iconengines"})

# Directory names that are never runtime assets. Match is case-insensitive on
# every path component so nested copies inside allowed directories are pruned.
_EXCLUDED_DIR_GROUPS: tuple[tuple[str, frozenset[str]], ...] = (
    ("project_or_backup", frozenset({"project", "backupproject", "backup", "backups"})),
    ("logs_or_crash", frozenset({"log", "logs", "crash", "crashes", "dumps"})),
    ("help_samples_examples", frozenset({"doc", "docs", "help", "sample", "samples", "example", "examples"})),
    ("vcs_or_cache", frozenset({".git", ".svn", ".hg", "__pycache__", "cache", ".cache", "ipch", "node_modules"})),
    ("dev_toolchain", frozenset({"qtcreator", "clang", "llvm", "maintenancetool", "vcredist"})),
)


def _classify_runtime_path(rel_path: str, profile: str) -> tuple[bool, str]:
    """Return ``(included, reason)`` for a POSIX-style relative runtime path."""
    parts = [p for p in str(rel_path).replace("\\", "/").split("/") if p]
    if not parts:
        return False, "invalid_path"
    lower_parts = [p.casefold() for p in parts]
    dirs = lower_parts[:-1]
    name = lower_parts[-1]
    ext = Path(name).suffix

    for reason, names in _EXCLUDED_DIR_GROUPS:
        if any(d in names for d in dirs):
            return False, reason
    # Qt's own dev toolchain (Qt\Qt5.9.9\Tools) and similar directories.
    if lower_parts[0] == "qt" and "tools" in dirs:
        return False, "dev_toolchain"
    if ext in (".pdb", ".ipdb"):
        return False, "debug_symbols"
    if name.startswith("maintenancetool"):
        return False, "dev_toolchain"
    if name.startswith("qtcreator"):
        return False, "dev_toolchain"

    if profile == "full":
        # Root project XML is companion/project data even under the broad scan.
        if not dirs and ext == ".xml" and not name.startswith(_ROOT_CONFIG_RULE_PREFIX):
            return False, "project_companion"
        if ext in RUNTIME_EXTENSIONS:
            return True, "full_scan"
        return False, "extension_not_allowed"

    # ---- minimal profile ----
    if not dirs:
        if name in _ROOT_RUNTIME_FILES:
            return True, "root_launcher"
        if ext == ".dll" and name not in _ROOT_DLL_DENY:
            if any(name.startswith(prefix) for prefix in _ROOT_RUNTIME_PREFIXES):
                return True, "root_runtime_library"
            return True, "root_dll"
        if ext in _ROOT_RUNTIME_EXTS:
            return True, "root_config_or_data"
        if name.startswith(_ROOT_CONFIG_RULE_PREFIX) and ext == ".xml":
            return True, "root_config_rule"
        if name in _ROOT_RUNTIME_XML_FILES:
            return True, "root_runtime_xml"
        if ext == ".xml":
            return False, "project_companion"
        return False, "outside_minimal_profile"

    if dirs[0] in _MINIMAL_TOP_DIRS:
        if ext in RUNTIME_EXTENSIONS:
            return True, "profile_directory"
        return False, "extension_not_allowed"

    if _is_minimal_qt_path(lower_parts):
        if ext in RUNTIME_EXTENSIONS:
            return True, "qt_runtime"
        return False, "extension_not_allowed"

    return False, "outside_minimal_profile"


def _is_minimal_qt_path(lower_parts: Sequence[str]) -> bool:
    """Only ``msvc2017_64\\bin`` and the required plugin subdirectories."""
    if tuple(lower_parts[:4]) != _QT_RUNTIME_PREFIX:
        return False
    rest = lower_parts[4:]
    if not rest:
        return False
    if rest[0] in _QT_RUNTIME_SUBDIRS:
        return True
    return rest[0] == "plugins" and len(rest) >= 3 and rest[1] in _QT_PLUGIN_DIRS


def _directory_prune_reason(parts: Sequence[str], profile: str) -> str | None:
    """Return an exclusion reason when a whole directory subtree can be skipped."""
    if not parts:
        return None
    for reason, names in _EXCLUDED_DIR_GROUPS:
        if any(part in names for part in parts):
            return reason
    if parts[0] == "qt" and "tools" in parts:
        return "dev_toolchain"

    if profile != "minimal":
        return None

    # Minimal only walks the essential runtime subtrees. This keeps a 6 GB
    # bin_win64 scan fast and guarantees project/backup trees are never read.
    if parts[0] != "qt":
        return None if parts[0] in _MINIMAL_TOP_DIRS else "outside_minimal_profile"

    if tuple(parts[:4]) != _QT_RUNTIME_PREFIX:
        if len(parts) < 4 and tuple(parts) == _QT_RUNTIME_PREFIX[: len(parts)]:
            return None  # prefix directory on the way to msvc2017_64
        return "outside_minimal_profile"
    rest = parts[4:]
    if not rest:
        return None
    if rest[0] in _QT_RUNTIME_SUBDIRS:
        return None
    if rest[0] == "plugins":
        if len(rest) == 1 or rest[1] in _QT_PLUGIN_DIRS:
            return None
        return "outside_minimal_profile"
    return "outside_minimal_profile"


def _select_runtime_files(root: Path, profile: str) -> dict[str, Any]:
    """Walk ``root`` once and split files into included/excluded profile sets.

    Excluded directory subtrees are pruned without descending, so a real
    ``bin_win64`` scan does not read project/backup/log/Qt-tools trees. Pruned
    directories are reported by count and reason; individually examined
    excluded files still contribute ``excluded_files/bytes``.
    """
    if profile not in ("minimal", "full"):
        raise UsageError("--profile 必须是 minimal 或 full")

    included: list[dict[str, Any]] = []
    included_reasons: dict[str, dict[str, int]] = {}
    excluded_reasons: dict[str, dict[str, int]] = {}
    included_files = included_bytes = excluded_files = excluded_bytes = 0
    excluded_directories = 0

    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        rel_dir = Path(dirpath).relative_to(root)
        rel_parts = [] if str(rel_dir) == "." else [p.casefold() for p in rel_dir.parts]
        kept: list[str] = []
        for dirname in dirnames:
            child_parts = rel_parts + [dirname.casefold()]
            reason = _directory_prune_reason(child_parts, profile)
            child_path = Path(dirpath) / dirname
            if reason is None and _is_symlink_path(child_path):
                reason = "symlink_or_junction"
            if reason is not None:
                agg = excluded_reasons.setdefault(reason, {"files": 0, "bytes": 0, "directories": 0})
                agg["directories"] += 1
                excluded_directories += 1
                continue
            kept.append(dirname)
        dirnames[:] = kept

        for fname in filenames:
            src = Path(dirpath) / fname
            try:
                st = src.lstat()
            except OSError:
                continue
            rel = fname if str(rel_dir) == "." else (rel_dir / fname).as_posix()
            if stat_module.S_ISLNK(st.st_mode):
                ok, reason = False, "symlink_or_junction"
            else:
                ok, reason = _classify_runtime_path(rel, profile)
            size = int(st.st_size)
            if ok:
                agg = included_reasons.setdefault(reason or "included", {"files": 0, "bytes": 0})
            else:
                agg = excluded_reasons.setdefault(reason or "excluded", {"files": 0, "bytes": 0, "directories": 0})
            agg["files"] += 1
            agg["bytes"] += size
            if ok:
                included.append({"path": rel, "size": size})
                included_files += 1
                included_bytes += size
            else:
                excluded_files += 1
                excluded_bytes += size

    return {
        "profile": profile,
        "files": sorted(included, key=lambda item: item["path"]),
        "included_files": included_files,
        "included_bytes": included_bytes,
        "excluded_files": excluded_files,
        "excluded_bytes": excluded_bytes,
        "excluded_directories": excluded_directories,
        "included_reasons": included_reasons,
        "excluded_reasons": excluded_reasons,
    }


def _is_symlink_path(path: Path) -> bool:
    try:
        st = path.lstat()
    except OSError:
        return False
    if stat_module.S_ISLNK(st.st_mode):
        return True
    attrs = getattr(st, "st_file_attributes", 0)
    reparse = getattr(stat_module, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    if attrs and reparse and attrs & reparse:
        tag = getattr(st, "st_reparse_tag", 0)
        mount = getattr(stat_module, "IO_REPARSE_TAG_MOUNT_POINT", 0)
        symlink = getattr(stat_module, "IO_REPARSE_TAG_SYMLINK", 0)
        return bool(tag and tag in (mount, symlink))
    return False


def _runtime_delivery_id(entries: Sequence[Mapping[str, Any]]) -> str:
    """Stable identity derived only from selected paths, sizes and SHA-256."""
    payload = {
        "kind": "vision-runtime",
        "files": [
            {"path": e["path"], "size": int(e["size"]), "sha256": str(e["sha256"]).lower()}
            for e in sorted(entries, key=lambda item: str(item["path"]))
        ],
    }
    return hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _load_existing_runtime_manifest(
    client: HubClient, repo_id: str, head_oid: str | None
) -> tuple[dict[str, dict[str, Any]], dict[str, Any] | None]:
    if not head_oid:
        return {}, None
    try:
        blobs = client.walk_tree_blobs(repo_id, ref=head_oid)
    except CliError:
        return {}, None
    hit = next((b for b in blobs if b.get("path") == RUNTIME_MANIFEST_PATH), None)
    if hit is None:
        return {}, None
    try:
        parsed = json.loads(client.get_blob_bytes(repo_id, str(hit["oid"])).decode("utf-8-sig"))
    except (CliError, UnicodeDecodeError, ValueError):
        return {}, None
    if not isinstance(parsed, dict):
        return {}, None
    # v1 manifests store attachment ids in ``attachments``; v2 uses ``files``.
    try:
        schema_version = int(parsed.get("schema_version") or 1)
    except (TypeError, ValueError):
        schema_version = 1
    if schema_version >= 2:
        files = parsed.get("files") or parsed.get("attachments")
    else:
        files = parsed.get("attachments") or parsed.get("files")
    result: dict[str, dict[str, Any]] = {}
    for item in files or []:
        if isinstance(item, Mapping) and item.get("path"):
            result[str(item["path"])] = dict(item)
    return result, parsed


def _canonical_runtime_entry(entry: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {
        "path": str(entry["path"]),
        "size": int(entry["size"]),
        "sha256": str(entry["sha256"]).lower(),
    }
    chunks = entry.get("chunks")
    if entry.get("pack_id") is not None and entry.get("pack_offset") is not None:
        out["pack_id"] = str(entry["pack_id"])
        out["pack_offset"] = int(entry["pack_offset"])
    elif isinstance(chunks, list) and chunks:
        out["chunks"] = [
            {
                "index": int(chunk["index"]),
                "offset": int(chunk["offset"]),
                "size": int(chunk["size"]),
                "sha256": str(chunk["sha256"]).lower(),
                "attachment_id": str(chunk["attachment_id"]),
            }
            for chunk in chunks
        ]
    else:
        out["attachment_id"] = str(entry["attachment_id"])
    return out


def _canonical_runtime_packs(packs: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(packs, Mapping):
        return {}
    result: dict[str, dict[str, Any]] = {}
    for pack_id in sorted(str(key) for key in packs):
        meta = packs.get(pack_id)
        if not isinstance(meta, Mapping) or not meta.get("attachment_id"):
            continue
        entry: dict[str, Any] = {
            "attachment_id": str(meta["attachment_id"]),
            "size": int(meta.get("size") or 0),
        }
        if meta.get("sha256"):
            entry["sha256"] = str(meta["sha256"]).lower()
        result[pack_id] = entry
    return result


def _canonical_runtime_manifest(manifest: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(manifest, Mapping):
        return None
    try:
        schema_version = int(manifest.get("schema_version") or 1)
    except (TypeError, ValueError):
        schema_version = 1
    if schema_version >= 2:
        files = manifest.get("files") or manifest.get("attachments")
    else:
        files = manifest.get("attachments") or manifest.get("files")
    if not isinstance(files, list):
        return None
    try:
        canonical_files = [_canonical_runtime_entry(item) for item in files if isinstance(item, Mapping)]
    except (KeyError, TypeError, ValueError):
        return None
    out = {
        "schema_version": manifest.get("schema_version"),
        "kind": manifest.get("kind"),
        "profile": manifest.get("profile"),
        "delivery_id": manifest.get("delivery_id"),
        "files": canonical_files,
    }
    canonical_packs = _canonical_runtime_packs(manifest.get("packs"))
    if canonical_packs:
        out["packs"] = canonical_packs
    return out


def _write_chunk_file(src: Path, offset: int, size: int, dest: Path) -> str:
    """Stream one slice of ``src`` to ``dest`` while hashing it (no full-file load)."""
    digest = hashlib.sha256()
    remaining = int(size)
    with src.open("rb") as fh, dest.open("wb") as out:
        fh.seek(int(offset))
        while remaining > 0:
            block = fh.read(min(1024 * 1024, remaining))
            if not block:
                raise ValidationError(
                    f"运行时文件读取提前结束: {src.name}", code="HUB_RUNTIME_CHUNK_SOURCE_TRUNCATED"
                )
            out.write(block)
            digest.update(block)
            remaining -= len(block)
    return digest.hexdigest()


def _upload_chunked_attachment(
    client: HubClient,
    repo_id: str,
    rel_path: str,
    src: Path,
    *,
    size: int,
    chunk_size: int,
) -> list[dict[str, Any]]:
    chunks: list[dict[str, Any]] = []
    total_chunks = max(1, (size + chunk_size - 1) // chunk_size)
    with tempfile.TemporaryDirectory(prefix="vcli-runtime-chunk-") as tmp_dir:
        tmp_root = Path(tmp_dir)
        index = 0
        offset = 0
        while offset < size:
            part_size = min(chunk_size, size - offset)
            part_path = tmp_root / f"part{index:03d}"
            part_sha = _write_chunk_file(src, offset, part_size, part_path)
            progress = _RuntimeProgress(
                f"runtime upload {rel_path} chunk {index + 1}/{total_chunks}",
                part_size,
            )
            att = _upload_attachment(
                client, repo_id, part_path,
                display_name=f"runtime/{rel_path}.part{index:03d}",
                progress=progress.advance,
            )
            if not getattr(client, "_supports_streaming_transfer", False):
                progress.advance(part_size)
            progress.finish()
            chunks.append({
                "index": index,
                "offset": offset,
                "size": part_size,
                "sha256": part_sha,
                "attachment_id": str(att["id"]),
            })
            offset += part_size
            index += 1
    return chunks


def _runtime_chunk_size_for(size: int) -> int | None:
    """Return the chunk size for an oversized file, or ``None`` when it fits."""
    if size <= MAX_ATTACHMENT_BYTES:
        return None
    if MAX_ATTACHMENT_BYTES < RUNTIME_CHUNK_BYTES:
        raise ValidationError(
            f"Hub 附件上限 {MAX_ATTACHMENT_BYTES} 字节小于分块大小 {RUNTIME_CHUNK_BYTES} 字节，无法安全分块",
            code="HUB_ATTACHMENT_TOO_LARGE",
        )
    return RUNTIME_CHUNK_BYTES


def _plan_runtime_entries(
    root: Path,
    selection: Mapping[str, Any],
    existing: Mapping[str, Mapping[str, Any]],
    existing_packs: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    pack_map = existing_packs if isinstance(existing_packs, Mapping) else {}
    entries: list[dict[str, Any]] = []
    for item in selection["files"]:
        rel = str(item["path"])
        size = int(item["size"])
        src = root / rel
        sha = sha256_file(src)
        chunk_size = _runtime_chunk_size_for(size)
        prev = existing.get(rel)
        prev_size = prev.get("size") if prev else None
        prev_matches = bool(
            prev
            and str(prev.get("sha256") or "").lower() == sha.lower()
            and prev_size is not None
            and int(prev_size) == size
        )
        pack_id = str(prev.get("pack_id")) if prev and prev.get("pack_id") else ""
        pack_meta = pack_map.get(pack_id) if pack_id else None
        if chunk_size is not None:
            reusable = bool(prev_matches and isinstance(prev.get("chunks"), list) and prev.get("chunks"))
            pending = "upload_chunked" if prev is None else "reupload_chunked"
        elif pack_id:
            reusable = bool(
                prev_matches
                and prev.get("pack_offset") is not None
                and isinstance(pack_meta, Mapping)
                and pack_meta.get("attachment_id")
            )
            pending = "upload" if prev is None else "reupload"
        else:
            reusable = bool(prev_matches and prev.get("attachment_id"))
            pending = "upload" if prev is None else "reupload"
        entries.append({
            "path": rel,
            "size": size,
            "sha256": sha,
            "source": src,
            "chunk_size": chunk_size,
            "reusable": reusable,
            "previous": prev,
            "action": "skip_unchanged" if reusable else pending,
        })
    return entries


def _reused_runtime_entry(item: Mapping[str, Any]) -> dict[str, Any]:
    prev = item.get("previous") or {}
    entry: dict[str, Any] = {
        "path": item["path"],
        "size": int(item["size"]),
        "sha256": str(item["sha256"]).lower(),
    }
    chunks = prev.get("chunks")
    if prev.get("pack_id") is not None and prev.get("pack_offset") is not None:
        entry["pack_id"] = str(prev["pack_id"])
        entry["pack_offset"] = int(prev["pack_offset"])
    elif isinstance(chunks, list) and chunks:
        entry["chunks"] = chunks
    else:
        entry["attachment_id"] = str(prev["attachment_id"])
    return entry


def _runtime_file_action(
    item: Mapping[str, Any],
    manifest_entry: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Per-file receipt entry, retaining historical source/attachment fields."""
    action: dict[str, Any] = {
        "path": item["path"],
        "size": int(item["size"]),
        "sha256": str(item["sha256"]).lower(),
        "action": item["action"],
        "chunked": item["chunk_size"] is not None,
        "source": str(item["source"]),
    }
    resolved = manifest_entry
    if resolved is None and item.get("reusable") and item.get("previous"):
        resolved = item["previous"]
    if isinstance(resolved, Mapping):
        chunks = resolved.get("chunks")
        if resolved.get("pack_id") is not None and resolved.get("pack_offset") is not None:
            action["pack_id"] = str(resolved["pack_id"])
            action["pack_offset"] = int(resolved["pack_offset"])
        elif isinstance(chunks, list) and chunks:
            action["chunks"] = chunks
        elif resolved.get("attachment_id"):
            action["attachment_id"] = str(resolved["attachment_id"])
    return action


class _RuntimeProgress:
    """Thread-safe, throttled stderr progress reporter for runtime transfers."""

    def __init__(self, label: str, total_bytes: int, *, enabled: bool | None = None) -> None:
        self.label = label
        self.total = max(0, int(total_bytes))
        self.done = 0
        self._lock = threading.Lock()
        self._stream = sys.stderr
        self._last_emit = 0.0
        self._last_bucket = -1
        self._silent: set[str] = set()
        if enabled is None:
            enabled = self.total >= RUNTIME_PROGRESS_MIN_BYTES
        self.enabled = bool(enabled and self._stream is not None and self.total > 0)

    @staticmethod
    def _mib(value: int) -> str:
        return f"{value / (1024 * 1024):.1f}"

    def advance(self, count: int, *, label: str | None = None, emit: bool = True) -> None:
        if count <= 0:
            return
        with self._lock:
            self.done += int(count)
            if label:
                self.label = label
            if not self.enabled:
                return
            now = time.monotonic()
            bucket = min(20, (self.done * 20) // max(1, self.total))
            if emit and (bucket != self._last_bucket or now - self._last_emit >= RUNTIME_PROGRESS_INTERVAL_SECONDS):
                self._emit_locked(now, bucket)

    def _emit_locked(self, now: float, bucket: int) -> None:
        pct = min(100.0, (100.0 * self.done) / max(1, self.total))
        line = (
            f"hub-runtime {self.label}: {self._mib(self.done)}/{self._mib(self.total)} MiB "
            f"({pct:.0f}%)\n"
        )
        try:
            self._stream.write(line)
            self._stream.flush()
        except (OSError, ValueError):
            pass
        self._last_emit = now
        self._last_bucket = bucket

    def finish(self) -> None:
        if not self.enabled:
            return
        with self._lock:
            if self._last_bucket != 20:
                self._emit_locked(time.monotonic(), 20)


def _clamp_workers(workers: int | None) -> int:
    if workers is None:
        return max(1, min(16, int(RUNTIME_TRANSFER_WORKERS)))
    try:
        value = int(workers)
    except (TypeError, ValueError):
        value = int(RUNTIME_TRANSFER_WORKERS)
    return max(1, min(16, value))


def _upload_attachment(
    client: HubClient,
    repo_id: str,
    path: Path,
    *,
    display_name: str,
    progress: Any = None,
) -> dict[str, Any]:
    if progress is not None and getattr(client, "_supports_streaming_transfer", False):
        return client.upload_attachment(
            repo_id, path, display_name=display_name, progress=progress
        )
    return client.upload_attachment(repo_id, path, display_name=display_name)


def _download_attachment_to_path(
    client: HubClient,
    attachment_id: str,
    dest: Path,
    *,
    expected_sha256: str | None = None,
    progress: Any = None,
) -> int:
    if getattr(client, "_supports_streaming_transfer", False) and hasattr(
        client, "download_attachment_to_file"
    ):
        client.download_attachment_to_file(
            attachment_id, dest, expected_sha256=expected_sha256, progress=progress
        )
        return int(dest.stat().st_size)
    raw = client.download_attachment_bytes(
        attachment_id, expected_sha256=expected_sha256
    )
    atomic_write_bytes(dest, raw)
    if progress is not None and raw:
        progress(len(raw))
    return len(raw)


def _plan_runtime_pack_groups(
    entries: Sequence[Mapping[str, Any]],
) -> list[list[Mapping[str, Any]]]:
    """Group changed small files into deterministic <=target byte pack groups."""
    packable = [
        entry for entry in entries
        if entry.get("chunk_size") is None
        and int(entry.get("size") or 0) <= RUNTIME_PACK_MAX_ENTRY_BYTES
    ]
    packable_bytes = sum(int(entry["size"]) for entry in packable)
    should_pack = (
        len(packable) >= RUNTIME_PACK_MIN_FILES
        or (len(packable) >= 2 and packable_bytes >= RUNTIME_PACK_TARGET_BYTES)
    )
    if not should_pack:
        return []
    groups: list[list[Mapping[str, Any]]] = []
    current: list[Mapping[str, Any]] = []
    current_bytes = 0
    for entry in packable:
        size = int(entry["size"])
        if current and (
            len(current) >= RUNTIME_PACK_MAX_FILES
            or current_bytes + size > RUNTIME_PACK_TARGET_BYTES
        ):
            groups.append(current)
            current = []
            current_bytes = 0
        current.append(entry)
        current_bytes += size
    if current:
        groups.append(current)
    return groups


def _upload_runtime_pack(
    client: HubClient,
    repo_id: str,
    pack_id: str,
    entries: Sequence[Mapping[str, Any]],
    *,
    total_packs: int,
    pack_index: int,
) -> dict[str, Any]:
    offsets: list[int] = []
    offset = 0
    for entry in entries:
        offsets.append(offset)
        offset += int(entry["size"])
    pack_size = offset
    progress = _RuntimeProgress(
        f"runtime upload pack {pack_id} ({pack_index}/{total_packs})", pack_size
    )
    with tempfile.TemporaryDirectory(prefix="vcli-runtime-pack-") as tmp_dir:
        pack_path = Path(tmp_dir) / f"{pack_id}.pack"
        digest = hashlib.sha256()
        with pack_path.open("wb") as out:
            for entry in entries:
                remaining = int(entry["size"])
                with Path(entry["source"]).open("rb") as src:
                    while remaining > 0:
                        block = src.read(min(1024 * 1024, remaining))
                        if not block:
                            raise ValidationError(
                                f"运行时文件读取提前结束: {entry['path']}",
                                code="HUB_RUNTIME_CHUNK_SOURCE_TRUNCATED",
                            )
                        out.write(block)
                        digest.update(block)
                        remaining -= len(block)
        pack_digest = digest.hexdigest()
        att = _upload_attachment(
            client, repo_id, pack_path,
            display_name=f"runtime/packs/{pack_id}.pack",
            progress=progress.advance,
        )
        if not getattr(client, "_supports_streaming_transfer", False):
            progress.advance(pack_size)
        progress.finish()
    manifest_entries: list[dict[str, Any]] = []
    for entry, pack_offset in zip(entries, offsets):
        manifest_entries.append({
            "path": str(entry["path"]),
            "size": int(entry["size"]),
            "sha256": str(entry["sha256"]).lower(),
            "pack_id": pack_id,
            "pack_offset": int(pack_offset),
        })
    return {
        "pack_id": pack_id,
        "meta": {
            "attachment_id": str(att["id"]),
            "size": pack_size,
            "sha256": pack_digest,
        },
        "entries": manifest_entries,
        "size": pack_size,
        "entry_count": len(manifest_entries),
    }


def publish_runtime_to_hub(
    client: HubClient,
    source_root: str | Path,
    *,
    repo_ref: str,
    project_hub: str | None = None,
    branch: str | None = None,
    message: str | None = None,
    profile: str = "minimal",
    apply: bool = False,
    workers: int | None = None,
    repack: bool = False,
) -> dict[str, Any]:
    """Publish a path-aware runtime profile as attachments plus a hash manifest.

    ``minimal`` (default) uploads only the essential MVP runtime; ``full`` keeps
    a broad extension scan but still excludes project/log/crash/backup/dev data.
    Unchanged files are skipped, oversized files are chunked, many small files
    are packed into 16-32 MiB blobs, and a fully unchanged package is an
    idempotent no-op. Set ``repack=True`` to force small files into fresh packs
    (for migrating an older un-packed manifest).
    """
    root = Path(source_root).resolve()
    if not root.is_dir():
        raise UsageError(f"运行时目录不存在: {root}")

    selection = _select_runtime_files(root, profile)
    if not selection["files"]:
        raise UsageError("运行时目录没有符合所选 profile 的可上传文件")

    repo_obj = client.resolve_repository(repo_ref, project_ref=project_hub)
    repo_id = str(repo_obj["id"])
    default_branch = str(repo_obj.get("default_branch") or "main")
    target_branch = branch if branch and branch.startswith("refs/heads/") else f"refs/heads/{branch or default_branch}"
    head_oid = _resolve_branch_head(client, repo_id, target_branch)
    existing, existing_manifest = _load_existing_runtime_manifest(client, repo_id, head_oid)
    existing_packs_raw = existing_manifest.get("packs") if isinstance(existing_manifest, Mapping) else None
    existing_packs = _canonical_runtime_packs(existing_packs_raw)

    entries = _plan_runtime_entries(root, selection, existing, existing_packs)
    if repack:
        for entry in entries:
            if (
                entry.get("chunk_size") is None
                and int(entry.get("size") or 0) <= RUNTIME_PACK_MAX_ENTRY_BYTES
            ):
                entry["reusable"] = False
                entry["action"] = "upload" if entry.get("previous") is None else "reupload"
    delivery_id = _runtime_delivery_id(entries)
    selected_bytes = sum(int(e["size"]) for e in entries)
    reusable = [e for e in entries if e["reusable"]]
    changed_entries = [e for e in entries if not e["reusable"]]
    chunked_files = sum(1 for e in entries if e["chunk_size"] is not None)
    removed_paths = sorted(p for p in existing if p not in {e["path"] for e in entries})
    worker_count = _clamp_workers(workers)
    planned_pack_groups = _plan_runtime_pack_groups(changed_entries)
    planned_pack_paths = {
        str(entry["path"]) for group in planned_pack_groups for entry in group
    }

    profile_summary = {
        "profile": profile,
        "included_files": selection["included_files"],
        "included_bytes": selection["included_bytes"],
        "excluded_files": selection["excluded_files"],
        "excluded_bytes": selection["excluded_bytes"],
        "excluded_directories": selection.get("excluded_directories", 0),
        "included_reasons": selection["included_reasons"],
        "excluded_reasons": selection["excluded_reasons"],
    }
    upload_summary = {
        "selected_files": len(entries),
        "selected_bytes": selected_bytes,
        "skipped_unchanged": len(reusable),
        "skipped_unchanged_bytes": sum(int(e["size"]) for e in reusable),
        "bytes_saved": sum(int(e["size"]) for e in reusable),
        "pending_upload_files": len(changed_entries),
        "pending_upload_bytes": sum(int(e["size"]) for e in changed_entries),
        "uploaded_files": 0,
        "uploaded_bytes": 0,
        "uploaded_chunks": 0,
        "uploaded_packs": 0,
        "packed_files": 0,
        "transfer_requests": 0,
        "chunked_files": chunked_files,
        "chunk_size_bytes": RUNTIME_CHUNK_BYTES,
        "pack_target_bytes": RUNTIME_PACK_TARGET_BYTES,
        "transfer_workers": worker_count,
        "removed_files": len(removed_paths),
        "removed_paths": removed_paths,
    }
    file_actions = [_runtime_file_action(e) for e in entries]
    acceptance = [
        "runtime pull <repo> --target <dir>",
        "runtime hash verification",
        "project acceptance <project> --live",
    ]

    if not apply:
        reused_files: list[dict[str, Any]] = []
        reused_packs: dict[str, dict[str, Any]] = {}
        for item in entries:
            if not item["reusable"]:
                continue
            reused = _reused_runtime_entry(item)
            reused_files.append(_canonical_runtime_entry(reused))
            if reused.get("pack_id"):
                meta = existing_packs.get(str(reused["pack_id"]))
                if meta:
                    reused_packs[str(reused["pack_id"])] = meta
        preview_schema = (
            RUNTIME_PACK_SCHEMA_VERSION
            if (planned_pack_groups or reused_packs)
            else RUNTIME_SCHEMA_VERSION
        )
        new_canonical: dict[str, Any] = {
            "schema_version": preview_schema,
            "kind": "vision-runtime",
            "profile": profile,
            "delivery_id": delivery_id,
            "files": reused_files,
        }
        if reused_packs:
            new_canonical["packs"] = reused_packs
        old_canonical = _canonical_runtime_manifest(existing_manifest)
        changed = bool(changed_entries) or old_canonical != new_canonical
        return {
            "applied": False,
            "effect_tier": "previewed",
            "persisted_to_hub": False,
            "changed": changed,
            "schema_version": preview_schema,
            "profile": profile,
            "delivery_id": delivery_id,
            "repository": {"id": repo_id, "slug": repo_obj.get("slug")},
            "branch": target_branch,
            "expected_head_oid": head_oid,
            "files": file_actions,
            "profile_summary": profile_summary,
            "upload_summary": upload_summary,
            "acceptance_next_steps": acceptance,
        }

    used_pack_ids = set(existing_packs)
    new_pack_ids: set[str] = set()

    def _make_pack_id(group: Sequence[Mapping[str, Any]]) -> str:
        digest = hashlib.sha256()
        for entry in group:
            digest.update(
                f"{entry['path']}\x00{str(entry['sha256']).lower()}\n".encode("utf-8")
            )
        base = f"pack-{digest.hexdigest()[:16]}"
        candidate = base
        suffix = 2
        while candidate in used_pack_ids or candidate in new_pack_ids:
            candidate = f"{base}-{suffix}"
            suffix += 1
        used_pack_ids.add(candidate)
        new_pack_ids.add(candidate)
        return candidate

    pack_jobs: list[tuple[str, list[Mapping[str, Any]], int, int]] = []
    pack_by_path: dict[str, str] = {}
    total_packs = len(planned_pack_groups)
    for index, group in enumerate(planned_pack_groups, start=1):
        pack_id = _make_pack_id(group)
        pack_jobs.append((pack_id, list(group), index, total_packs))
        for entry in group:
            pack_by_path[str(entry["path"])] = pack_id

    jobs: list[tuple[str, Any]] = []
    for pack_id, group, index, count in pack_jobs:
        jobs.append(("pack", (pack_id, group, index, count)))
    for item in changed_entries:
        rel = str(item["path"])
        if rel in pack_by_path:
            continue
        if item["chunk_size"] is not None:
            jobs.append(("chunked", item))
        else:
            jobs.append(("direct", item))

    def _run_job(job: tuple[str, Any]) -> tuple[str, dict[str, Any]]:
        kind, payload = job
        if kind == "pack":
            pack_id, group, index, count = payload
            result = _upload_runtime_pack(
                client, repo_id, pack_id, group,
                total_packs=count, pack_index=index,
            )
            return kind, result
        item = payload
        rel = str(item["path"])
        if kind == "chunked":
            chunks = _upload_chunked_attachment(
                client,
                repo_id,
                rel,
                item["source"],
                size=int(item["size"]),
                chunk_size=int(item["chunk_size"]),
            )
            return kind, {
                "item": item,
                "entry": {
                    "path": rel,
                    "size": int(item["size"]),
                    "sha256": item["sha256"],
                    "chunks": chunks,
                },
                "chunks": len(chunks),
            }
        size = int(item["size"])
        progress = _RuntimeProgress(f"runtime upload {rel}", size)
        att = _upload_attachment(
            client, repo_id, item["source"],
            display_name=f"runtime/{rel}",
            progress=progress.advance,
        )
        if not getattr(client, "_supports_streaming_transfer", False):
            progress.advance(size)
        progress.finish()
        return kind, {
            "item": item,
            "entry": {
                "path": rel,
                "size": size,
                "sha256": item["sha256"],
                "attachment_id": str(att["id"]),
            },
        }

    results: list[tuple[str, dict[str, Any]]] = []
    if len(jobs) > 1 and worker_count > 1:
        with ThreadPoolExecutor(max_workers=min(worker_count, len(jobs))) as pool:
            futures = [pool.submit(_run_job, job) for job in jobs]
            for future in as_completed(futures):
                results.append(future.result())
    else:
        for job in jobs:
            results.append(_run_job(job))

    new_manifest_by_path: dict[str, dict[str, Any]] = {}
    new_packs: dict[str, dict[str, Any]] = {}
    uploaded_chunks = 0
    uploaded_packs = 0
    packed_files = 0
    transfer_requests = 0
    for kind, result in results:
        if kind == "pack":
            pack_id = str(result["pack_id"])
            new_packs[pack_id] = result["meta"]
            uploaded_packs += 1
            packed_files += int(result["entry_count"])
            transfer_requests += 1
            for entry in result["entries"]:
                new_manifest_by_path[str(entry["path"])] = entry
        elif kind == "chunked":
            uploaded_chunks += int(result["chunks"])
            transfer_requests += int(result["chunks"])
            entry = result["entry"]
            new_manifest_by_path[str(entry["path"])] = entry
        else:
            transfer_requests += 1
            entry = result["entry"]
            new_manifest_by_path[str(entry["path"])] = entry

    manifest_files: list[dict[str, Any]] = []
    used_packs: dict[str, dict[str, Any]] = {}
    for item in entries:
        if item["reusable"]:
            reused = _reused_runtime_entry(item)
            manifest_files.append(reused)
            if reused.get("pack_id"):
                meta = existing_packs.get(str(reused["pack_id"]))
                if meta:
                    used_packs[str(reused["pack_id"])] = meta
            continue
        rel = str(item["path"])
        entry = new_manifest_by_path[rel]
        manifest_files.append(entry)
        if rel in pack_by_path:
            used_packs[str(entry["pack_id"])] = new_packs[str(entry["pack_id"])]
        if rel in pack_by_path:
            item["action"] = "uploaded_packed"
        elif item["chunk_size"] is not None:
            item["action"] = "uploaded_chunked"
        else:
            item["action"] = "uploaded"

    uploaded_files = len(changed_entries)
    uploaded_bytes = sum(int(e["size"]) for e in changed_entries)
    schema_version = RUNTIME_PACK_SCHEMA_VERSION if used_packs else RUNTIME_SCHEMA_VERSION
    manifest_obj: dict[str, Any] = {
        "schema_version": schema_version,
        "kind": "vision-runtime",
        "profile": profile,
        "delivery_id": delivery_id,
        "files": [_canonical_runtime_entry(entry) for entry in manifest_files],
    }
    if used_packs:
        manifest_obj["packs"] = {
            pack_id: {
                "attachment_id": meta["attachment_id"],
                "size": int(meta["size"]),
                "sha256": str(meta.get("sha256") or "").lower(),
            }
            for pack_id, meta in sorted(used_packs.items())
        }
    canonical_files = manifest_obj["files"]
    canonical_new = _canonical_runtime_manifest(manifest_obj)
    canonical_old = _canonical_runtime_manifest(existing_manifest)
    upload_summary.update(
        uploaded_files=uploaded_files,
        uploaded_bytes=uploaded_bytes,
        uploaded_chunks=uploaded_chunks,
        uploaded_packs=uploaded_packs,
        packed_files=packed_files,
        transfer_requests=transfer_requests,
    )
    manifest_by_path = {str(entry["path"]): entry for entry in manifest_files}
    file_actions = [
        _runtime_file_action(e, manifest_by_path.get(str(e["path"])))
        for e in entries
    ]

    if canonical_old == canonical_new:
        return {
            "applied": True,
            "effect_tier": "applied_to_hub_noop",
            "persisted_to_hub": False,
            "changed": False,
            "schema_version": schema_version,
            "profile": profile,
            "delivery_id": delivery_id,
            "repository": {"id": repo_id, "slug": repo_obj.get("slug")},
            "branch": target_branch,
            "head_oid": head_oid,
            "commit_oid": None,
            "receipts": [],
            "files": file_actions,
            "profile_summary": profile_summary,
            "upload_summary": upload_summary,
            "acceptance_next_steps": acceptance,
        }

    # Compact serialization keeps large (full-profile) manifests under the Hub
    # 2 MiB commit-request budget while preserving every required field.
    raw = (
        json.dumps(manifest_obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
    ).encode("utf-8")
    receipts = client.commit_changes(
        repo_id,
        branch=target_branch,
        expected_head_oid=head_oid,
        message=message or f"publish runtime {delivery_id[:12]}",
        changes=[_make_commit_change(RUNTIME_MANIFEST_PATH, raw)],
    )
    return {
        "applied": True,
        "effect_tier": "applied_to_hub",
        "persisted_to_hub": True,
        "changed": True,
        "schema_version": schema_version,
        "profile": profile,
        "delivery_id": delivery_id,
        "repository": {"id": repo_id, "slug": repo_obj.get("slug")},
        "branch": target_branch,
        "previous_head_oid": head_oid,
        "head_oid": receipts[-1]["head_oid"] if receipts else head_oid,
        "commit_oid": receipts[-1]["commit_oid"] if receipts else None,
        "files": file_actions,
        "profile_summary": profile_summary,
        "upload_summary": upload_summary,
        "acceptance_next_steps": acceptance,
    }


def _safe_runtime_rel(raw_path: Any) -> str:
    rel = str(raw_path or "").replace("\\", "/")
    if (
        not rel
        or "\x00" in rel
        or rel.startswith("/")
        or re.match(r"^[A-Za-z]:", rel)
        or ".." in rel.split("/")
    ):
        raise ValidationError(f"非法运行时相对路径: {raw_path!r}", code="HUB_UNSAFE_RUNTIME_PATH")
    parts = rel.split("/")
    if any(part in ("", ".") or ":" in part for part in parts):
        raise ValidationError(f"非法运行时相对路径: {raw_path!r}", code="HUB_UNSAFE_RUNTIME_PATH")
    return "/".join(parts)


def _ordered_runtime_chunks(rel: str, item: Mapping[str, Any]) -> list[dict[str, Any]]:
    chunks = item.get("chunks")
    if not isinstance(chunks, list) or not chunks:
        raise ValidationError(f"运行时分块清单为空: {rel}", code="HUB_RUNTIME_CHUNKS_EMPTY")
    parsed: list[dict[str, Any]] = []
    seen: set[int] = set()
    for chunk in chunks:
        if not isinstance(chunk, Mapping):
            raise ValidationError(f"运行时分块条目格式非法: {rel}", code="HUB_BAD_RUNTIME_MANIFEST")
        index = chunk.get("index")
        offset = chunk.get("offset")
        size = chunk.get("size")
        if isinstance(index, bool) or not isinstance(index, int) or index < 0:
            raise ValidationError(f"运行时分块序号非法: {rel}", code="HUB_UNSAFE_RUNTIME_CHUNK")
        if index in seen:
            raise ValidationError(f"运行时分块序号重复: {rel} #{index}", code="HUB_RUNTIME_CHUNK_DUPLICATE")
        seen.add(index)
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise ValidationError(f"运行时分块偏移非法: {rel} #{index}", code="HUB_UNSAFE_RUNTIME_CHUNK")
        if isinstance(size, bool) or not isinstance(size, int) or size <= 0:
            raise ValidationError(f"运行时分块大小非法: {rel} #{index}", code="HUB_UNSAFE_RUNTIME_CHUNK")
        if not chunk.get("attachment_id"):
            raise ValidationError(f"运行时分块缺少附件: {rel} #{index}", code="HUB_RUNTIME_ATTACHMENT_MISSING")
        parsed.append({
            "index": index,
            "offset": offset,
            "size": size,
            "sha256": str(chunk.get("sha256") or ""),
            "attachment_id": str(chunk["attachment_id"]),
        })
    parsed.sort(key=lambda chunk: chunk["index"])
    running = 0
    for position, chunk in enumerate(parsed):
        if chunk["index"] != position:
            raise ValidationError(f"运行时分块序号不连续: {rel}", code="HUB_UNSAFE_RUNTIME_CHUNK")
        if chunk["offset"] != running:
            raise ValidationError(f"运行时分块偏移不连续: {rel} #{chunk['index']}", code="HUB_UNSAFE_RUNTIME_CHUNK")
        running += chunk["size"]
    expected_size = item.get("size")
    if expected_size is None or running != int(expected_size):
        raise ValidationError(f"运行时分块总大小与清单不一致: {rel}", code="HUB_RUNTIME_CHUNK_SIZE_MISMATCH")
    return parsed


def _materialize_runtime_chunks(
    client: HubClient,
    dest: Path,
    item: Mapping[str, Any],
    rel: str,
    *,
    input_progress: _RuntimeProgress | None = None,
) -> None:
    chunks = _ordered_runtime_chunks(rel, item)
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dest.name}.", suffix=".part", dir=str(dest.parent))
    os.close(fd)
    tmp_path: Path | None = Path(tmp_name)
    digest = hashlib.sha256()
    total = 0
    try:
        with tempfile.TemporaryDirectory(prefix="vcli-runtime-chunk-") as tmp_dir:
            part_root = Path(tmp_dir)
            part_paths: list[Path] = []
            total_chunks = len(chunks)
            for position, chunk in enumerate(chunks):
                part_path = part_root / f"part{position:03d}"
                chunk_tracker = _RuntimeProgress(
                    f"runtime pull {rel} chunk {position + 1}/{total_chunks}",
                    int(chunk["size"]),
                )

                def on_bytes(amount: int, chunk_progress: _RuntimeProgress = chunk_tracker,
                             overall: _RuntimeProgress | None = input_progress) -> None:
                    chunk_progress.advance(amount)
                    if overall is not None:
                        overall.advance(amount, emit=False)

                downloaded = _download_attachment_to_path(
                    client,
                    chunk["attachment_id"],
                    part_path,
                    expected_sha256=chunk["sha256"] or None,
                    progress=on_bytes,
                )
                chunk_tracker.finish()
                if downloaded != chunk["size"]:
                    raise ValidationError(
                        f"运行时分块 {rel} #{chunk['index']} 大小不一致",
                        code="HUB_RUNTIME_CHUNK_SIZE_MISMATCH",
                    )
                part_paths.append(part_path)
            with tmp_path.open("wb") as out:
                for part_path in part_paths:
                    with part_path.open("rb") as source:
                        while True:
                            block = source.read(1024 * 1024)
                            if not block:
                                break
                            out.write(block)
                            digest.update(block)
                            total += len(block)
        expected_size = item.get("size")
        if expected_size is None or total != int(expected_size):
            raise ValidationError(f"运行时文件大小与清单不一致: {rel}", code="HUB_RUNTIME_CHUNK_SIZE_MISMATCH")
        expected = str(item.get("sha256") or "").lower()
        actual = digest.hexdigest()
        if expected and actual != expected:
            raise ValidationError(
                f"运行时文件 SHA-256 校验失败: {rel} (预期 {expected}, 实际 {actual})",
                code="HUB_CHECKSUM_MISMATCH",
            )
        os.replace(tmp_path, dest)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _local_runtime_matches(dest: Path, item: Mapping[str, Any]) -> bool:
    try:
        if not dest.is_file() or dest.is_symlink():
            return False
        expected_size = item.get("size")
        expected_sha = str(item.get("sha256") or "").lower()
        if expected_size is None or not expected_sha:
            return False
        if dest.stat().st_size != int(expected_size):
            return False
        return sha256_file(dest).lower() == expected_sha
    except (OSError, TypeError, ValueError):
        return False


def _materialize_runtime_pack(
    client: HubClient,
    target: Path,
    pack_id: str,
    meta: Mapping[str, Any],
    entries: Sequence[tuple[Mapping[str, Any], str]],
    *,
    progress: _RuntimeProgress | None = None,
) -> None:
    attachment_id = str(meta.get("attachment_id") or "")
    if not attachment_id:
        raise ValidationError(
            f"运行时 pack 缺少附件: {pack_id}", code="HUB_RUNTIME_PACK_MISSING"
        )
    try:
        pack_size = int(meta.get("size"))
    except (TypeError, ValueError):
        pack_size = -1
    if pack_size < 0:
        raise ValidationError(
            f"运行时 pack 大小非法: {pack_id}", code="HUB_RUNTIME_PACK_SIZE_MISMATCH"
        )
    pack_sha = str(meta.get("sha256") or "").lower()
    with tempfile.TemporaryDirectory(prefix="vcli-runtime-pack-") as tmp_dir:
        pack_path = Path(tmp_dir) / f"{pack_id}.pack"

        def on_bytes(amount: int) -> None:
            if progress is not None:
                progress.advance(amount, label=f"runtime pull pack {pack_id}")

        downloaded = _download_attachment_to_path(
            client,
            attachment_id,
            pack_path,
            expected_sha256=pack_sha or None,
            progress=on_bytes,
        )
        if downloaded != pack_size:
            raise ValidationError(
                f"运行时 pack 大小与清单不一致: {pack_id} (预期 {pack_size}, 实际 {downloaded})",
                code="HUB_RUNTIME_PACK_SIZE_MISMATCH",
            )
        with pack_path.open("rb") as source:
            for item, rel in entries:
                try:
                    offset = int(item.get("pack_offset"))
                    size = int(item.get("size") or 0)
                except (TypeError, ValueError) as exc:
                    raise ValidationError(
                        f"运行时 pack 条目偏移非法: {rel}", code="HUB_BAD_RUNTIME_MANIFEST"
                    ) from exc
                if offset < 0 or size < 0 or offset + size > pack_size:
                    raise ValidationError(
                        f"运行时 pack 条目越界: {rel}", code="HUB_UNSAFE_RUNTIME_CHUNK"
                    )
                source.seek(offset)
                data = source.read(size)
                if len(data) != size:
                    raise ValidationError(
                        f"运行时 pack 条目读取不完整: {rel}",
                        code="HUB_RUNTIME_PACK_SIZE_MISMATCH",
                    )
                expected = str(item.get("sha256") or "").lower()
                actual = hashlib.sha256(data).hexdigest()
                if expected and actual != expected:
                    raise ValidationError(
                        f"运行时文件 SHA-256 校验失败: {rel} (预期 {expected}, 实际 {actual})",
                        code="HUB_CHECKSUM_MISMATCH",
                    )
                dest = target / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                atomic_write_bytes(dest, data)


def _materialize_runtime_attachment(
    client: HubClient,
    target: Path,
    item: Mapping[str, Any],
    rel: str,
    *,
    progress: _RuntimeProgress | None = None,
) -> None:
    attachment_id = str(item.get("attachment_id") or "")
    if not attachment_id:
        raise ValidationError(f"运行时清单缺少附件: {rel}", code="HUB_RUNTIME_ATTACHMENT_MISSING")
    dest = target / rel
    dest.parent.mkdir(parents=True, exist_ok=True)

    def on_bytes(amount: int) -> None:
        if progress is not None:
            progress.advance(amount, label=f"runtime/{rel}")

    downloaded = _download_attachment_to_path(
        client,
        attachment_id,
        dest,
        expected_sha256=str(item.get("sha256") or "") or None,
        progress=on_bytes,
    )
    expected_size = item.get("size")
    if expected_size is not None and downloaded != int(expected_size):
        raise ValidationError(
            f"运行时文件大小与清单不一致: {rel}", code="HUB_RUNTIME_CHUNK_SIZE_MISMATCH"
        )


def pull_runtime_from_hub(
    client: HubClient,
    repo_ref: str,
    *,
    target_dir: str | Path,
    project_hub: str | None = None,
    ref: str | None = None,
    apply: bool = False,
    workers: int | None = None,
) -> dict[str, Any]:
    """Preview or materialize a runtime package (v1/v2/v3 manifest) into an isolated target."""
    repo_obj = client.resolve_repository(repo_ref, project_ref=project_hub)
    repo_id = str(repo_obj["id"])
    blobs = client.walk_tree_blobs(repo_id, ref=ref)
    hit = next((b for b in blobs if b.get("path") == RUNTIME_MANIFEST_PATH), None)
    if hit is None:
        raise UsageError("Hub 仓库中未找到 runtime.manifest.json")
    parsed = json.loads(client.get_blob_bytes(repo_id, str(hit["oid"])).decode("utf-8-sig"))
    if not isinstance(parsed, dict):
        raise ValidationError("runtime.manifest.json 格式非法", code="HUB_BAD_RUNTIME_MANIFEST")
    try:
        schema_version = int(parsed.get("schema_version") or 1)
    except (TypeError, ValueError):
        schema_version = 1
    files = parsed.get("files") if schema_version >= 2 else (parsed.get("attachments") or parsed.get("files"))
    if not isinstance(files, list) or not parsed.get("delivery_id"):
        raise ValidationError("runtime.manifest.json 格式非法", code="HUB_BAD_RUNTIME_MANIFEST")
    packs_raw = parsed.get("packs")
    packs: dict[str, Mapping[str, Any]] = {}
    if isinstance(packs_raw, Mapping):
        for pack_id, meta in packs_raw.items():
            if isinstance(meta, Mapping):
                packs[str(pack_id)] = meta
    target = Path(target_dir).resolve()
    protected = Path(os.path.abspath("D:/vision_work/bin_win64")).resolve()
    if target == protected or protected in target.parents:
        raise ValidationError("运行时目标禁止指向受保护 bin_win64", code="WORKSPACE_PROTECTED_ROOT")

    worker_count = _clamp_workers(workers)
    planned: list[dict[str, Any]] = []
    actions: list[dict[str, Any]] = []
    skipped_bytes = 0
    pending_bytes = 0
    packed_files = 0
    for item in files:
        if not isinstance(item, Mapping):
            raise ValidationError("runtime.manifest.json 格式非法", code="HUB_BAD_RUNTIME_MANIFEST")
        rel = _safe_runtime_rel(item.get("path"))
        chunks = item.get("chunks")
        pack_id = str(item.get("pack_id") or "") if item.get("pack_id") is not None else ""
        if isinstance(chunks, list) and chunks:
            kind = "chunks"
            ordered_chunks = _ordered_runtime_chunks(rel, item)
        elif pack_id:
            if pack_id not in packs:
                raise ValidationError(
                    f"运行时清单引用未知 pack: {pack_id}", code="HUB_RUNTIME_PACK_MISSING"
                )
            meta = packs[pack_id]
            if not meta.get("attachment_id"):
                raise ValidationError(
                    f"运行时 pack 缺少附件: {pack_id}", code="HUB_RUNTIME_PACK_MISSING"
                )
            try:
                offset = int(item.get("pack_offset"))
                size = int(item.get("size") or 0)
                pack_size = int(meta.get("size") or 0)
            except (TypeError, ValueError) as exc:
                raise ValidationError(
                    f"运行时 pack 条目偏移非法: {rel}", code="HUB_BAD_RUNTIME_MANIFEST"
                ) from exc
            if offset < 0 or size < 0 or offset + size > pack_size:
                raise ValidationError(
                    f"运行时 pack 条目越界: {rel}", code="HUB_UNSAFE_RUNTIME_CHUNK"
                )
            kind = "pack"
            ordered_chunks = []
            packed_files += 1
        else:
            kind = "direct"
            ordered_chunks = []
            if not item.get("attachment_id"):
                raise ValidationError(f"运行时清单缺少附件: {rel}", code="HUB_RUNTIME_ATTACHMENT_MISSING")
        dest = target / rel
        skip = _local_runtime_matches(dest, item)
        size = int(item.get("size") or 0)
        if skip:
            skipped_bytes += size
        else:
            pending_bytes += size
        action = {
            "path": rel,
            "size": item.get("size"),
            "sha256": item.get("sha256"),
            "action": "skip_unchanged" if skip else "materialize",
            "chunked": kind == "chunks",
            "chunks_count": len(ordered_chunks) if kind == "chunks" else 0,
            "packed": kind == "pack",
        }
        if pack_id:
            action["pack_id"] = pack_id
        actions.append(action)
        planned.append({
            "item": item, "rel": rel, "kind": kind, "skip": skip,
            "pack_id": pack_id,
        })

    pending = [entry for entry in planned if not entry["skip"]]
    needed_pack_ids = sorted({str(entry["pack_id"]) for entry in pending if entry["kind"] == "pack"})
    total_transfer_bytes = 0
    for entry in pending:
        if entry["kind"] == "pack":
            if entry["pack_id"] in needed_pack_ids:
                meta = packs[entry["pack_id"]]
                total_transfer_bytes += int(meta.get("size") or 0)
                needed_pack_ids.remove(entry["pack_id"])
        else:
            total_transfer_bytes += int(entry["item"].get("size") or 0)
    needed_pack_ids = sorted({str(entry["pack_id"]) for entry in pending if entry["kind"] == "pack"})
    download_summary = {
        "selected_files": len(planned),
        "selected_bytes": sum(int(entry["item"].get("size") or 0) for entry in planned),
        "skipped_unchanged": sum(1 for entry in planned if entry["skip"]),
        "skipped_unchanged_bytes": skipped_bytes,
        "pending_files": len(pending),
        "pending_bytes": pending_bytes,
        "downloaded_files": 0,
        "downloaded_bytes": 0,
        "downloaded_packs": 0,
        "transfer_requests": 0,
        "packed_files": packed_files,
        "transfer_workers": worker_count,
    }
    result = {
        "applied": False,
        "effect_tier": "previewed",
        "persisted_to_disk": False,
        "schema_version": schema_version,
        "delivery_id": parsed["delivery_id"],
        "profile": parsed.get("profile"),
        "target_dir": str(target),
        "files": actions,
        "download_summary": download_summary,
        "acceptance_next_steps": ["workspace verify <target>", "project acceptance <project> --workspace <target>"],
    }
    if not apply:
        return result
    xs.assert_no_holders()
    target.mkdir(parents=True, exist_ok=True)

    tasks: list[tuple[str, Any]] = []
    pack_entries: dict[str, list[tuple[Mapping[str, Any], str]]] = {}
    for entry in pending:
        if entry["kind"] == "pack":
            pack_entries.setdefault(str(entry["pack_id"]), []).append((entry["item"], entry["rel"]))
    for pack_id in sorted(pack_entries):
        tasks.append(("pack", (pack_id, packs[pack_id], pack_entries[pack_id])))
    for entry in pending:
        if entry["kind"] == "chunks":
            tasks.append(("chunks", entry))
        elif entry["kind"] == "direct":
            tasks.append(("direct", entry))

    tracker = _RuntimeProgress("runtime pull", total_transfer_bytes)

    def _run_download(task: tuple[str, Any]) -> tuple[str, str]:
        kind, payload = task
        if kind == "pack":
            pack_id, meta, entries = payload
            _materialize_runtime_pack(client, target, pack_id, meta, entries, progress=tracker)
            return kind, pack_id
        entry = payload
        if kind == "chunks":
            rel = entry["rel"]
            _materialize_runtime_chunks(
                client, target / rel, entry["item"], rel, input_progress=tracker
            )
            return kind, rel
        rel = entry["rel"]
        _materialize_runtime_attachment(client, target, entry["item"], rel, progress=tracker)
        return kind, rel

    completed: list[tuple[str, str]] = []
    try:
        if len(tasks) > 1 and worker_count > 1:
            with ThreadPoolExecutor(max_workers=min(worker_count, len(tasks))) as pool:
                futures = [pool.submit(_run_download, task) for task in tasks]
                for future in as_completed(futures):
                    completed.append(future.result())
        else:
            for task in tasks:
                completed.append(_run_download(task))
    finally:
        tracker.finish()

    downloaded_packs = 0
    transfer_requests = 0
    for kind, _ in completed:
        if kind == "pack":
            downloaded_packs += 1
            transfer_requests += 1
        elif kind == "chunks":
            transfer_requests += 1
        else:
            transfer_requests += 1
    download_summary.update(
        downloaded_files=len(pending),
        downloaded_bytes=pending_bytes,
        downloaded_packs=downloaded_packs,
        transfer_requests=transfer_requests,
    )
    result.update(applied=True, effect_tier="applied_to_disk", persisted_to_disk=True)
    return result


def sync_deps_from_hub(
    cfg: RuntimeConfig,
    client: HubClient,
    *,
    repo_ref: str,
    project: str | None = None,
    project_hub: str | None = None,
    ref: str | None = None,
    apply: bool = False,
) -> dict[str, Any]:
    """Check missing `Com_dll` files for a local project (or full deps manifest) and download from Hub."""
    repo_obj = client.resolve_repository(repo_ref, project_ref=project_hub)
    repo_id = str(repo_obj["id"])
    deps_map = _load_deps_manifest(client, repo_id, ref=ref)
    if not deps_map:
        raise UsageError(f"依赖仓库 {repo_obj.get('slug') or repo_id} 中未找到 {DEPS_MANIFEST_PATH} 或清单为空")

    if project:
        proj_path = cfg.resolve_project_file(project)
        text = xs.read_text(proj_path)
        comps = xs.top_component_map(text)
        mgr = comps.get("组件管理器", "")
        libs = xs.get_list(mgr, "已使用的库文件") if mgr else []
        targets = []
        for lib in libs:
            fname = lib if lib.lower().endswith(".dll") else f"{lib}.dll"
            targets.append({
                "name": lib,
                "filename": fname,
                "optional": Path(fname).stem.casefold() == "webapi",
                "sha256": (deps_map.get(fname.casefold()) or {}).get("sha256"),
            })
    else:
        targets = [
            {
                "name": Path(str(v["filename"])).stem,
                "filename": v["filename"],
                "optional": False,
                "sha256": v.get("sha256"),
            }
            for v in deps_map.values()
        ]

    checks = _check_local_dll_dependencies(cfg, targets)
    actions: list[dict[str, Any]] = []
    if apply:
        xs.assert_no_holders()

    for chk in checks:
        if chk["status"] == "ok":
            continue
        fname = chk["filename"]
        entry = deps_map.get(fname.casefold())
        if not entry or not entry.get("attachment_id"):
            actions.append({"filename": fname, "status": "missing-in-deps-repo", "downloaded": False})
            continue
        att_id = str(entry["attachment_id"])
        exp_sha = str(entry.get("sha256") or "") or None
        dest = cfg.com_dll_dir / fname
        if apply:
            raw_dll = client.download_attachment_bytes(att_id, expected_sha256=exp_sha)
            atomic_write_bytes(dest, raw_dll)
            actions.append({
                "filename": fname,
                "attachment_id": att_id,
                "sha256": exp_sha,
                "target_path": str(dest),
                "status": "downloaded",
                "downloaded": True,
            })
        else:
            actions.append({
                "filename": fname,
                "attachment_id": att_id,
                "sha256": exp_sha,
                "target_path": str(dest),
                "status": "planned-download",
                "downloaded": False,
            })

    return {
        "applied": bool(apply),
        "effect_tier": "applied_to_disk" if apply else "previewed",
        "persisted_to_disk": bool(apply),
        "project": project,
        "com_dll_dir": str(cfg.com_dll_dir),
        "repository": {"id": repo_id, "slug": repo_obj.get("slug")},
        "checks": checks,
        "actions": actions,
    }


def collect_field_diagnose_report(
    cfg: RuntimeConfig,
    project: str,
    *,
    out_dir: str | Path,
    live: bool = False,
    with_collage: bool = True,
    with_baseline: bool = True,
) -> dict[str, Any]:
    """Run local `diagnose`, collect buffer NG collage & optional baseline into `out_dir` for Hub artifact upload."""
    from .domains import buffer as buf_dom
    from .domains import diagnose as diag_dom

    dest_dir = Path(out_dir).resolve()
    dest_dir.mkdir(parents=True, exist_ok=True)

    diag_res = diag_dom.diagnose_project(cfg, project, live=live, compact=True)
    buf_summary = buf_dom.buffer_list(cfg, project, limit=20).data

    collage_info: dict[str, Any] | None = None
    if with_collage:
        ng_recs = buf_dom.buffer_list(cfg, project, status="ng", limit=9).data
        if ng_recs.get("records"):
            collage_path = dest_dir / "ng_collage.png"
            try:
                collage_info = buf_dom.buffer_collage(
                    cfg,
                    project,
                    status="ng",
                    limit=9,
                    cols=3,
                    out=str(collage_path),
                ).data
            except Exception as exc:
                collage_info = {"error": str(exc)}

    baseline_info: dict[str, Any] | None = None
    if with_baseline:
        try:
            from . import baseline_store as bstore

            if bstore.baseline_file_path(cfg, project).is_file():
                baseline_info = buf_dom.buffer_baseline_run(cfg, project, mode="auto").data
        except Exception as exc:
            baseline_info = {"error": str(exc)}

    report_payload = {
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "project": project,
        "diagnose": diag_res.data,
        "diagnose_ok": diag_res.returncode == 0,
        "buffer_summary": {
            "total_records": buf_summary.get("total_records", 0),
            "ng_count": buf_summary.get("ng_count", 0),
            "ok_count": buf_summary.get("ok_count", 0),
            "pinned_count": buf_summary.get("pinned_count", 0),
        },
        "collage": collage_info,
        "baseline": baseline_info,
    }
    report_path = dest_dir / "diagnose_report.json"
    atomic_write_bytes(
        report_path,
        (json.dumps(report_payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
    )
    return {
        "project": project,
        "out_dir": str(dest_dir),
        "report_path": str(report_path),
        "diagnose_ok": diag_res.returncode == 0,
        "buffer_count": buf_summary.get("total_records", 0),
        "collage_path": collage_info.get("path") if isinstance(collage_info, dict) else None,
        "baseline_ok": baseline_info.get("ok") if isinstance(baseline_info, dict) else None,
    }


def execute_field_deploy(
    cfg: RuntimeConfig,
    *,
    bundle_dir: str | Path = "project",
    as_name: str | None = None,
    out_dir: str | Path = "deploy_report",
    overwrite: bool = True,
    with_deps: bool = True,
    apply: bool = False,
) -> dict[str, Any]:
    """Import a workspace share bundle on a field machine, sync deps if configured, validate, and emit report."""
    from .domains import project as proj_dom
    from .hub_client import HubClient, load_hub_settings

    bpath = Path(bundle_dir).resolve()
    manifest_p = bpath / "share_manifest.json"
    if not manifest_p.is_file():
        raise UsageError(f"部署目录缺少 share_manifest.json: {bpath}")
    manifest = json.loads(manifest_p.read_text(encoding="utf-8-sig"))
    target_project = (as_name or str(manifest.get("project") or "")).strip()
    if not target_project:
        raise UsageError("无法从 share_manifest.json 解析工程名称，请传 --as")

    deps_sync_res: dict[str, Any] | None = None
    settings = load_hub_settings(cfg)
    if with_deps and settings.server_url and settings.token and settings.deps_repo_id:
        env_p = bpath.parent / ENV_MANIFEST_PATH
        libs: list[dict[str, Any]] = []
        if env_p.is_file():
            try:
                libs = list(json.loads(env_p.read_text(encoding="utf-8-sig")).get("libraries") or [])
            except Exception:
                libs = []
        checks = _check_local_dll_dependencies(cfg, libs)
        if any(c["status"] in ("missing", "hash-mismatch") and not c["optional"] for c in checks):
            client = HubClient.from_config(cfg)
            deps_repo = client.resolve_repository(settings.deps_repo_id)
            deps_map = _load_deps_manifest(client, str(deps_repo["id"]))
            actions: list[dict[str, Any]] = []
            for dep in checks:
                if dep["status"] not in ("missing", "hash-mismatch") or dep["optional"]:
                    continue
                fname = dep["filename"]
                entry = deps_map.get(fname.casefold())
                if not entry or not entry.get("attachment_id"):
                    actions.append({"filename": fname, "status": "not-found-in-deps-repo", "downloaded": False})
                    continue
                exp_sha = str(dep.get("expected_sha256") or entry.get("sha256") or "") or None
                dest = cfg.com_dll_dir / fname
                if apply:
                    xs.assert_no_holders()
                    raw_dll = client.download_attachment_bytes(str(entry["attachment_id"]), expected_sha256=exp_sha)
                    atomic_write_bytes(dest, raw_dll)
                    actions.append({"filename": fname, "status": "downloaded", "downloaded": True})
                else:
                    actions.append({"filename": fname, "status": "planned-download", "downloaded": False})
            deps_sync_res = {"actions": actions}

    if not (bpath / "BRIEF.md").is_file() and (bpath.parent / "BRIEF.md").is_file():
        with tempfile.TemporaryDirectory() as tmp_dir:
            staged = Path(tmp_dir) / "bundle"
            shutil.copytree(bpath, staged, dirs_exist_ok=True)
            shutil.copy2(bpath.parent / "BRIEF.md", staged / "BRIEF.md")
            import_res = share_bundle.import_share_bundle(
                cfg,
                str(staged),
                as_name=target_project,
                overwrite=overwrite,
                with_memos=True,
                apply=apply,
            )
    else:
        import_res = share_bundle.import_share_bundle(
            cfg,
            str(bpath),
            as_name=target_project,
            overwrite=overwrite,
            with_memos=True,
            apply=apply,
        )
    if not apply:
        return {
            **import_res,
            "deps_sync": deps_sync_res,
            "out_dir": str(Path(out_dir).resolve()),
        }

    val_res = proj_dom.project_validate(cfg, target_project, strict=True, with_resources=True)
    diag_summary = collect_field_diagnose_report(cfg, target_project, out_dir=out_dir, live=False, with_collage=True)
    deploy_payload = {
        "deployed_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "project": target_project,
        "import": import_res,
        "deps_sync": deps_sync_res,
        "validation": val_res.data,
        "diagnose": diag_summary,
    }
    out_path = Path(out_dir).resolve() / "deploy_report.json"
    atomic_write_bytes(
        out_path,
        (json.dumps(deploy_payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
    )
    return {
        **import_res,
        "deps_sync": deps_sync_res,
        "validation_ok": val_res.data.get("ok"),
        "resources_ready": val_res.data.get("resources_ready"),
        "deploy_report_path": str(out_path),
        "diagnose": diag_summary,
    }


def launch_and_track_job(
    client: HubClient,
    repo_ref: str,
    *,
    project_hub: str | None = None,
    ref: str | None = None,
    commit_oid: str | None = None,
    pipeline_path: str = PIPELINE_PATH,
    wait: bool = False,
    poll_interval: float = 1.0,
    timeout_seconds: float = 300.0,
    download_dir: str | Path | None = None,
    apply: bool = False,
) -> dict[str, Any]:
    """Resolve commit OID and preview or create a Hub Job (optionally waiting & fetching logs/artifacts)."""
    repo_obj = client.resolve_repository(repo_ref, project_ref=project_hub)
    repo_id = str(repo_obj["id"])
    target_ref = ref or f"refs/heads/{repo_obj.get('default_branch') or 'main'}"

    if commit_oid:
        resolved_oid = str(commit_oid).strip().lower()
    else:
        resolved_oid = _resolve_branch_head(client, repo_id, target_ref)
        if not resolved_oid:
            raise UsageError(f"仓库 {repo_obj.get('slug') or repo_id} 找不到引用 {target_ref}")

    if not apply:
        return {
            "applied": False,
            "effect_tier": "previewed",
            "persisted_to_hub": False,
            "repository": {"id": repo_id, "slug": repo_obj.get("slug"), "name": repo_obj.get("name")},
            "ref": target_ref,
            "commit_oid": resolved_oid,
            "pipeline_path": pipeline_path,
        }

    job = client.create_job(repo_id, commit_oid=resolved_oid, pipeline_path=pipeline_path)
    if not wait:
        return {
            "applied": True,
            "effect_tier": "applied_to_hub",
            "persisted_to_hub": True,
            "repository": {"id": repo_id, "slug": repo_obj.get("slug"), "name": repo_obj.get("name")},
            "job": job,
        }

    tracked = wait_for_job(
        client,
        str(job["id"]),
        poll_interval=poll_interval,
        timeout_seconds=timeout_seconds,
        download_dir=download_dir,
    )
    return {
        "applied": True,
        "effect_tier": "applied_to_hub",
        "persisted_to_hub": True,
        "repository": {"id": repo_id, "slug": repo_obj.get("slug"), "name": repo_obj.get("name")},
        **tracked,
    }


def wait_for_job(
    client: HubClient,
    job_id: str,
    *,
    poll_interval: float = 1.0,
    timeout_seconds: float = 300.0,
    download_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Poll a Hub Job until terminal state (or timeout), returning logs and optional downloaded artifacts."""
    deadline = time.monotonic() + max(1.0, float(timeout_seconds))
    terminal = {"succeeded", "failed", "canceled", "unknown"}
    job = client.get_job(job_id)
    while str(job.get("state") or "") not in terminal:
        if time.monotonic() >= deadline:
            break
        time.sleep(max(0.1, float(poll_interval)))
        job = client.get_job(job_id)

    logs = client.get_all_job_logs(job_id)
    artifacts = client.list_job_artifacts(job_id)
    downloaded: list[dict[str, Any]] = []
    if download_dir and artifacts:
        out_root = Path(download_dir).resolve()
        out_root.mkdir(parents=True, exist_ok=True)
        for art in artifacts:
            rel = str(art.get("name") or f"{art['id']}.bin").replace("\\", "/").lstrip("/")
            dest = (out_root / rel).resolve()
            if dest != out_root and out_root not in dest.parents:
                raise ValidationError(f"制品名存在越界路径: {rel!r}", code="HUB_UNSAFE_ARTIFACT")
            raw = client.download_artifact_bytes(str(art["id"]), expected_sha256=str(art.get("sha256") or "") or None)
            atomic_write_bytes(dest, raw)
            downloaded.append({"id": art["id"], "name": rel, "size": len(raw), "path": str(dest)})

    return {
        "job": job,
        "timed_out": str(job.get("state") or "") not in terminal,
        "logs_count": len(logs),
        "logs": logs,
        "artifacts_count": len(artifacts),
        "artifacts": artifacts,
        "downloaded_artifacts": downloaded,
    }


def wait_for_deployment(
    client: HubClient,
    deployment_id: str,
    *,
    poll_interval: float = 1.0,
    timeout_seconds: float = 300.0,
    download_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Poll a Hub Deployment until terminal state, returning its underlying Job logs & artifacts."""
    deadline = time.monotonic() + max(1.0, float(timeout_seconds))
    terminal = {"succeeded", "failed", "canceled", "rolled_back", "unknown"}
    dep = client.get_deployment(deployment_id)
    while str(dep.get("state") or "") not in terminal:
        if time.monotonic() >= deadline:
            break
        time.sleep(max(0.1, float(poll_interval)))
        dep = client.get_deployment(deployment_id)

    job_id = str(dep.get("job_id") or "")
    logs: list[dict[str, Any]] = []
    artifacts: list[dict[str, Any]] = []
    downloaded: list[dict[str, Any]] = []
    job: dict[str, Any] | None = None
    if job_id:
        job_data = wait_for_job(
            client,
            job_id,
            poll_interval=0.1,
            timeout_seconds=0.1,
            download_dir=download_dir,
        )
        job = job_data["job"]
        logs = job_data["logs"]
        artifacts = job_data["artifacts"]
        downloaded = job_data["downloaded_artifacts"]

    return {
        "deployment": dep,
        "timed_out": str(dep.get("state") or "") not in terminal,
        "job": job,
        "logs_count": len(logs),
        "logs": logs,
        "artifacts_count": len(artifacts),
        "artifacts": artifacts,
        "downloaded_artifacts": downloaded,
    }
