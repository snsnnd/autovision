"""Pluggable Agent adapters (Claude Code ``cc``, Pi ``pi``, OpenCode ``opencode``) with native config inspection."""

from __future__ import annotations

import inspect
import json
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol

DEFAULT_PI_BUNDLE = Path(
    r"D:\vision_work\bin_win64\VisionCLI\pi\.runtime\node_modules\@earendil-works\pi-coding-agent\dist\bundle\cli.js"
)


@dataclass(frozen=True)
class AgentResponse:
    ok: bool
    agent: str
    structured_output: Mapping[str, Any] | None
    raw_text: str
    session_id: str | None = None
    duration_ms: float | None = None
    cost_usd: float | None = None
    error: str | None = None
    diagnostics: Mapping[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "agent": self.agent,
            "structured_output": dict(self.structured_output) if self.structured_output is not None else None,
            "raw_text": self.raw_text,
            "session_id": self.session_id,
            "duration_ms": self.duration_ms,
            "cost_usd": self.cost_usd,
            "error": self.error,
            "diagnostics": dict(self.diagnostics),
        }


class AgentAdapter(Protocol):
    name: str

    def run_json(
        self,
        prompt: str,
        schema: Mapping[str, Any],
        *,
        cwd: Path,
        mcp_server_argv: list[str] | None = None,
        timeout_s: float = 180.0,
    ) -> AgentResponse:
        ...


class ClaudeCodeAgent:
    """Adapter for Claude Code (``claude.cmd -p``) exposing native CLI & settings options."""

    name = "cc"

    def __init__(
        self,
        *,
        model: str | None = None,
        effort: str | None = None,
        permission_mode: str = "bypassPermissions",
        fallback_model: str | None = None,
        autocompact: str | None = None,
        max_budget_usd: str | float | None = None,
        bare: bool = False,
        strict_mcp: bool = True,
        append_system_prompt: str | None = None,
        executable: str | None = None,
    ) -> None:
        self.model = model or None
        self.effort = effort or None
        self.permission_mode = permission_mode or "bypassPermissions"
        self.fallback_model = fallback_model or None
        self.autocompact = autocompact or None
        self.max_budget_usd = str(max_budget_usd).strip() if max_budget_usd not in (None, "") else None
        self.bare = bool(bare)
        self.strict_mcp = bool(strict_mcp)
        self.append_system_prompt = append_system_prompt or None
        self.executable = executable

    def _resolve_exe(self) -> str:
        if self.executable:
            return self.executable
        found = shutil.which("claude.cmd") or shutil.which("claude")
        if not found:
            raise FileNotFoundError("Claude Code CLI (claude / claude.cmd) is not installed on PATH")
        return found

    def run_json(
        self,
        prompt: str,
        schema: Mapping[str, Any],
        *,
        cwd: Path,
        mcp_server_argv: list[str] | None = None,
        timeout_s: float = 180.0,
    ) -> AgentResponse:
        exe = self._resolve_exe()
        schema_str = json.dumps(dict(schema), ensure_ascii=False, separators=(",", ":"))
        cmd = [
            exe,
            "-p",
            "--output-format",
            "json",
            "--json-schema",
            schema_str,
            "--tools",
            "",
            "--no-session-persistence",
            "--permission-mode",
            self.permission_mode,
        ]
        if self.model:
            cmd.extend(["--model", self.model])
        if self.effort:
            cmd.extend(["--effort", self.effort])
        if self.fallback_model:
            cmd.extend(["--fallback-model", self.fallback_model])
        if self.autocompact:
            cmd.extend(["--autocompact", self.autocompact])
        if self.max_budget_usd:
            cmd.extend(["--max-budget-usd", self.max_budget_usd])
        if self.bare:
            cmd.append("--bare")
        if self.append_system_prompt:
            cmd.extend(["--append-system-prompt", self.append_system_prompt])

        mcp_tmp: Path | None = None
        if mcp_server_argv:
            mcp_cfg = {
                "mcpServers": {
                    "vision_harness": {
                        "command": mcp_server_argv[0],
                        "args": mcp_server_argv[1:],
                    }
                }
            }
            with tempfile.NamedTemporaryFile("w", suffix=".json", encoding="utf-8", delete=False) as f:
                json.dump(mcp_cfg, f, ensure_ascii=False)
                mcp_tmp = Path(f.name)
            if self.strict_mcp:
                cmd.append("--strict-mcp-config")
            cmd.extend([
                "--mcp-config",
                str(mcp_tmp),
                "--allowedTools",
                "mcp__vision_harness__*",
            ])
        elif self.strict_mcp:
            cmd.append("--strict-mcp-config")

        started = time.monotonic()
        try:
            # Pass prompt via stdin so Windows .cmd wrappers never split/truncate at newlines.
            proc = subprocess.run(
                cmd,
                cwd=str(cwd),
                input=prompt,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_s,
                shell=False,
            )
        except subprocess.TimeoutExpired:
            return AgentResponse(
                ok=False,
                agent=self.name,
                structured_output=None,
                raw_text="",
                duration_ms=round((time.monotonic() - started) * 1000.0, 2),
                error=f"Claude Code timed out after {timeout_s}s",
            )
        finally:
            if mcp_tmp is not None:
                mcp_tmp.unlink(missing_ok=True)

        duration_ms = round((time.monotonic() - started) * 1000.0, 2)
        if proc.returncode != 0:
            err_msg = (proc.stderr or proc.stdout or f"claude exited {proc.returncode}").strip()
            return AgentResponse(
                ok=False,
                agent=self.name,
                structured_output=None,
                raw_text=proc.stdout,
                duration_ms=duration_ms,
                error=err_msg,
            )

        try:
            env = json.loads(proc.stdout)
        except ValueError:
            parsed = _extract_json_object(proc.stdout)
            return AgentResponse(
                ok=isinstance(parsed, Mapping),
                agent=self.name,
                structured_output=parsed if isinstance(parsed, Mapping) else None,
                raw_text=proc.stdout,
                duration_ms=duration_ms,
                error=None if isinstance(parsed, Mapping) else "non-JSON stdout from Claude Code",
            )

        structured = env.get("structured_output")
        if structured is None and isinstance(env.get("result"), str):
            structured = _extract_json_object(env["result"])
        is_err = bool(env.get("is_error"))
        return AgentResponse(
            ok=not is_err and isinstance(structured, Mapping),
            agent=self.name,
            structured_output=structured if isinstance(structured, Mapping) else None,
            raw_text=str(env.get("result") or proc.stdout),
            session_id=env.get("session_id"),
            duration_ms=float(env.get("duration_ms") or duration_ms),
            cost_usd=env.get("total_cost_usd"),
            error=env.get("result") if is_err else None,
            diagnostics={"subtype": env.get("subtype"), "num_turns": env.get("num_turns")},
        )


