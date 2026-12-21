"""Closed error-code table for the CLI (single source of truth).

Every ``code`` a command or the envelope can emit is declared here with a
category, an owner, retry semantics and a description. ``tests/test_error_codes.py``
scans the source so a new literal cannot appear without an entry.

Field semantics:

* ``category`` mirrors the envelope ``phase``: usage / conflict / validation /
  runtime / check.
* ``owner`` says who can fix it: caller / project / host / network / remote /
  environment.
* ``retryable`` means "re-running the same command may succeed" (transient).
* ``recoverable`` means "a concrete remedial action exists" (may still require
  a human or a different command).
* ``legacy`` lists older spellings that must keep resolving to this code.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

CATEGORIES = frozenset({"usage", "conflict", "validation", "runtime", "check"})
OWNERS = frozenset({"caller", "project", "host", "network", "remote", "environment"})


@dataclass(frozen=True)
class ErrorCode:
    code: str
    category: str
    owner: str
    retryable: bool
    recoverable: bool
    description: str
    legacy: tuple[str, ...] = ()


def _c(
    code: str,
    category: str,
    owner: str,
    retryable: bool,
    recoverable: bool,
    description: str,
    legacy: Iterable[str] = (),
) -> ErrorCode:
    return ErrorCode(code, category, owner, retryable, recoverable, description, tuple(legacy))


def _table(entries: Iterable[ErrorCode]) -> dict[str, ErrorCode]:
    table: dict[str, ErrorCode] = {}
    for entry in entries:
        if entry.code in table:
            raise RuntimeError(f"duplicate error code: {entry.code}")
        table[entry.code] = entry
    return table


ERROR_CODES: dict[str, ErrorCode] = _table((
    # Generic exit-code classes (must match vision_cli/errors.py).
    _c("CLI_ERROR", "runtime", "environment", False, False, "未分类的 CLI 失败"),
    _c("CHECK_FAILED", "check", "caller", False, False, "检查项或目标条件不成立"),
    _c("USAGE_ERROR", "usage", "caller", False, True, "参数、路径或输入格式非法"),
    _c("CONFLICT_ERROR", "conflict", "caller", False, True, "工程被占用或状态冲突"),
    _c("VALIDATION_ERROR", "validation", "caller", False, False, "XML/schema/读回/快照校验失败"),
    _c("RUNTIME_FAILURE", "runtime", "environment", False, False, "宿主、HTTP、文件系统或 OS 运行时错误"),
    _c("INTERNAL_ERROR", "runtime", "environment", False, False, "CLI 内部未预期错误"),

    # Artifacts / limits.
    _c("ARTIFACT_TOO_LARGE", "validation", "caller", False, False, "制品超过大小上限"),

    # Native bridge (canonical uppercase forms; lowercase ones are legacy).
    _c("BRIDGE_CAPABILITY_UNAVAILABLE", "runtime", "environment", False, True, "当前原生桥不支持请求的能力"),
    _c("GBK_ENCODING_ERROR", "runtime", "caller", False, True, "原生桥参数无法无损转换为 GBK"),
    _c("BRIDGE_CRASHED", "runtime", "host", True, True, "原生桥进程异常退出"),
    _c("BRIDGE_INVALID_JSON", "runtime", "host", True, True, "原生桥返回非法 JSON"),
    _c("BRIDGE_NOT_FOUND", "runtime", "environment", True, True, "找不到原生桥（可能尚未生成）"),
    _c("BRIDGE_SERVE_UNSUPPORTED", "runtime", "environment", False, True, "当前环境不支持本地 serve"),
    _c("BRIDGE_SESSION_BROKEN", "runtime", "host", True, True, "原生会话已损坏"),
    _c("BRIDGE_SESSION_CLOSED", "runtime", "host", True, True, "原生会话已关闭"),
    _c("BRIDGE_START_FAILED", "runtime", "host", True, True, "原生桥启动失败"),
    _c("BRIDGE_TIMEOUT", "runtime", "host", True, True, "原生桥在期限内无响应"),

    # Network / transient environment.
    _c("ECONNREFUSED", "runtime", "network", True, True, "连接被拒绝"),
    _c("ECONNRESET", "runtime", "network", True, True, "连接被重置"),
    _c("NETWORK_ERROR", "runtime", "network", True, True, "通用网络错误"),
    _c("RATE_LIMITED", "runtime", "remote", True, True, "被服务端限流"),
    _c("TEMPORARY_UNAVAILABLE", "runtime", "remote", True, True, "服务端临时不可用"),
    _c("TIMEOUT", "runtime", "network", True, True, "操作超时"),
    _c("PROCESS_TIMEOUT", "runtime", "environment", True, True, "外部进程超时"),

    # Host / runtime.
    _c("HOST_BUSY", "conflict", "host", True, True, "宿主忙或工程被占用"),
    _c("HOST_NOT_FOUND", "runtime", "environment", False, True, "未找到 MVPlatform 宿主"),
    _c("HOST_UNAVAILABLE", "runtime", "host", True, True, "宿主不可用"),
    _c("HEALTH_CHECK_FAILED", "check", "host", False, True, "工程或宿主健康检查失败"),
    _c("RUNTIME_NOT_READY", "check", "host", False, True, "运行时尚未就绪"),
    _c("RUNTIME_PROBE_FAILED", "runtime", "host", True, True, "运行时探测失败"),
    _c("GRID_UNBOUNDED", "validation", "project", False, True, "网格未绑定有效图像"),
    _c("PROJECT_INVALID", "validation", "project", False, False, "工程 XML 静态校验失败"),
    _c("MACHINE_PATHS_REQUIRE_MIGRATION", "validation", "project", False, True, "工程含机器相关路径需迁移"),
    _c("MVP_RELOAD_FAILED", "runtime", "host", True, True, "脚本重载触发失败"),
    _c("MVP_RELOAD_READBACK_MISMATCH", "validation", "host", False, True, "脚本重载读回不一致"),
    _c("MVP_SAVE_FAILED", "runtime", "host", True, True, "MVP 保存工程失败"),
    _c("MVP_SCRIPT_RUNTIME_VERIFY_FAILED", "validation", "host", False, True, "脚本运行时校验失败"),
    _c("MVP_SET_ATTRIBUTE_FAILED", "runtime", "host", True, True, "写入宿主属性失败"),
    _c("NATIVE_COMMAND_UNSUPPORTED", "usage", "host", False, True, "原生通道不支持该命令"),
    _c("NATIVE_PROBE_FAILED", "runtime", "host", True, True, "原生通道探测失败"),
    _c("NATIVE_SHAPE_UNSUPPORTED", "usage", "host", False, False, "原生通道不支持该数据形状"),
    _c("NATIVE_UNAVAILABLE", "runtime", "host", True, True, "原生通道不可用"),
    _c("ROUTE_TARGET_UNSUPPORTED", "usage", "caller", False, False, "路由目标不受支持"),
    _c("ROUTE_TRANSPORT_MISMATCH", "usage", "caller", False, True, "路由与传输方式不匹配"),

    # Jobs / steps.
    _c("JOB_CANCELLED", "conflict", "caller", False, False, "任务已取消"),
    _c("JOB_INTERRUPTED", "runtime", "host", True, True, "任务被中断"),
    _c("JOB_START_FAILED", "runtime", "host", True, True, "任务启动失败"),
    _c("STEP_EXEC_FAILED", "runtime", "caller", True, True, "编排步骤执行失败"),
    _c("STEP_FAILED", "runtime", "caller", False, True, "编排步骤返回失败"),
    _c("TUNE_CANCELLED", "conflict", "caller", False, False, "调参已取消"),

    # SSH / environment bootstrap.
    _c("SSH_BOOTSTRAP_ADMIN_GRANT_CONFIRMATION_REQUIRED", "usage", "environment", False, True, "需要管理员授权确认"),
    _c("SSH_BOOTSTRAP_ADMIN_GRANT_FAILED", "runtime", "environment", False, True, "管理员授权失败"),
    _c("SSH_BOOTSTRAP_ADMIN_GRANT_NON_INTERACTIVE", "usage", "environment", False, True, "非交互环境无法授权"),
    _c("SSH_BOOTSTRAP_ADMIN_GRANT_REFUSED", "conflict", "environment", False, True, "管理员授权被拒绝"),
    _c("SSH_BOOTSTRAP_ADMIN_GRANT_UNVERIFIED", "validation", "environment", False, True, "管理员授权未验证"),
    _c("SSH_BOOTSTRAP_ADMIN_GRANT_USER_REQUIRED", "usage", "environment", False, True, "缺少执行用户"),
    _c("SSH_BOOTSTRAP_APPLY_FAILED", "runtime", "environment", False, True, "SSH 引导写入失败"),
    _c("SSH_BOOTSTRAP_AUDIT_FAILED", "runtime", "environment", False, True, "SSH 引导审计失败"),
    _c("SSH_BOOTSTRAP_UNSUPPORTED_PLATFORM", "usage", "environment", False, False, "平台不支持 SSH 引导"),
    _c("SSH_EXEC_FAILED", "runtime", "environment", True, True, "远程命令执行失败"),
    _c("SSH_KEYGEN_FAILED", "runtime", "environment", False, True, "SSH 密钥生成失败"),
    _c("SSH_USER_MISMATCH", "conflict", "environment", False, True, "SSH 用户不匹配"),

    # Upgrade / workspace.
    _c("UPGRADE_SPAWN_FAILED", "runtime", "environment", False, True, "升级进程启动失败"),
    _c("UPGRADE_TIMEOUT", "runtime", "environment", True, True, "升级等待超时"),
    _c("EDGE_UPDATE_MANIFEST_FAILED", "runtime", "network", True, True, "Edge 更新清单读取失败"),
    _c("EDGE_UPDATE_SHA256_MISMATCH", "validation", "caller", False, False, "Edge 运行包校验失败"),
    _c("EDGE_UPDATE_SWITCH_FAILED", "runtime", "environment", False, False, "Edge 版本切换或读回失败"),
    _c("WORKSPACE_INVALID", "validation", "project", False, False, "工作区结构非法"),
    _c("WORKSPACE_PROBE_FAILED", "runtime", "project", False, True, "工作区探测失败"),
    _c("WORKSPACE_PROTECTED_ROOT", "validation", "caller", False, False, "目标指向受保护目录"),
    _c("PLUGIN_ALREADY_INSTALLED", "conflict", "caller", False, True, "插件已安装不同版本，需要使用 update 或 --replace"),

    # Hub: transport and integrity.
    _c("HUB_ATTACHMENT_TOO_LARGE", "validation", "remote", False, False, "Hub 附件超过上限"),
    _c("HUB_BAD_DEPS_MANIFEST", "validation", "remote", False, False, "依赖清单格式非法"),
    _c("HUB_BAD_RESPONSE", "runtime", "remote", False, True, "Hub 响应格式非法"),
    _c("HUB_BAD_RUNTIME_MANIFEST", "validation", "remote", False, False, "运行时清单格式非法"),
    _c("HUB_BLOB_TOO_LARGE", "validation", "remote", False, False, "Hub blob 超过上限"),
    _c("HUB_CHECKSUM_MISMATCH", "validation", "remote", True, True, "校验和不一致（可重传）"),
    _c("HUB_COMMIT_REQUEST_TOO_LARGE", "validation", "remote", False, False, "提交请求体过大"),
    _c("HUB_INVALID_VISION_REPO", "validation", "remote", False, True, "不是合法的 vision 仓库"),
    _c("HUB_LEASE_LOST", "runtime", "remote", True, True, "任务租约已丢失"),
    _c("HUB_PAYLOAD_TOO_LARGE", "validation", "remote", False, False, "载荷超过上限"),
    _c("HUB_RUNTIME_ATTACHMENT_MISSING", "validation", "remote", True, True, "运行时附件缺失"),
    _c("HUB_RUNTIME_CHUNKS_EMPTY", "validation", "remote", False, False, "运行时分块清单为空"),
    _c("HUB_RUNTIME_CHUNK_DUPLICATE", "validation", "remote", False, False, "运行时分块序号重复"),
    _c("HUB_RUNTIME_CHUNK_SIZE_MISMATCH", "validation", "remote", True, True, "运行时分块大小不一致"),
    _c("HUB_RUNTIME_CHUNK_SOURCE_TRUNCATED", "runtime", "remote", True, True, "运行时源文件提前结束"),
    _c("HUB_RUNTIME_PACK_MISSING", "validation", "remote", True, True, "运行时 pack 附件缺失"),
    _c("HUB_RUNTIME_PACK_SIZE_MISMATCH", "validation", "remote", True, True, "运行时 pack 大小不一致"),
    _c("HUB_SSH_GRANT_FAILED", "runtime", "environment", False, True, "Hub SSH 授权失败"),
    _c("HUB_SSH_NOT_CONFIGURED", "usage", "environment", False, True, "Hub SSH 未配置"),
    _c("HUB_NOT_CONFIGURED", "usage", "remote", False, True, "尚未配置 Hub 服务或 Runner 绑定"),
    _c("HUB_TOO_MANY_ARTIFACTS", "validation", "remote", False, False, "制品数量超过上限"),
    _c("HUB_UNREACHABLE", "runtime", "remote", True, True, "Hub 不可达"),
    _c("HUB_UNSAFE_ARTIFACT", "validation", "remote", False, False, "制品路径越界"),
    _c("HUB_UNSAFE_PATH", "validation", "remote", False, False, "路径不安全"),
    _c("HUB_UNSAFE_RUNTIME_CHUNK", "validation", "remote", False, False, "运行时分块不安全"),
    _c("HUB_UNSAFE_RUNTIME_PATH", "validation", "remote", False, False, "运行时路径不安全"),
    _c("HUB_UNSAFE_TAR", "validation", "remote", False, False, "压缩包含不安全条目"),

    # Hub: terminal lease verdicts (see hub_runner._TERMINAL_LEASE_CODES).
    _c("HUB_STALE_ATTEMPT", "conflict", "remote", False, False, "任务尝试已过期"),
    _c("HUB_UNAUTHENTICATED", "usage", "remote", False, True, "未认证"),
    _c("HUB_PERMISSION_DENIED", "conflict", "remote", False, True, "权限不足"),
    _c("HUB_NOT_FOUND", "usage", "remote", False, False, "远端对象不存在"),
    _c("HUB_HTTP_401", "usage", "remote", False, True, "HTTP 401"),
    _c("HUB_HTTP_403", "conflict", "remote", False, True, "HTTP 403"),
    _c("HUB_HTTP_404", "usage", "remote", False, False, "HTTP 404"),
    _c("HUB_HTTP_409", "conflict", "remote", False, False, "HTTP 409"),
    _c("HUB_HTTP_410", "conflict", "remote", False, False, "HTTP 410"),
))

# Older spellings that must keep resolving to the canonical code.
ALIASES: dict[str, str] = {
    "bridge_timeout": "BRIDGE_TIMEOUT",
    "bridge_not_found": "BRIDGE_NOT_FOUND",
    "bridge_start_failed": "BRIDGE_START_FAILED",
    "bridge_crashed": "BRIDGE_CRASHED",
    "bridge_session_closed": "BRIDGE_SESSION_CLOSED",
    "bridge_session_broken": "BRIDGE_SESSION_BROKEN",
    "bridge_serve_unsupported": "BRIDGE_SERVE_UNSUPPORTED",
}


def canonical(code: object) -> str | None:
    """Return the canonical code name for a receipt value (``None`` if unknown)."""
    if not isinstance(code, str):
        return None
    if code in ERROR_CODES:
        return code
    return ALIASES.get(code)


def resolve(code: object) -> ErrorCode | None:
    """Return the table entry for a receipt value, resolving aliases."""
    name = canonical(code)
    return ERROR_CODES.get(name) if name else None


def retryable_codes() -> frozenset[str]:
    """Codes the table marks as safe to retry (used by the job manager)."""
    return frozenset(name for name, entry in ERROR_CODES.items() if entry.retryable)


def describe(code: object) -> tuple[str, ErrorCode, str | None]:
    """Resolve a receipt code for output.

    Returns ``(canonical_name, entry, unknown_raw)``. Unknown values collapse to
    ``INTERNAL_ERROR`` and hand back the original value so callers can surface
    it as ``unknown_code`` instead of silently losing it.
    """
    name = canonical(code)
    entry = ERROR_CODES.get(name) if name else None
    if entry is not None:
        return name, entry, None  # type: ignore[return-value]
    raw = "UNKNOWN" if code is None else str(code)
    return "INTERNAL_ERROR", ERROR_CODES["INTERNAL_ERROR"], raw

