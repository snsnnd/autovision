"""Versioned runtime package updates for the AutoVision Edge client.

The offline Setup installer owns dependencies and the stable launcher. Daily
updates read a small channel manifest, verify the runtime ZIP SHA-256, extract
it into ``releases/<version>`` and atomically switch ``current.txt``. User
state is stored separately and is never copied or removed here.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import uuid
import urllib.parse
import urllib.request
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from .errors import RuntimeFailure, UsageError, ValidationError

VERSION_RE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z._-]{0,63}$")
REQUIRED_ENTRIES = (
    "vision-bridge/vision-client.exe",
    "vision-bridge/vision-bridge.exe",
    "vcli_onedir/vcli.exe",
    "bootstrap/ssh-bootstrap/bootstrap-windows.ps1",
)
MAX_RUNTIME_BYTES = 512 * 1024 * 1024


def default_edge_root() -> Path:
    if os.name == "nt":
        local = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData/Local")
        return Path(local) / "AutoVisionEdge"
    return Path.home() / ".autovision-edge"


def current_version(root: Path) -> str:
    try:
        return (root / "current.txt").read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _version_key(value: str) -> tuple[tuple[int, Any], ...]:
    parts = re.findall(r"\d+|[A-Za-z]+", value)
    return tuple((0, int(p)) if p.isdigit() else (1, p.casefold()) for p in parts)


def is_newer(candidate: str, current: str) -> bool:
    if not current:
        return True
    return _version_key(candidate) > _version_key(current)


def _read_manifest(source: str | Path) -> tuple[dict[str, Any], str, Path | None, str]:
    raw = str(source).strip()
    if not raw:
        raise UsageError("需要 --manifest <JSON 文件或 URL>")
    parsed = urllib.parse.urlsplit(raw)
    if parsed.scheme in ("http", "https"):
        try:
            with urllib.request.urlopen(raw, timeout=20) as response:
                body = response.read(1024 * 1024 + 1)
        except Exception as exc:
            raise RuntimeFailure(f"无法读取更新清单 {raw}: {exc}", code="EDGE_UPDATE_MANIFEST_FAILED") from exc
        if len(body) > 1024 * 1024:
            raise ValidationError("更新清单超过 1 MiB 上限")
        try:
            manifest = json.loads(body.decode("utf-8-sig"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise ValidationError(f"更新清单不是合法 JSON: {exc}") from exc
        return _validate_manifest(manifest), raw, None, raw
    path = Path(raw).expanduser()
    if not path.is_file():
        raise ValidationError(f"更新清单不存在: {path}")
    path = path.resolve()
    try:
        manifest = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise ValidationError(f"更新清单读取失败: {exc}") from exc
    return _validate_manifest(manifest), str(path), path, path.as_uri()


def _validate_manifest(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict) or raw.get("schema") != 1:
        raise ValidationError("更新清单 schema 必须为 1")
    version = str(raw.get("version") or "").strip()
    if not VERSION_RE.fullmatch(version):
        raise ValidationError(f"更新清单版本非法: {version!r}")
    runtime = raw.get("runtime")
    if not isinstance(runtime, dict):
        raise ValidationError("更新清单缺少 runtime 对象")
    filename = str(runtime.get("filename") or "").strip()
    if not filename or "/" in filename or "\\" in filename or filename in (".", ".."):
        raise ValidationError(f"运行包文件名非法: {filename!r}")
    sha = str(runtime.get("sha256") or "").strip().lower()
    if not re.fullmatch(r"[0-9a-f]{64}", sha):
        raise ValidationError("运行包 sha256 必须为 64 位十六进制")
    try:
        size = int(runtime.get("size") or 0)
    except (TypeError, ValueError) as exc:
        raise ValidationError("运行包 size 非法") from exc
    if size <= 0 or size > MAX_RUNTIME_BYTES:
        raise ValidationError(f"运行包大小超出范围: {size}")
    out = dict(raw)
    out["version"] = version
    out["runtime"] = dict(runtime, filename=filename, sha256=sha, size=size)
    return out


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _runtime_location(manifest: Mapping[str, Any], manifest_source: str, local_manifest: Path | None) -> str:
    runtime = manifest["runtime"]
    raw = str(runtime.get("url") or runtime.get("filename") or "").strip()
    if local_manifest is None:
        return urllib.parse.urljoin(manifest_source, raw)
    if urllib.parse.urlsplit(raw).scheme in ("http", "https"):
        return raw
    candidate = Path(raw)
    return str(candidate if candidate.is_absolute() else local_manifest.parent / candidate)


def _safe_extract_runtime(zip_path: Path, destination: Path) -> None:
    destination.mkdir(parents=True, exist_ok=False)
    root = destination.resolve()
    with zipfile.ZipFile(zip_path) as zf:
        seen: set[str] = set()
        for info in zf.infolist():
            name = info.filename.replace("\\", "/")
            if not name or name.startswith("/") or name.endswith("/"):
                continue
            parts = name.split("/")
            if any(part in ("", ".", "..") or ":" in part for part in parts):
                raise ValidationError(f"运行包包含非法路径: {info.filename!r}")
            if info.is_dir():
                continue
            if (info.external_attr >> 16) & 0o170000 == 0o120000:
                raise ValidationError(f"运行包禁止符号链接: {info.filename!r}")
            key = "/".join(parts).casefold()
            if key in seen:
                raise ValidationError(f"运行包包含重复路径: {info.filename!r}")
            seen.add(key)
            target = (destination / Path(*parts)).resolve()
            if target != root and root not in target.parents:
                raise ValidationError(f"运行包路径越界: {info.filename!r}")
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info) as src, target.open("wb") as out:
                shutil.copyfileobj(src, out)
    for rel in REQUIRED_ENTRIES:
        if not (destination / rel).is_file():
            raise ValidationError(f"运行包缺少必要文件: {rel}")


def _download_runtime(source: str, destination: Path, expected_size: int) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    tmp = destination.with_name(destination.name + ".part")
    if destination.exists():
        destination.unlink()
    if tmp.exists():
        tmp.unlink()
    try:
        if urllib.parse.urlsplit(source).scheme in ("http", "https"):
            with urllib.request.urlopen(source, timeout=30) as response, tmp.open("wb") as out:
                total = 0
                while True:
                    chunk = response.read(1024 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > MAX_RUNTIME_BYTES or total > expected_size + 1024 * 1024:
                        raise ValidationError("运行包下载大小超过清单上限")
                    out.write(chunk)
        else:
            src = Path(source)
            if not src.is_file():
                raise ValidationError(f"运行包不存在: {src}")
            shutil.copyfile(src, tmp)
        if tmp.stat().st_size != expected_size:
            raise ValidationError(f"运行包大小不一致: {tmp.stat().st_size} != {expected_size}")
        os.replace(tmp, destination)
    finally:
        if tmp.exists():
            tmp.unlink()


def _running_edge_processes() -> list[dict[str, Any]]:
    names = {"vision-client.exe", "vision-bridge.exe", "vision-bridge", "autovisionedge.exe", "mvplatform.exe"}
    found: list[dict[str, Any]] = []
    try:
        import psutil
    except Exception:
        return found
    me = os.getpid()
    for proc in psutil.process_iter(["pid", "name"]):
        try:
            if proc.info["pid"] == me:
                continue
            name = str(proc.info.get("name") or "")
            if name.casefold() in names:
                found.append({"pid": proc.info["pid"], "name": name})
        except Exception:
            continue
    return found


def _cleanup_releases(releases: Path, keep: int, current: str) -> list[str]:
    keep = max(1, int(keep))
    directories = [p for p in releases.iterdir() if p.is_dir() and not p.name.startswith(".")] if releases.is_dir() else []
    directories.sort(key=lambda p: p.stat().st_mtime_ns, reverse=True)
    protected = {current} | {p.name for p in directories[:keep]}
    removed: list[str] = []
    for directory in directories:
        if directory.name in protected:
            continue
        try:
            shutil.rmtree(directory)
            removed.append(directory.name)
        except OSError:
            pass
    return removed


def check_update(root: str | Path | None, manifest_source: str | Path) -> dict[str, Any]:
    edge_root = Path(root).expanduser().resolve() if root else default_edge_root()
    manifest, source, local_manifest, base = _read_manifest(manifest_source)
    installed = current_version(edge_root)
    latest = manifest["version"]
    available = is_newer(latest, installed)
    runtime_source = _runtime_location(manifest, base, local_manifest)
    return {
        "root": str(edge_root),
        "current_version": installed,
        "latest_version": latest,
        "update_available": available,
        "already_current": bool(installed) and installed == latest,
        "manifest_source": source,
        "runtime_source": runtime_source,
        "runtime": manifest["runtime"],
        "notes": str(manifest.get("notes") or ""),
        "launcher_present": (edge_root / "AutoVisionEdge.exe").is_file(),
        "running_processes": _running_edge_processes(),
    }


def apply_update(
    root: str | Path | None,
    manifest_source: str | Path,
    *,
    apply: bool = False,
    keep_releases: int = 2,
) -> dict[str, Any]:
    info = check_update(root, manifest_source)
    edge_root = Path(info["root"])
    if keep_releases < 1 or keep_releases > 10:
        raise UsageError("--keep-releases 必须在 1–10 之间")
    if not info["update_available"]:
        return {**info, "applied": False, "effect_tier": "noop", "restart_required": False}
    plan = {
        **info,
        "applied": False,
        "effect_tier": "previewed",
        "target_releases_dir": str(edge_root / "releases" / info["latest_version"]),
        "restart_required": bool(info["running_processes"]),
        "note": "预览：未下载、未替换；加 --apply 才下载、校验并切换 current.txt",
    }
    if not apply:
        return plan
    if not info["launcher_present"]:
        raise ValidationError("目标目录缺少 AutoVisionEdge.exe 稳定启动器，请先运行新版 AutoVision-Edge-Setup.exe 安装器")

    manifest, _source, local_manifest, base = _read_manifest(manifest_source)
    version = info["latest_version"]
    runtime = manifest["runtime"]
    releases = edge_root / "releases"
    releases.mkdir(parents=True, exist_ok=True)
    update_dir = edge_root / "updates" / version
    update_dir.mkdir(parents=True, exist_ok=True)
    downloaded = update_dir / runtime["filename"]
    source_location = _runtime_location(manifest, base, local_manifest)
    _download_runtime(source_location, downloaded, runtime["size"])
    actual_sha = _sha256_file(downloaded)
    if actual_sha != runtime["sha256"]:
        raise RuntimeFailure(
            f"运行包 SHA-256 不一致: {actual_sha} != {runtime['sha256']}",
            code="EDGE_UPDATE_SHA256_MISMATCH",
            details={"expected": runtime["sha256"], "actual": actual_sha},
        )

    stage = releases / f".stage-{uuid.uuid4().hex}"
    backup = releases / f".bak-{uuid.uuid4().hex}"
    target = releases / version
    previous_current = info["current_version"]
    current_file = edge_root / "current.txt"
    switched = False
    old_moved = False
    installed_new = False
    try:
        _safe_extract_runtime(downloaded, stage)
        if target.exists():
            os.replace(target, backup)
            old_moved = True
        os.replace(stage, target)
        installed_new = True
        temp_current = current_file.with_name(f"current.{uuid.uuid4().hex}.tmp")
        temp_current.write_text(version, encoding="utf-8")
        os.replace(temp_current, current_file)
        switched = True
        if current_version(edge_root) != version:
            raise RuntimeFailure("切换 current.txt 后回读不一致", code="EDGE_UPDATE_SWITCH_FAILED")
        if not (target / "vision-bridge" / "vision-client.exe").is_file():
            raise RuntimeFailure("切换后的运行目录缺少 vision-client.exe", code="EDGE_UPDATE_SWITCH_FAILED")
    except Exception:
        if switched:
            temp_current = current_file.with_name(f"current.{uuid.uuid4().hex}.tmp")
            temp_current.write_text(previous_current, encoding="utf-8")
            os.replace(temp_current, current_file)
        if installed_new and target.exists():
            shutil.rmtree(target, ignore_errors=True)
        if old_moved and backup.exists():
            os.replace(backup, target)
        raise
    finally:
        if stage.exists():
            shutil.rmtree(stage, ignore_errors=True)
        if backup.exists():
            shutil.rmtree(backup, ignore_errors=True)

    removed = _cleanup_releases(releases, keep_releases, version)
    history_dir = edge_root / "updates"
    history_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    (history_dir / "last.json").write_text(json.dumps({
        "version": version,
        "previous_version": previous_current,
        "sha256": actual_sha,
        "applied_at": stamp,
        "runtime_source": source_location,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    return {
        **info,
        "applied": True,
        "effect_tier": "applied_to_disk",
        "persisted_to_disk": True,
        "previous_version": previous_current,
        "current_version": version,
        "runtime_sha256": actual_sha,
        "removed_releases": removed,
        "restart_required": bool(info["running_processes"]),
    }