class PiAgent:
    """Adapter for Pi coding agent over LF-delimited JSONL RPC."""

    name = "pi"

    def __init__(
        self,
        *,
        bundle_path: str | Path | None = None,
        provider: str | None = None,
        model: str | None = None,
        thinking: str = "low",
        offline: bool = False,
        tools: str = "read",
        agent_dir: str | None = None,
        append_system_prompt: str | None = None,
    ) -> None:
        self.bundle_path = Path(bundle_path) if bundle_path else DEFAULT_PI_BUNDLE
        self.provider = provider or None
        self.model = model or None
        self.thinking = thinking or "low"
        self.offline = bool(offline)
        self.tools = tools or "read"
        self.agent_dir = agent_dir or None
        self.append_system_prompt = append_system_prompt or None

    def run_json(
        self,
        prompt: str,
        schema: Mapping[str, Any],
        *,
        cwd: Path,
        mcp_server_argv: list[str] | None = None,
        timeout_s: float = 180.0,
    ) -> AgentResponse:
        if not self.bundle_path.is_file():
            raise FileNotFoundError(f"Pi bundle not found: {self.bundle_path}")
        node = shutil.which("node")
        if not node:
            raise FileNotFoundError("node is required to run Pi RPC")

        full_prompt = (
            f"{prompt}\n\n"
            f"Return ONLY a single valid JSON object matching this JSON Schema (no markdown fences):\n"
            f"{json.dumps(dict(schema), ensure_ascii=False)}"
        )
        cmd = [
            node,
            str(self.bundle_path),
            "--mode",
            "rpc",
            "--no-session",
            "--approve",
            "--thinking",
            self.thinking,
            "--tools",
            self.tools,
        ]
        if self.provider:
            cmd.extend(["--provider", self.provider])
        if self.model:
            cmd.extend(["--model", self.model])
        if self.offline:
            cmd.append("--offline")
        if self.agent_dir:
            cmd.extend(["--agent-dir", self.agent_dir])
        if self.append_system_prompt:
            cmd.extend(["--append-system-prompt", self.append_system_prompt])

        started = time.monotonic()
        proc = subprocess.Popen(
            cmd,
            cwd=str(cwd),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            shell=False,
        )
        records: queue.Queue[dict[str, Any] | None] = queue.Queue()

        def reader() -> None:
            assert proc.stdout is not None
            for raw in iter(proc.stdout.readline, b""):
                line = raw.rstrip(b"\r\n")
                if not line:
                    continue
                try:
                    obj = json.loads(line.decode("utf-8"))
                    if isinstance(obj, dict):
                        records.put(obj)
                except (UnicodeDecodeError, ValueError):
                    continue
            records.put(None)

        threading.Thread(target=reader, daemon=True).start()
        assistant_chunks: list[str] = []
        try:
            assert proc.stdin is not None
            req_id = uuid.uuid4().hex
            proc.stdin.write(
                (json.dumps({"id": req_id, "type": "prompt", "message": full_prompt}, ensure_ascii=False) + "\n").encode("utf-8")
            )
            proc.stdin.flush()
            deadline = time.monotonic() + timeout_s
            while True:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise TimeoutError(f"Pi RPC timed out after {timeout_s}s")
                rec = records.get(timeout=rem)
                if rec is None:
                    break
                if rec.get("type") == "response" and rec.get("id") == req_id and not rec.get("success"):
                    return AgentResponse(
                        ok=False,
                        agent=self.name,
                        structured_output=None,
                        raw_text="",
                        duration_ms=round((time.monotonic() - started) * 1000.0, 2),
                        error=str(rec.get("error") or "Pi RPC prompt failed"),
                    )
                if rec.get("type") == "message_update":
                    delta = (rec.get("assistantMessageEvent") or {}).get("delta")
                    if isinstance(delta, str):
                        assistant_chunks.append(delta)
                if rec.get("type") == "agent_settled":
                    break
        except Exception as exc:
            return AgentResponse(
                ok=False,
                agent=self.name,
                structured_output=None,
                raw_text="".join(assistant_chunks),
                duration_ms=round((time.monotonic() - started) * 1000.0, 2),
                error=str(exc),
            )
        finally:
            try:
                if proc.stdin:
                    proc.stdin.close()
                proc.wait(timeout=3.0)
            except Exception:
                proc.kill()

        text = "".join(assistant_chunks)
        parsed = _extract_json_object(text)
        return AgentResponse(
            ok=isinstance(parsed, Mapping),
            agent=self.name,
            structured_output=parsed if isinstance(parsed, Mapping) else None,
            raw_text=text,
            duration_ms=round((time.monotonic() - started) * 1000.0, 2),
            error=None if isinstance(parsed, Mapping) else "Pi output did not contain valid JSON",
        )


