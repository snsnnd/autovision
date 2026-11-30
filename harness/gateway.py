"""Policy-enforced ToolGateway for Pi, Claude Code, or MCP callers."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

from .executor import CliExecutor
from .gate import ExecutionPolicy, PolicyViolation


@dataclass
class ToolGateway:
    """Hard-gated entrypoint ensuring external agents cannot bypass ExecutionPolicy."""

    executor: CliExecutor

    @classmethod
    def for_policy(
        cls,
        harness_root: str | Path,
        policy: ExecutionPolicy,
        *,
        bin_dir: str | Path | None = None,
        project_dir: str | Path | None = None,
        state_dir: str | Path | None = None,
    ) -> "ToolGateway":
        return cls(
            CliExecutor(
                harness_root,
                policy=policy,
                bin_dir=bin_dir,
                project_dir=project_dir,
                state_dir=state_dir,
            )
        )

    def invoke(self, args: Sequence[str], *, timeout_s: float = 60.0) -> dict[str, Any]:
        try:
            res = self.executor.run(args, timeout_s=timeout_s)
            return {"allowed": True, "result": res.as_dict()}
        except PolicyViolation as exc:
            return {"allowed": False, "error": str(exc), "result": None}
