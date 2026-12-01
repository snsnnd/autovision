"""Hard code-enforced policy gate (never relies on prompt instructions for safety)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Sequence


class PolicyViolation(PermissionError):
    """Raised when a CLI call violates the active ExecutionPolicy."""


_GLOBAL_FLAGS_WITH_VALUE = {"--bin-dir", "--project-dir", "--state-dir"}
_READ_ONLY_COMMANDS = {
    ("doctor",),
    ("catalog", "list"),
    ("catalog", "show"),
    ("algo", "list"),
    ("algo", "info"),
    ("skill", "list"),
    ("skill", "show"),
    ("skill", "context"),
    ("project", "list"),
    ("project", "info"),
    ("project", "validate"),
    ("project", "resources"),
    ("project", "diff"),
    ("comp", "list"),
    ("comp", "info"),
    ("comp", "get"),
    ("tool", "list"),
    ("tool", "info"),
    ("route", "list"),
    ("route", "check"),
    ("host", "status"),
    ("host", "state"),
    ("host", "verify"),
    ("host", "logs"),
    ("host", "cfg", "get"),
    ("attr", "list"),
    ("attr", "info"),
    ("attr", "get"),
    ("snap",),
    ("diagnose",),
}
_LIFECYCLE_COMMANDS = {("host", "start"), ("host", "stop")}
_RUNTIME_WRITE_COMMANDS = {("attr", "set"), ("attr", "cmd")}
_OFFLINE_WRITE_COMMANDS = {
    ("project", "new"),
    ("project", "sync"),
    ("project", "backup"),
    ("project", "restore"),
    ("project", "rename"),
    ("project", "delete"),
    ("algo", "add"),
    ("comp", "add"),
    ("comp", "del"),
    ("comp", "move"),
    ("comp", "set"),
    ("comp", "link"),
    ("tool", "add"),
    ("tool", "del"),
    ("tool", "move"),
    ("tool", "set"),
    ("route", "set"),
    ("route", "clear"),
    ("route", "slot-add"),
    ("host", "cfg", "set"),
}


@dataclass(frozen=True)
class ExecutionPolicy:
    """Explicit capability & scope envelope enforced before any CLI execution."""

    allow_apply: bool = False
    allow_lifecycle: bool = False
    allow_runtime_write: bool = False
    allowed_projects: tuple[str, ...] = ()
    allowed_attributes: tuple[str, ...] = ()

    @classmethod
    def read_only(cls, *, allowed_projects: Sequence[str] = ()) -> "ExecutionPolicy":
        return cls(
            allow_apply=False,
            allow_lifecycle=False,
            allow_runtime_write=False,
            allowed_projects=tuple(allowed_projects),
        )

    @classmethod
    def offline_build(cls, *, allowed_projects: Sequence[str], allow_apply: bool = True) -> "ExecutionPolicy":
        return cls(
            allow_apply=allow_apply,
            allow_lifecycle=False,
            allow_runtime_write=False,
            allowed_projects=tuple(allowed_projects),
        )

    @classmethod
    def full(
        cls,
        *,
        allowed_projects: Sequence[str] = (),
        allowed_attributes: Sequence[str] = (),
        allow_apply: bool = True,
    ) -> "ExecutionPolicy":
        return cls(
            allow_apply=allow_apply,
            allow_lifecycle=True,
            allow_runtime_write=True,
            allowed_projects=tuple(allowed_projects),
            allowed_attributes=tuple(allowed_attributes),
        )

    def check_argv(self, argv: Sequence[str]) -> tuple[str, ...]:
        tokens = _strip_global_flags(argv)
        if not tokens:
            raise PolicyViolation("empty command is not allowed")

        cmd = _match_command(tokens)
        if cmd is None:
            raise PolicyViolation(f"command is not allowlisted by policy: {' '.join(tokens[:3])}")

        has_apply = "--apply" in argv
        if cmd in _LIFECYCLE_COMMANDS and not self.allow_lifecycle:
            raise PolicyViolation(f"lifecycle command blocked by policy: {' '.join(cmd)}")
        if cmd in _RUNTIME_WRITE_COMMANDS:
            if not self.allow_runtime_write:
                raise PolicyViolation("runtime attribute write blocked by policy")
            self._check_attribute_scope(tokens[2:])
        if cmd in _OFFLINE_WRITE_COMMANDS and has_apply and not self.allow_apply:
            raise PolicyViolation(f"offline --apply blocked by policy: {' '.join(cmd)}")
        if cmd == ("host", "start") and "--ensure-webapi" in argv and not self.allow_apply:
            raise PolicyViolation("host start --ensure-webapi requires allow_apply=True")

        if cmd == ("attr", "cmd") and self.allowed_attributes:
            raise PolicyViolation("attr cmd is blocked when allowed_attributes scope is restricted")
        self._check_project_scope(cmd, tokens, argv)
        return cmd

    def _check_project_scope(self, cmd: tuple[str, ...], tokens: list[str], argv: Sequence[str]) -> None:
        if not self.allowed_projects:
            return
        allowed_norm = {self._norm_proj(p) for p in self.allowed_projects}
        target_projs: list[str] = []
        if cmd[0] in ("project", "comp", "tool", "route") and len(tokens) > len(cmd):
            if cmd != ("project", "list"):
                target_projs.append(tokens[len(cmd)])
            if cmd == ("project", "rename") and len(tokens) > len(cmd) + 1:
                target_projs.append(tokens[len(cmd) + 1])
        elif cmd in _LIFECYCLE_COMMANDS or cmd == ("host", "verify"):
            for i, tok in enumerate(argv):
                if tok == "--project" and i + 1 < len(argv):
                    target_projs.append(argv[i + 1])
        for tp in target_projs:
            if self._norm_proj(tp) not in allowed_norm:
                raise PolicyViolation(f"project {tp!r} is outside allowed_projects={self.allowed_projects}")

    def _check_attribute_scope(self, rest: list[str]) -> None:
        if not self.allowed_attributes:
            return
        allowed = set(self.allowed_attributes)
        for item in rest:
            if item.startswith("-"):
                continue
            if "=" in item:
                attr = item.split("=", 1)[0]
                if attr not in allowed:
                    raise PolicyViolation(f"attribute {attr!r} is outside allowed_attributes={self.allowed_attributes}")

    @staticmethod
    def _norm_proj(value: str) -> str:
        p = Path(value)
        return p.stem.casefold()


def _strip_global_flags(argv: Sequence[str]) -> list[str]:
    out: list[str] = []
    skip_next = False
    for tok in argv:
        if skip_next:
            skip_next = False
            continue
        if tok in _GLOBAL_FLAGS_WITH_VALUE:
            skip_next = True
            continue
        if any(tok.startswith(flag + "=") for flag in _GLOBAL_FLAGS_WITH_VALUE):
            continue
        if tok in ("--json", "--help", "-h"):
            continue
        out.append(tok)
    return out


def _match_command(tokens: list[str]) -> tuple[str, ...] | None:
    all_cmds = _READ_ONLY_COMMANDS | _LIFECYCLE_COMMANDS | _RUNTIME_WRITE_COMMANDS | _OFFLINE_WRITE_COMMANDS
    for length in (3, 2, 1):
        if len(tokens) >= length:
            cand = tuple(tokens[:length])
            if cand in all_cmds:
                return cand
    return None