class OpenCodeAgent:
    """Adapter for OpenCode CLI (``opencode run --format json``)."""

    name = "opencode"

    def __init__(self, *, model: str | None = None, executable: str | None = None) -> None:
        self.model = model or None
        self.executable = executable or None

    def _resolve_exe(self) -> str:
        if self.executable:
            return self.executable
        found = shutil.which("opencode.cmd") or shutil.which("opencode")
        if not found:
            raise FileNotFoundError("OpenCode CLI (opencode) is not installed on PATH")
        return found

    def run_json(
        self,
        prompt: str,
        schema: Mapping[str, Any],
        *,
        cwd: Path,
        mcp_server_argv: list[str] | None = None,
        timeout_s: float = 180.0,
    ) -> AgentResponse:
        exe = self._resolve_exe()
        full_prompt = (
            f"{prompt}\n\n"
            f"Return ONLY a valid JSON object matching this JSON Schema:\n"
            f"{json.dumps(dict(schema), ensure_ascii=False)}"
        )
        cmd = [exe, "run", "--format", "json"]
        if self.model:
            cmd.extend(["--model", self.model])
        cmd.append(full_prompt)

        started = time.monotonic()
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(cwd),
                input=prompt,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_s,
                shell=False,
            )
        except subprocess.TimeoutExpired:
            return AgentResponse(
                ok=False,
                agent=self.name,
                structured_output=None,
                raw_text="",
                duration_ms=round((time.monotonic() - started) * 1000.0, 2),
                error=f"OpenCode timed out after {timeout_s}s",
            )

        duration_ms = round((time.monotonic() - started) * 1000.0, 2)
        if proc.returncode != 0:
            return AgentResponse(
                ok=False,
                agent=self.name,
                structured_output=None,
                raw_text=proc.stdout,
                duration_ms=duration_ms,
                error=(proc.stderr or proc.stdout or f"opencode exited {proc.returncode}").strip(),
            )
        parsed = _extract_json_object(proc.stdout)
        return AgentResponse(
            ok=isinstance(parsed, Mapping),
            agent=self.name,
            structured_output=parsed if isinstance(parsed, Mapping) else None,
            raw_text=proc.stdout,
            duration_ms=duration_ms,
            error=None if isinstance(parsed, Mapping) else "OpenCode output did not contain valid JSON",
        )


