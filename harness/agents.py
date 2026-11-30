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

HARNESS_DIR = Path(__file__).resolve().parents[1]
BUNDLED_PI_CLI = HARNESS_DIR / "runtime" / "pi" / "cli.js"
DEFAULT_PI_BUNDLE = Path(
    r"D:\vision_work\bin_win64\VisionCLI\pi\.runtime\node_modules\@earendil-works\pi-coding-agent\dist\bundle\cli.js"
)


def resolve_pi_bundle(explicit: str | Path | None = None) -> Path | None:
    """Resolve Pi CLI entrypoint across desktop-bundled runtime, dev repo bundle, or PATH."""
    candidates: list[Path] = []
    if explicit:
        candidates.append(Path(explicit))
    candidates.extend([BUNDLED_PI_CLI, DEFAULT_PI_BUNDLE])
    for cand in candidates:
        if cand.is_file():
            return cand
    found = shutil.which("pi")
    return Path(found) if found else None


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
    """First-class adapter for Pi coding agent over LF-delimited JSONL RPC."""

    name = "pi"

    def __init__(
        self,
        *,
        bundle_path: str | Path | None = None,
        provider: str | None = None,
        model: str | None = None,
        models_cycle: str | None = None,
        api_key: str | None = None,
        thinking: str = "low",
        offline: bool = False,
        tools: str = "read",
        exclude_tools: str | None = None,
        no_builtin_tools: bool = False,
        agent_dir: str | None = None,
        session_dir: str | Path | None = None,
        session_id: str | None = None,
        session_mode: str = "ephemeral",
        enable_skills: bool = True,
        skill_path: str | Path | None = None,
        enable_mcp: bool = True,
        enable_extensions: bool = True,
        extension_paths: list[str] | str | None = None,
        no_context_files: bool = False,
        no_prompt_templates: bool = False,
        verbose: bool = False,
        http_proxy: str | None = None,
        system_prompt: str | None = None,
        append_system_prompt: str | None = None,
        **_: Any,
    ) -> None:
        resolved = resolve_pi_bundle(bundle_path)
        self.bundle_path = Path(bundle_path) if bundle_path else (resolved or DEFAULT_PI_BUNDLE)
        self.provider = provider or None
        self.model = model or None
        self.models_cycle = models_cycle or None
        self.api_key = api_key or None
        self.thinking = thinking or "low"
        self.offline = bool(offline)
        self.tools = tools or "read"
        self.exclude_tools = exclude_tools or None
        self.no_builtin_tools = bool(no_builtin_tools)
        self.agent_dir = agent_dir or None
        self.session_dir = str(session_dir) if session_dir else None
        self.session_id = session_id or None
        self.session_mode = session_mode or "ephemeral"
        self.enable_skills = bool(enable_skills)
        self.skill_path = str(skill_path) if skill_path else None
        self.enable_mcp = bool(enable_mcp)
        self.enable_extensions = bool(enable_extensions)
        if isinstance(extension_paths, str):
            self.extension_paths = [x.strip() for x in extension_paths.split(",") if x.strip()]
        else:
            self.extension_paths = list(extension_paths or [])
        self.no_context_files = bool(no_context_files)
        self.no_prompt_templates = bool(no_prompt_templates)
        self.verbose = bool(verbose)
        self.http_proxy = http_proxy or None
        self.system_prompt = system_prompt or None
        self.append_system_prompt = append_system_prompt or None

    def _build_cmd(self, node: str, cwd: Path, mcp_server_argv: list[str] | None) -> list[str]:
        cmd = [
            node,
            str(self.bundle_path),
            "--mode",
            "rpc",
            "--thinking",
            self.thinking,
            "--tools",
            self.tools,
        ]
        if self.session_mode == "project" and self.session_dir:
            Path(self.session_dir).mkdir(parents=True, exist_ok=True)
            cmd.extend(["--session-dir", self.session_dir])
            if self.session_id:
                cmd.extend(["--session-id", self.session_id])
        else:
            cmd.append("--no-session")

        if self.provider:
            cmd.extend(["--provider", self.provider])
        if self.model:
            cmd.extend(["--model", self.model])
        if self.models_cycle:
            cmd.extend(["--models", self.models_cycle])
        if self.api_key:
            cmd.extend(["--api-key", self.api_key])
        if self.exclude_tools:
            cmd.extend(["--exclude-tools", self.exclude_tools])
        if self.no_builtin_tools:
            cmd.append("--no-builtin-tools")
        if self.offline:
            cmd.append("--offline")
        if self.agent_dir:
            cmd.extend(["--agent-dir", self.agent_dir])
        if self.no_context_files:
            cmd.append("--no-context-files")
        if self.no_prompt_templates:
            cmd.append("--no-prompt-templates")
        if self.verbose:
            cmd.append("--verbose")
        if not self.enable_mcp:
            cmd.append("--no-mcp")

        if self.enable_skills:
            skill_target = Path(self.skill_path) if self.skill_path else (cwd / "skills" / "vcli" / "SKILL.md")
            if skill_target.exists():
                cmd.extend(["--skill", str(skill_target)])
        else:
            cmd.append("--no-skills")

        if self.enable_extensions:
            default_ext = cwd / ".pi" / "extensions" / "vision_cli.ts"
            ext_list = list(self.extension_paths)
            if not ext_list and default_ext.is_file():
                ext_list.append(str(default_ext))
            for ext in ext_list:
                cmd.extend(["--extension", ext])
        else:
            cmd.append("--no-extensions")

        if self.system_prompt:
            cmd.extend(["--system-prompt", self.system_prompt])
        if self.append_system_prompt:
            cmd.extend(["--append-system-prompt", self.append_system_prompt])
        return cmd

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
        cmd = self._build_cmd(node, cwd, mcp_server_argv)
        env = os.environ.copy()
        env.setdefault("VISIONCLI_ROOT", str(cwd))
        env.setdefault("VISIONCLI_PYTHON", sys.executable)
        if self.http_proxy:
            env["HTTP_PROXY"] = self.http_proxy
            env["HTTPS_PROXY"] = self.http_proxy

        started = time.monotonic()
        proc = subprocess.Popen(
            cmd,
            cwd=str(cwd),
            env=env,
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

    def create(self, name: str = "pi", **kwargs: Any) -> AgentAdapter:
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


def runtime_agent_options(state_dir: Path, agent_id: str = "pi") -> dict[str, Any]:
    """Load saved runtime options for agent invocation (including secrets for CLI execution)."""
    raw = _load_saved_agent_configs(state_dir).get(agent_id)
    return dict(raw) if isinstance(raw, Mapping) else {}


def _pi_agent_dir(explicit: str | None = None) -> Path:
    if explicit and explicit.strip():
        return Path(explicit.strip())
    return Path.home() / ".pi" / "agent"


def _read_pi_native(agent_dir: str | None = None) -> dict[str, Any]:
    adir = _pi_agent_dir(agent_dir)
    models_file = adir / "models-store.json"
    auth_file = adir / "auth.json"
    providers: list[str] = []
    model_choices: list[str] = []
    if models_file.is_file():
        try:
            raw = json.loads(models_file.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for prov, pinfo in raw.items():
                    providers.append(str(prov))
                    mods = (pinfo or {}).get("models") if isinstance(pinfo, dict) else {}
                    if isinstance(mods, dict):
                        for mid in list(mods.keys())[:20]:
                            model_choices.append(f"{prov}/{mid}")
                    elif isinstance(mods, list):
                        for m in mods[:20]:
                            if isinstance(m, dict) and m.get("id"):
                                model_choices.append(f"{prov}/{m['id']}")
        except Exception:
            pass
    auth_providers: list[str] = []
    if auth_file.is_file():
        try:
            araw = json.loads(auth_file.read_text(encoding="utf-8"))
            if isinstance(araw, dict):
                # Expose ONLY configured provider names, never secrets!
                auth_providers = [str(k) for k, v in araw.items() if v]
        except Exception:
            pass
    settings_file = adir / "settings.json"
    native_settings: dict[str, Any] = {}
    if settings_file.is_file():
        try:
            sraw = json.loads(settings_file.read_text(encoding="utf-8"))
            if isinstance(sraw, dict):
                native_settings = sraw
        except Exception:
            pass
    return {
        "agent_dir": str(adir),
        "providers": providers,
        "models": model_choices,
        "auth_providers": auth_providers,
        "settings": native_settings,
    }


def inspect_agents(state_dir: Path | None = None, *, include_legacy: bool = False) -> dict[str, Any]:
    """Inspect bundled Pi runtime, native models/auth status, and full Pi capabilities."""
    saved = _load_saved_agent_configs(state_dir)
    pi_saved = dict(saved.get("pi") or {})
    # Never echo raw stored API key back to UI; replace with boolean indicator
    pi_has_saved_key = bool(pi_saved.get("api_key"))
    pi_safe_saved = {k: ("" if k == "api_key" else v) for k, v in pi_saved.items()}

    pi_node = shutil.which("node")
    resolved_bundle = resolve_pi_bundle(pi_safe_saved.get("bundle_path") or None)
    pi_bundle_ok = bool(resolved_bundle and resolved_bundle.is_file())
    pi_native = _read_pi_native(pi_safe_saved.get("agent_dir") or None)
    ns = pi_native.get("settings") or {}
    comp = ns.get("compaction") if isinstance(ns.get("compaction"), dict) else {}
    retry_cfg = ns.get("retry") if isinstance(ns.get("retry"), dict) else {}
    ext_ready = (HARNESS_DIR / ".pi" / "extensions" / "vision_cli.ts").is_file()
    skill_ready = (HARNESS_DIR / "skills" / "vcli" / "SKILL.md").is_file()

    agents: dict[str, Any] = {
        "pi": {
            "id": "pi",
            "label": "Pi 智能体引擎 (内置打包可发布)",
            "installed": bool(pi_node and pi_bundle_ok),
            "executable": str(resolved_bundle) if pi_bundle_ok else None,
            "native_config_path": pi_native["agent_dir"],
            "native_summary": {
                "node": bool(pi_node),
                "bundle_exists": pi_bundle_ok,
                "bundled_desktop_ready": BUNDLED_PI_CLI.is_file() or pi_bundle_ok,
                "vision_extension": ext_ready,
                "vision_skills": skill_ready,
                "providers": pi_native["providers"],
                "models": pi_native["models"],
                "auth_ready": bool(pi_native["auth_providers"] or pi_has_saved_key),
                "auth_providers": pi_native["auth_providers"],
                "settings_loaded": bool(ns),
            },
            "saved_overrides": pi_safe_saved,
            "fields": [
                # --- 模型与推理 ---
                {
                    "key": "provider",
                    "group": "模型与推理",
                    "label": "模型服务商 (--provider)",
                    "type": "combobox",
                    "options": pi_native["providers"] or ["deepseek", "anthropic", "openai"],
                    "native_default": str(ns.get("defaultProvider") or ""),
                    "value": pi_safe_saved.get("provider", ""),
                    "placeholder": "如 deepseek / anthropic",
                },
                {
                    "key": "model",
                    "group": "模型与推理",
                    "label": "默认模型 (--model)",
                    "type": "combobox",
                    "options": pi_native["models"],
                    "native_default": str(ns.get("defaultModel") or (pi_native["models"][0] if pi_native["models"] else "")),
                    "value": pi_safe_saved.get("model", ""),
                    "placeholder": "如 deepseek/deepseek-flash",
                    "quick_bar": True,
                },
                {
                    "key": "models_cycle",
                    "group": "模型与推理",
                    "label": "可切换模型列表 (--models / enabledModels)",
                    "type": "text",
                    "native_default": ",".join(ns.get("enabledModels") or []) if isinstance(ns.get("enabledModels"), list) else "",
                    "value": pi_safe_saved.get("models_cycle", ""),
                    "placeholder": "可选，逗号分隔，如 deepseek/*,*sonnet*",
                },
                {
                    "key": "thinking",
                    "group": "模型与推理",
                    "label": "思考深度 (--thinking)",
                    "type": "select",
                    "options": ["off", "minimal", "low", "medium", "high", "xhigh", "max"],
                    "native_default": str(ns.get("defaultThinkingLevel") or "low"),
                    "value": pi_safe_saved.get("thinking", "low"),
                    "quick_bar": True,
                },
                {
                    "key": "api_key",
                    "group": "模型与推理",
                    "label": "API Key (--api-key，仅写入不回显)",
                    "type": "password",
                    "native_default": "",
                    "value": "",
                    "placeholder": "已配置密钥（留空保持不变）" if (pi_has_saved_key or pi_native["auth_providers"]) else "输入服务商 API Key",
                },
                # --- 工具与扩展能力 ---
                {
                    "key": "tools",
                    "group": "工具与扩展能力",
                    "label": "内置工具白名单 (--tools / defaultTools)",
                    "type": "text",
                    "native_default": "read",
                    "value": pi_safe_saved.get("tools", "read"),
                    "placeholder": "read 或 read,bash,powershell,edit,write,grep,find,ls",
                },
                {
                    "key": "exclude_tools",
                    "group": "工具与扩展能力",
                    "label": "禁用工具黑名单 (--exclude-tools)",
                    "type": "text",
                    "native_default": "",
                    "value": pi_safe_saved.get("exclude_tools", ""),
                    "placeholder": "可选，逗号分隔",
                },
                {
                    "key": "codemode_mode",
                    "group": "工具与扩展能力",
                    "label": "Codemode 模式 (codemode.mode)",
                    "type": "select",
                    "options": ["on", "only"],
                    "native_default": str((ns.get("codemode") or {}).get("mode") or "on"),
                    "value": pi_safe_saved.get("codemode_mode", (ns.get("codemode") or {}).get("mode", "on")),
                },
                {
                    "key": "enable_skills",
                    "group": "工具与扩展能力",
                    "label": "自动注入 VisionCLI Skills (--skill)",
                    "type": "boolean",
                    "native_default": True,
                    "value": pi_safe_saved.get("enable_skills", True),
                },
                {
                    "key": "enable_extensions",
                    "group": "工具与扩展能力",
                    "label": "加载原生 VisionCLI Pi 扩展 (--extension)",
                    "type": "boolean",
                    "native_default": True,
                    "value": pi_safe_saved.get("enable_extensions", True),
                },
                {
                    "key": "enable_mcp",
                    "group": "工具与扩展能力",
                    "label": "启用 Pi 内置 MCP 协议 (--no-mcp 反选)",
                    "type": "boolean",
                    "native_default": True,
                    "value": pi_safe_saved.get("enable_mcp", True),
                },
                {
                    "key": "no_builtin_tools",
                    "group": "工具与扩展能力",
                    "label": "仅允许扩展工具，禁用内置文件/命令工具 (--no-builtin-tools)",
                    "type": "boolean",
                    "native_default": False,
                    "value": pi_safe_saved.get("no_builtin_tools", False),
                },
                # --- 上下文压缩与网络重试 ---
                {
                    "key": "compaction_enabled",
                    "group": "上下文压缩与网络重试",
                    "label": "启用自动上下文压缩 (compaction.enabled)",
                    "type": "boolean",
                    "native_default": bool(comp.get("enabled", True)),
                    "value": pi_safe_saved.get("compaction_enabled", comp.get("enabled", True)),
                },
                {
                    "key": "compaction_reserve_tokens",
                    "group": "上下文压缩与网络重试",
                    "label": "压缩触发保留 Token (compaction.reserveTokens)",
                    "type": "number",
                    "native_default": int(comp.get("reserveTokens", 16384)),
                    "value": pi_safe_saved.get("compaction_reserve_tokens", comp.get("reserveTokens", 16384)),
                },
                {
                    "key": "retry_enabled",
                    "group": "上下文压缩与网络重试",
                    "label": "启用瞬断自动重试 (retry.enabled)",
                    "type": "boolean",
                    "native_default": bool(retry_cfg.get("enabled", True)),
                    "value": pi_safe_saved.get("retry_enabled", retry_cfg.get("enabled", True)),
                },
                {
                    "key": "retry_max_retries",
                    "group": "上下文压缩与网络重试",
                    "label": "最大自动重试次数 (retry.maxRetries)",
                    "type": "number",
                    "native_default": int(retry_cfg.get("maxRetries", 3)),
                    "value": pi_safe_saved.get("retry_max_retries", retry_cfg.get("maxRetries", 3)),
                },
                {
                    "key": "transport",
                    "group": "上下文压缩与网络重试",
                    "label": "流式传输协议 (transport)",
                    "type": "select",
                    "options": ["auto", "sse", "websocket", "websocket-cached"],
                    "native_default": str(ns.get("transport") or "auto"),
                    "value": pi_safe_saved.get("transport", ns.get("transport", "auto")),
                },
                {
                    "key": "cache_warming",
                    "group": "上下文压缩与网络重试",
                    "label": "提示词缓存预热 (cacheWarming)",
                    "type": "select",
                    "options": ["idle", "streaming", "off"],
                    "native_default": str(ns.get("cacheWarming") or "idle"),
                    "value": pi_safe_saved.get("cache_warming", ns.get("cacheWarming", "idle")),
                },
                {
                    "key": "http_proxy",
                    "group": "上下文压缩与网络重试",
                    "label": "HTTP 代理地址 (httpProxy / HTTP_PROXY)",
                    "type": "text",
                    "native_default": str(ns.get("httpProxy") or ""),
                    "value": pi_safe_saved.get("http_proxy", ns.get("httpProxy", "")),
                    "placeholder": "可选，如 http://127.0.0.1:7890",
                },
                {
                    "key": "offline",
                    "group": "上下文压缩与网络重试",
                    "label": "离线模式禁网 (--offline)",
                    "type": "boolean",
                    "native_default": False,
                    "value": pi_safe_saved.get("offline", False),
                },
                # --- 会话、路径与提示词 ---
                {
                    "key": "session_mode",
                    "group": "会话、路径与提示词",
                    "label": "会话模式 (--session-dir / --no-session)",
                    "type": "select",
                    "options": ["ephemeral", "project"],
                    "native_default": "ephemeral",
                    "value": pi_safe_saved.get("session_mode", "ephemeral"),
                },
                {
                    "key": "timeout_s",
                    "group": "会话、路径与提示词",
                    "label": "单轮执行超时 (秒)",
                    "type": "number",
                    "native_default": 180,
                    "value": pi_safe_saved.get("timeout_s", 180),
                },
                {
                    "key": "bundle_path",
                    "group": "会话、路径与提示词",
                    "label": "Pi 内核入口 (桌面打包路径)",
                    "type": "text",
                    "native_default": str(resolved_bundle or DEFAULT_PI_BUNDLE),
                    "value": pi_safe_saved.get("bundle_path", ""),
                },
                {
                    "key": "agent_dir",
                    "group": "会话、路径与提示词",
                    "label": "Pi 配置目录 (--agent-dir)",
                    "type": "text",
                    "native_default": pi_native["agent_dir"],
                    "value": pi_safe_saved.get("agent_dir", ""),
                },
                {
                    "key": "images_auto_resize",
                    "group": "会话、路径与提示词",
                    "label": "发送模型前自动缩放超大图 (images.autoResize)",
                    "type": "boolean",
                    "native_default": bool((ns.get("images") or {}).get("autoResize", True)),
                    "value": pi_safe_saved.get("images_auto_resize", (ns.get("images") or {}).get("autoResize", True)),
                },
                {
                    "key": "no_context_files",
                    "group": "会话、路径与提示词",
                    "label": "忽略项目 AGENTS/CLAUDE 上下文 (--no-context-files)",
                    "type": "boolean",
                    "native_default": False,
                    "value": pi_safe_saved.get("no_context_files", False),
                },
                {
                    "key": "no_prompt_templates",
                    "group": "会话、路径与提示词",
                    "label": "禁用原生 Prompt 模板扫描 (--no-prompt-templates)",
                    "type": "boolean",
                    "native_default": False,
                    "value": pi_safe_saved.get("no_prompt_templates", False),
                },
                {
                    "key": "verbose",
                    "group": "会话、路径与提示词",
                    "label": "详细启动日志 (--verbose)",
                    "type": "boolean",
                    "native_default": False,
                    "value": pi_safe_saved.get("verbose", False),
                },
                {
                    "key": "system_prompt",
                    "group": "会话、路径与提示词",
                    "label": "覆盖主系统提示词 (--system-prompt)",
                    "type": "textarea",
                    "native_default": "",
                    "value": pi_safe_saved.get("system_prompt", ""),
                },
                {
                    "key": "append_system_prompt",
                    "group": "会话、路径与提示词",
                    "label": "附加系统提示词 (--append-system-prompt)",
                    "type": "textarea",
                    "native_default": "",
                    "value": pi_safe_saved.get("append_system_prompt", ""),
                },
            ],
        }
    }

    if include_legacy:
        cc_exe = shutil.which("claude.cmd") or shutil.which("claude")
        cc_native = _read_claude_native()
        cc_saved = dict(saved.get("cc") or {})
        oc_exe = shutil.which("opencode.cmd") or shutil.which("opencode")
        oc_saved = dict(saved.get("opencode") or {})
        agents["cc"] = {
            "id": "cc",
            "label": "Claude Code (cc)",
            "installed": bool(cc_exe),
            "executable": cc_exe,
            "native_config_path": str(_claude_settings_path()),
            "native_summary": {"model": str(cc_native.get("model") or "")},
            "saved_overrides": cc_saved,
            "fields": [],
        }
        agents["opencode"] = {
            "id": "opencode",
            "label": "OpenCode (opencode)",
            "installed": bool(oc_exe),
            "executable": oc_exe,
            "native_config_path": str(Path.home() / ".config" / "opencode"),
            "native_summary": {"installed": bool(oc_exe)},
            "saved_overrides": oc_saved,
            "fields": [],
        }

    return {"default_agent": "pi", "agents": agents}


def save_agent_configs(
    state_dir: Path,
    agent_id: str = "pi",
    values: Mapping[str, Any] = (),
    *,
    default_agent: str | None = "pi",
    sync_native: bool = False,
) -> dict[str, Any]:
    """Persist Pi workbench options (preserving existing API key when left blank) and optionally sync auth.json."""
    cfg_path = Path(state_dir) / "agent_configs.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    current = _load_saved_agent_configs(state_dir)
    current["default_agent"] = "pi" if not default_agent else str(default_agent)

    prev = dict(current.get(agent_id) or {})
    cleaned = {str(k): v for k, v in dict(values).items() if v is not None}
    # Preserve previously saved api_key when UI leaves password field blank
    if not str(cleaned.get("api_key") or "").strip() and prev.get("api_key"):
        cleaned["api_key"] = prev["api_key"]
    current[agent_id] = cleaned
    cfg_path.write_text(json.dumps(current, ensure_ascii=False, indent=2), encoding="utf-8")

    native_synced = False
    if sync_native and agent_id == "pi":
        adir = _pi_agent_dir(cleaned.get("agent_dir") or None)
        adir.mkdir(parents=True, exist_ok=True)
        prov = str(cleaned.get("provider") or "").strip()
        key_val = str(cleaned.get("api_key") or "").strip()
        if prov and key_val:
            auth_path = adir / "auth.json"
            auth_data: dict[str, Any] = {}
            if auth_path.is_file():
                try:
                    auth_data = json.loads(auth_path.read_text(encoding="utf-8"))
                except Exception:
                    auth_data = {}
            if isinstance(auth_data, dict):
                auth_data[prov] = {"type": "api_key", "key": key_val}
                auth_path.write_text(json.dumps(auth_data, ensure_ascii=False, indent=2), encoding="utf-8")
                native_synced = True

        # Sync Pi settings.json knobs cleanly without clobbering unrelated settings
        settings_path = adir / "settings.json"
        sdata: dict[str, Any] = {}
        if settings_path.is_file():
            try:
                loaded_s = json.loads(settings_path.read_text(encoding="utf-8"))
                if isinstance(loaded_s, dict):
                    sdata = loaded_s
            except Exception:
                sdata = {}
        if prov:
            sdata["defaultProvider"] = prov
        if str(cleaned.get("model") or "").strip():
            sdata["defaultModel"] = str(cleaned["model"]).strip()
        if str(cleaned.get("thinking") or "").strip():
            sdata["defaultThinkingLevel"] = str(cleaned["thinking"]).strip()
        if str(cleaned.get("models_cycle") or "").strip():
            sdata["enabledModels"] = [x.strip() for x in str(cleaned["models_cycle"]).split(",") if x.strip()]
        if "compaction_enabled" in cleaned or "compaction_reserve_tokens" in cleaned:
            comp_obj = dict(sdata.get("compaction") or {})
            if "compaction_enabled" in cleaned:
                comp_obj["enabled"] = bool(cleaned["compaction_enabled"])
            if "compaction_reserve_tokens" in cleaned and int(cleaned["compaction_reserve_tokens"] or 0) > 0:
                comp_obj["reserveTokens"] = int(cleaned["compaction_reserve_tokens"])
            sdata["compaction"] = comp_obj
        if "retry_enabled" in cleaned or "retry_max_retries" in cleaned:
            retry_obj = dict(sdata.get("retry") or {})
            if "retry_enabled" in cleaned:
                retry_obj["enabled"] = bool(cleaned["retry_enabled"])
            if "retry_max_retries" in cleaned:
                retry_obj["maxRetries"] = max(0, int(cleaned["retry_max_retries"] or 0))
            sdata["retry"] = retry_obj
        if str(cleaned.get("transport") or "").strip():
            sdata["transport"] = str(cleaned["transport"]).strip()
        if str(cleaned.get("cache_warming") or "").strip():
            sdata["cacheWarming"] = str(cleaned["cache_warming"]).strip()
        if "http_proxy" in cleaned:
            if str(cleaned.get("http_proxy") or "").strip():
                sdata["httpProxy"] = str(cleaned["http_proxy"]).strip()
            else:
                sdata.pop("httpProxy", None)
        if "codemode_mode" in cleaned:
            cm_obj = dict(sdata.get("codemode") or {})
            cm_obj["mode"] = str(cleaned["codemode_mode"] or "on")
            sdata["codemode"] = cm_obj
        if "images_auto_resize" in cleaned:
            img_obj = dict(sdata.get("images") or {})
            img_obj["autoResize"] = bool(cleaned["images_auto_resize"])
            sdata["images"] = img_obj
        settings_path.write_text(json.dumps(sdata, ensure_ascii=False, indent=2), encoding="utf-8")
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
