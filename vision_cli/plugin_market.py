"""Hub plugin marketplace client helpers: pack, install, update and uninstall."""

from __future__ import annotations

import io
import json
import re
import shutil
import tempfile
import time
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping

from . import hub_client as hc
from . import plugins as plugins_mod
from .config import RuntimeConfig
from .errors import ConflictError, RuntimeFailure, UsageError, ValidationError

MAX_PACKAGE_BYTES = 10 * 1024 * 1024
MAX_UNCOMPRESSED_BYTES = 64 * 1024 * 1024
MAX_ENTRY_BYTES = 16 * 1024 * 1024
MAX_ENTRIES = 2000
MAX_MANIFEST_BYTES = 1024 * 1024
_PLUGIN_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")


def _safe_relpath(name: str) -> str:
    if not name or name.startswith("/") or "\\" in name or ":" in name or "\0" in name:
        raise UsageError(f"插件包包含不安全的路径: {name!r}")
    parts = name.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise UsageError(f"插件包包含不安全的路径: {name!r}")
    return name


def pack_plugin_directory(plugin_dir: str | Path) -> tuple[dict[str, Any], bytes]:
    """Validate a local plugin directory and build a Hub-compatible ZIP package."""
    directory = Path(plugin_dir).expanduser().resolve()
    plugin = plugins_mod.read_plugin_directory(directory)
    files: list[tuple[str, Path]] = []
    total_size = 0
    for path in sorted(directory.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(directory).as_posix()
        parts = rel.split("/")
        if any(part in ("__pycache__", ".git") for part in parts):
            continue
        if rel.endswith((".pyc", ".pyo", ".installed.json")):
            continue
        if any(part.startswith(".") and part not in (".",) for part in parts):
            continue
        _safe_relpath(rel)
        size = path.stat().st_size
        if size > MAX_ENTRY_BYTES:
            raise UsageError(f"插件文件过大（超过 16 MiB）: {rel}")
        total_size += size
        files.append((rel, path))
    if len(files) > MAX_ENTRIES:
        raise UsageError("插件文件数量超过 2000 上限")
    if total_size > MAX_UNCOMPRESSED_BYTES:
        raise UsageError("插件未压缩总大小超过 64 MiB 上限")
    buffer = io.BytesIO()
    root = plugin.id + "/"
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for rel, path in files:
            archive.write(path, arcname=root + rel)
    package = buffer.getvalue()
    if len(package) > MAX_PACKAGE_BYTES:
        raise UsageError("插件 ZIP 包超过 10 MiB 上限")
    metadata = {
        "id": plugin.id,
        "name": plugin.name,
        "version": plugin.version,
        "description": plugin.description,
        "category": plugin.category,
        "actions": [action.to_public_dict() for action in plugin.actions],
        "package_sha256": plugins_mod._plugin_tree_sha256(directory),
        "size": len(package),
        "directories": str(directory),
        "file_count": len(files),
    }
    return metadata, package


def _find_manifest_root(names: list[str], archive: zipfile.ZipFile) -> tuple[str, dict[str, Any], bytes]:
    candidates: list[tuple[str, str]] = []
    for name in names:
        if name == "plugin.json":
            candidates.append((name, ""))
        elif name.endswith("/plugin.json") and name.count("/") == 1:
            candidates.append((name, name[: -len("plugin.json")]))
    if len(candidates) != 1:
        raise ValidationError("插件 ZIP 必须包含一个 plugin.json（根目录或单个顶层目录内）")
    manifest_name, root_prefix = candidates[0]
    info = archive.getinfo(manifest_name)
    if info.file_size > MAX_MANIFEST_BYTES:
        raise ValidationError("插件 plugin.json 超过 1 MiB 上限")
    raw = archive.read(manifest_name)
    try:
        text = raw.decode("utf-8-sig")
        manifest = json.loads(text)
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValidationError(f"插件 plugin.json 不是合法 UTF-8 JSON: {exc}") from exc
    if not isinstance(manifest, dict):
        raise ValidationError("插件 plugin.json 顶层必须是对象")
    return root_prefix, manifest, raw


def install_package_bytes(
    package: bytes,
    metadata: Mapping[str, Any],
    *,
    dest_root: Path,
    replace: bool = False,
    source: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Verify and atomically install a plugin ZIP into ``dest_root/<plugin id>``."""
    if not package or len(package) > MAX_PACKAGE_BYTES:
        raise ValidationError("插件包为空或超过 10 MiB 上限")
    if metadata.get("sha256"):
        import hashlib

        actual = hashlib.sha256(package).hexdigest().lower()
        if actual != str(metadata["sha256"]).lower():
            raise ValidationError(
                f"插件包 SHA-256 校验失败: 预期 {metadata['sha256']}, 实际 {actual}",
                code="HUB_CHECKSUM_MISMATCH",
            )
    try:
        archive = zipfile.ZipFile(io.BytesIO(package))
    except zipfile.BadZipFile as exc:
        raise ValidationError(f"插件包不是合法 ZIP: {exc}") from exc
    dest_root = Path(dest_root).expanduser().resolve()
    dest_root.mkdir(parents=True, exist_ok=True)
    temp_dir: Path | None = None
    backup_dir: Path | None = None
    try:
        with archive:
            infos = archive.infolist()
            if not infos or len(infos) > MAX_ENTRIES:
                raise ValidationError("插件包文件数量不合法")
            names = [info.filename for info in infos]
            if len(set(names)) != len(names):
                raise ValidationError("插件包包含重复路径")
            total = 0
            for info in infos:
                if info.is_dir():
                    continue
                _safe_relpath(info.filename)
                mode = (info.external_attr >> 16) & 0o170000
                if mode == 0o120000:
                    raise ValidationError(f"插件包不允许符号链接: {info.filename}")
                if info.file_size > MAX_ENTRY_BYTES:
                    raise ValidationError(f"插件包文件过大: {info.filename}")
                total += info.file_size
                if total > MAX_UNCOMPRESSED_BYTES:
                    raise ValidationError("插件包解压后总大小超过 64 MiB 上限")
            root_prefix, manifest, _raw = _find_manifest_root(names, archive)
            expected_id = str(metadata.get("id") or "").strip()
            expected_version = str(metadata.get("version") or "").strip()
            manifest_id = str(manifest.get("id") or "")
            manifest_version = str(manifest.get("version") or "")
            if expected_id and manifest_id != expected_id:
                raise ValidationError(f"插件包 id 不匹配: 市场 {expected_id}, 包内 {manifest_id}")
            if expected_version and manifest_version != expected_version:
                raise ValidationError(
                    f"插件包版本不匹配: 市场 {expected_version}, 包内 {manifest_version}"
                )
            if not _PLUGIN_ID_RE.match(manifest_id):
                raise ValidationError("插件包 id 不合法")
            temp_dir = Path(tempfile.mkdtemp(prefix=f".install-{manifest_id}-", dir=str(dest_root)))
            for info in infos:
                if info.is_dir():
                    continue
                rel = info.filename
                if root_prefix:
                    if not rel.startswith(root_prefix):
                        raise ValidationError(f"插件包包含顶层目录之外的文件: {rel}")
                    rel = rel[len(root_prefix):]
                if not rel:
                    continue
                target = temp_dir / rel
                try:
                    target.resolve().relative_to(temp_dir.resolve())
                except ValueError as exc:
                    raise ValidationError(f"插件包路径越界: {info.filename}") from exc
                target.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(info, "r") as src, target.open("wb") as dst:
                    shutil.copyfileobj(src, dst)
        # Reuse the same manifest validation as runtime discovery.
        validated = plugins_mod.read_plugin_directory(temp_dir)
        if validated.id != manifest_id or validated.version != manifest_version:
            raise ValidationError("插件包清单与解压结果不一致")
        target_dir = dest_root / validated.id
        installed_meta = {
            "schema_version": 1,
            "id": validated.id,
            "version": validated.version,
            "name": validated.name,
            "sha256": str(metadata.get("sha256") or ""),
            "package_size": len(package),
            "source": dict(source or {}),
            "hub_server": str((source or {}).get("hub_server") or ""),
            "installed_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        }
        if target_dir.exists():
            existing = None
            try:
                existing = plugins_mod.read_plugin_directory(target_dir)
            except Exception:
                existing = None
            if existing is not None and existing.version == validated.version and not replace:
                shutil.rmtree(temp_dir, ignore_errors=True)
                temp_dir = None
                return {
                    "changed": False,
                    "already_installed": True,
                    "id": validated.id,
                    "version": validated.version,
                    "dir": str(target_dir),
                    "plugin": validated.to_public_dict(),
                }
            if not replace:
                raise ConflictError(
                    f"插件 {validated.id} 已安装版本 {existing.version if existing else '未知'}，"
                    "请使用 `plugin update` 或显式 --replace",
                    code="PLUGIN_ALREADY_INSTALLED",
                )
            backup_dir = dest_root / f".backup-{validated.id}-{int(time.time() * 1000)}"
            target_dir.rename(backup_dir)
        (temp_dir / ".installed.json").write_text(
            json.dumps(installed_meta, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        try:
            temp_dir.rename(target_dir)
        except Exception:
            if backup_dir is not None and backup_dir.exists() and not target_dir.exists():
                backup_dir.rename(target_dir)
                backup_dir = None
            raise
        temp_dir = None
        if backup_dir is not None:
            shutil.rmtree(backup_dir, ignore_errors=True)
            backup_dir = None
        return {
            "changed": True,
            "id": validated.id,
            "version": validated.version,
            "dir": str(target_dir),
            "plugin": validated.to_public_dict(),
            "source": installed_meta["source"],
        }
    except Exception:
        if temp_dir is not None:
            shutil.rmtree(temp_dir, ignore_errors=True)
        if backup_dir is not None and backup_dir.exists():
            target_dir = dest_root / str(metadata.get("id") or "")
            if not target_dir.exists():
                try:
                    backup_dir.rename(target_dir)
                except OSError:
                    pass
        raise


def installed_version(plugin_dir: Path) -> str | None:
    try:
        return plugins_mod.read_plugin_directory(plugin_dir).version
    except Exception:
        return None


def uninstall_plugin_dir(plugin_id: str, dest_root: Path) -> dict[str, Any]:
    if not _PLUGIN_ID_RE.match(plugin_id):
        raise UsageError(f"插件 id 不合法: {plugin_id}")
    dest_root = Path(dest_root).expanduser().resolve()
    target = (dest_root / plugin_id).resolve()
    try:
        target.relative_to(dest_root)
    except ValueError as exc:
        raise UsageError("插件目标目录越界") from exc
    if not target.is_dir():
        return {"changed": False, "id": plugin_id, "dir": str(target), "removed": False}
    manifest = target / "plugin.json"
    if not manifest.is_file():
        raise ValidationError(f"目标目录不是有效插件目录（缺少 plugin.json）: {target}")
    try:
        plugin = plugins_mod.read_plugin_directory(target)
    except Exception as exc:
        raise ValidationError(f"拒绝卸载无法校验的目录: {exc}") from exc
    if plugin.id != plugin_id:
        raise ValidationError(f"目录插件 id {plugin.id} 与请求 {plugin_id} 不一致")
    shutil.rmtree(target)
    return {"changed": True, "id": plugin_id, "dir": str(target), "removed": True, "version": plugin.version}


def resolve_market_plugin(
    client: hc.HubClient,
    spec: str,
    *,
    version_override: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    raw = str(spec or "").strip()
    if not raw:
        raise UsageError("请提供插件 id 或 id@version")
    if "@" in raw:
        plugin_id, spec_version = raw.split("@", 1)
        if version_override and spec_version and version_override != spec_version:
            raise UsageError("同时提供了 id@version 和 --version，且版本不一致")
        version = version_override or spec_version
    else:
        plugin_id = raw
        version = version_override
    plugin_id = plugin_id.strip()
    version = (version or "").strip()
    if not plugin_id:
        raise UsageError("插件 id 不能为空")
    detail = client.get_market_plugin(plugin_id)
    if not version:
        version = str(detail.get("latest_version") or "")
        if not version:
            raise UsageError(f"插件 {plugin_id} 没有可用版本")
    version_obj = next(
        (item for item in detail.get("versions") or [] if str(item.get("version")) == version),
        None,
    )
    if version_obj is None:
        version_obj = client.get_market_plugin_version(plugin_id, version)
    if version_obj.get("status") != "active":
        raise UsageError(f"插件 {plugin_id}@{version} 已被禁用")
    return detail, version_obj