class AgentRegistry:
    """Factory registry for swappable coding agents."""

    def __init__(self) -> None:
        self._factories: dict[str, Callable[..., AgentAdapter]] = {
            "cc": ClaudeCodeAgent,
            "claude": ClaudeCodeAgent,
            "pi": PiAgent,
            "opencode": OpenCodeAgent,
        }

    def register(self, name: str, factory: Callable[..., AgentAdapter]) -> None:
        self._factories[name.lower()] = factory

    def create(self, name: str = "cc", **kwargs: Any) -> AgentAdapter:
        key = name.strip().lower()
        if key not in self._factories:
            raise ValueError(f"unsupported agent {name!r}; available: {', '.join(sorted(self._factories))}")
        factory = self._factories[key]
        sig = inspect.signature(factory)
        accepts_var = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
        filtered = {
            k: v
            for k, v in kwargs.items()
            if (accepts_var or k in sig.parameters) and v not in (None, "")
        }
        return factory(**filtered)

    def available(self) -> list[str]:
        return sorted(self._factories)


def _claude_settings_path() -> Path:
    return Path.home() / ".claude" / "settings.json"


def _read_claude_native() -> dict[str, Any]:
    path = _claude_settings_path()
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _load_saved_agent_configs(state_dir: Path | None) -> dict[str, dict[str, Any]]:
    if state_dir is None:
        return {}
    cfg_path = Path(state_dir) / "agent_configs.json"
    if not cfg_path.is_file():
        return {}
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def inspect_agents(state_dir: Path | None = None) -> dict[str, Any]:
    """Inspect underlying cc/pi/opencode binaries, safe native settings, and all configurable fields."""
    saved = _load_saved_agent_configs(state_dir)

    # 1. Claude Code
    cc_exe = shutil.which("claude.cmd") or shutil.which("claude")
    cc_native = _read_claude_native()
    cc_model = str(cc_native.get("model") or "")
    cc_perm = str(((cc_native.get("permissions") or {}).get("defaultMode")) or "bypassPermissions")
    cc_ms = cc_native.get("modelSettings") or {}
    cc_env = cc_native.get("env") or {}
    cc_model_choices = [m for m in [
        cc_model,
        *list(cc_ms.keys()),
        *[str(cc_env.get(k) or "") for k in (
            "ANTHROPIC_DEFAULT_SONNET_MODEL",
            "ANTHROPIC_DEFAULT_OPUS_MODEL",
            "ANTHROPIC_DEFAULT_HAIKU_MODEL",
            "ANTHROPIC_DEFAULT_FABLE_MODEL",
        )],
        "sonnet",
        "opus",
        "haiku",
    ] if m]
    cc_model_choices = list(dict.fromkeys(cc_model_choices))
    cc_effort_native = ""
    base_model_key = cc_model.split("[", 1)[0]
    if isinstance(cc_ms.get(base_model_key), dict):
        cc_effort_native = str(cc_ms[base_model_key].get("effortLevel") or "")
    cc_saved = dict(saved.get("cc") or {})

    # 2. Pi Coding Agent
    pi_node = shutil.which("node")
    pi_bundle_ok = DEFAULT_PI_BUNDLE.is_file()
    pi_saved = dict(saved.get("pi") or {})

    # 3. OpenCode
    oc_exe = shutil.which("opencode.cmd") or shutil.which("opencode")
    oc_saved = dict(saved.get("opencode") or {})

    agents = {
        "cc": {
            "id": "cc",
            "label": "Claude Code (cc)",
            "installed": bool(cc_exe),
            "executable": cc_exe,
            "native_config_path": str(_claude_settings_path()),
            "native_summary": {
                "model": cc_model or "(系统默认)",
                "permission_mode": cc_perm,
                "effort": cc_effort_native or "(默认)",
                "plugins": [k for k, v in (cc_native.get("enabledPlugins") or {}).items() if v],
            },
            "saved_overrides": cc_saved,
            "fields": [
                {
                    "key": "model",
                    "label": "模型 (--model)",
                    "type": "combobox",
                    "options": cc_model_choices,
                    "native_default": cc_model,
                    "value": cc_saved.get("model", ""),
                    "placeholder": f"继承原生: {cc_model or '默认'}",
                    "quick_bar": True,
                },
                {
                    "key": "effort",
                    "label": "推理深度 (--effort)",
                    "type": "select",
                    "options": ["", "low", "medium", "high", "xhigh", "max"],
                    "native_default": cc_effort_native,
                    "value": cc_saved.get("effort", ""),
                    "quick_bar": True,
                },
                {
                    "key": "permission_mode",
                    "label": "权限模式 (--permission-mode)",
                    "type": "select",
                    "options": ["bypassPermissions", "acceptEdits", "auto", "dontAsk", "manual", "plan"],
                    "native_default": cc_perm,
                    "value": cc_saved.get("permission_mode", cc_perm),
                },
                {
                    "key": "fallback_model",
                    "label": "回退模型 (--fallback-model)",
                    "type": "text",
                    "native_default": "",
                    "value": cc_saved.get("fallback_model", ""),
                    "placeholder": "如 sonnet,haiku",
                },
                {
                    "key": "autocompact",
                    "label": "自动压缩窗口 (--autocompact)",
                    "type": "text",
                    "native_default": "",
                    "value": cc_saved.get("autocompact", ""),
                    "placeholder": "auto 或 200k",
                },
                {
                    "key": "max_budget_usd",
                    "label": "单次预算上限 USD (--max-budget-usd)",
                    "type": "text",
                    "native_default": "",
                    "value": cc_saved.get("max_budget_usd", ""),
                    "placeholder": "可选，如 1.5",
                },
                {
                    "key": "timeout_s",
                    "label": "单轮规划超时 (秒)",
                    "type": "number",
                    "native_default": 180,
                    "value": cc_saved.get("timeout_s", 180),
                },
                {
                    "key": "strict_mcp",
                    "label": "严格隔离只读 MCP (--strict-mcp-config)",
                    "type": "boolean",
                    "native_default": True,
                    "value": cc_saved.get("strict_mcp", True),
                },
                {
                    "key": "bare",
                    "label": "极简模式跳过插件/hooks (--bare)",
                    "type": "boolean",
                    "native_default": False,
                    "value": cc_saved.get("bare", False),
                },
                {
                    "key": "append_system_prompt",
                    "label": "附加系统提示词 (--append-system-prompt)",
                    "type": "textarea",
                    "native_default": "",
                    "value": cc_saved.get("append_system_prompt", ""),
                },
            ],
        },
        "pi": {
            "id": "pi",
            "label": "Pi 智能体 (pi)",
            "installed": bool(pi_node and pi_bundle_ok),
            "executable": str(DEFAULT_PI_BUNDLE) if pi_bundle_ok else None,
            "native_config_path": str(Path.home() / ".pi"),
            "native_summary": {"node": bool(pi_node), "bundle_exists": pi_bundle_ok},
            "saved_overrides": pi_saved,
            "fields": [
                {
                    "key": "provider",
                    "label": "服务商 (--provider)",
                    "type": "text",
                    "native_default": "",
                    "value": pi_saved.get("provider", ""),
                    "placeholder": "如 openai / deepseek / anthropic",
                },
                {
                    "key": "model",
                    "label": "模型 (--model)",
                    "type": "text",
                    "native_default": "",
                    "value": pi_saved.get("model", ""),
                    "placeholder": "provider/model-id",
                    "quick_bar": True,
                },
                {
                    "key": "thinking",
                    "label": "思考深度 (--thinking)",
                    "type": "select",
                    "options": ["off", "minimal", "low", "medium", "high", "xhigh", "max"],
                    "native_default": "low",
                    "value": pi_saved.get("thinking", "low"),
                    "quick_bar": True,
                },
                {
                    "key": "tools",
                    "label": "工具白名单 (--tools)",
                    "type": "text",
                    "native_default": "read",
                    "value": pi_saved.get("tools", "read"),
                },
                {
                    "key": "offline",
                    "label": "离线模式禁网 (--offline)",
                    "type": "boolean",
                    "native_default": False,
                    "value": pi_saved.get("offline", False),
                },
                {
                    "key": "agent_dir",
                    "label": "Pi 配置目录 (--agent-dir)",
                    "type": "text",
                    "native_default": "",
                    "value": pi_saved.get("agent_dir", ""),
                },
                {
                    "key": "timeout_s",
                    "label": "单轮规划超时 (秒)",
                    "type": "number",
                    "native_default": 180,
                    "value": pi_saved.get("timeout_s", 180),
                },
                {
                    "key": "append_system_prompt",
                    "label": "附加系统提示词 (--append-system-prompt)",
                    "type": "textarea",
                    "native_default": "",
                    "value": pi_saved.get("append_system_prompt", ""),
                },
            ],
        },
        "opencode": {
            "id": "opencode",
            "label": "OpenCode (opencode)",
            "installed": bool(oc_exe),
            "executable": oc_exe,
            "native_config_path": str(Path.home() / ".config" / "opencode"),
            "native_summary": {"installed": bool(oc_exe)},
            "saved_overrides": oc_saved,
            "fields": [
                {
                    "key": "model",
                    "label": "模型 (--model)",
                    "type": "text",
                    "native_default": "",
                    "value": oc_saved.get("model", ""),
                    "placeholder": "provider/model",
                    "quick_bar": True,
                },
                {
                    "key": "executable",
                    "label": "可执行文件路径",
                    "type": "text",
                    "native_default": oc_exe or "",
                    "value": oc_saved.get("executable", ""),
                },
                {
                    "key": "timeout_s",
                    "label": "单轮规划超时 (秒)",
                    "type": "number",
                    "native_default": 180,
                    "value": oc_saved.get("timeout_s", 180),
                },
            ],
        },
    }
    return {"default_agent": str(saved.get("default_agent") or "cc"), "agents": agents}


def save_agent_configs(
    state_dir: Path,
    agent_id: str,
    values: Mapping[str, Any],
    *,
    default_agent: str | None = None,
    sync_native: bool = False,
) -> dict[str, Any]:
    """Persist per-agent workbench options in state_dir/agent_configs.json and optionally sync native settings."""
    cfg_path = Path(state_dir) / "agent_configs.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    current = _load_saved_agent_configs(state_dir)
    if default_agent:
        current["default_agent"] = default_agent
    cleaned = {str(k): v for k, v in values.items() if v is not None}
    current[agent_id] = cleaned
    cfg_path.write_text(json.dumps(current, ensure_ascii=False, indent=2), encoding="utf-8")

    native_synced = False
    if sync_native and agent_id == "cc":
        claude_path = _claude_settings_path()
        if claude_path.is_file():
            native = _read_claude_native()
            if values.get("model"):
                native["model"] = str(values["model"])
            if values.get("permission_mode"):
                native.setdefault("permissions", {})["defaultMode"] = str(values["permission_mode"])
            if values.get("effort"):
                model_key = str(native.get("model") or "deepseek-flash").split("[", 1)[0]
                native.setdefault("modelSettings", {}).setdefault(model_key, {})["effortLevel"] = str(values["effort"])
            claude_path.write_text(json.dumps(native, ensure_ascii=False, indent=2), encoding="utf-8")
            native_synced = True

    return {"ok": True, "native_synced": native_synced, **inspect_agents(state_dir)}


def _extract_json_object(text: str) -> dict[str, Any] | None:
    raw = text.strip()
    if not raw:
        return None
    if raw.startswith("```"):
        lines = raw.splitlines()
        if len(lines) >= 3:
            raw = "\n".join(lines[1:-1]).strip()
    try:
        obj = json.loads(raw)
        if isinstance(obj, dict):
            return obj
    except ValueError:
        pass
    start = raw.find("{")
    end = raw.rfind("}")
    if start >= 0 and end > start:
        try:
            obj = json.loads(raw[start : end + 1])
            if isinstance(obj, dict):
                return obj
        except ValueError:
            pass
    return None
