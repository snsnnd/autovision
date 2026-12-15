"""Side-effect-free runtime routing values; not an executor or host lifecycle API."""

from __future__ import annotations

import contextvars
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from enum import Enum
from typing import Any, Generic, TypeVar

from .errors import UsageError


class Transport(str, Enum):
    AUTO = "auto"
    NATIVE = "native"
    HTTP = "http"


class Execution(str, Enum):
    AUTO = "auto"
    DIRECT = "direct"
    DAEMON = "daemon"


class Target(str, Enum):
    AUTO = "auto"
    HOST = "host"
    SANDBOX = "sandbox"


def _choice(kind: type[Enum], value: Any, option: str) -> Any:
    try:
        return kind(value)
    except (ValueError, TypeError) as exc:
        choices = "/".join(item.value for item in kind)
        raise UsageError(f"{option} 必须为 {choices}: {value!r}") from exc


@dataclass(frozen=True)
class RuntimeRoute:
    """Requested routing dimensions. AUTO is a policy, never an actual transport.

    All dimension combinations can be represented. Backend support is checked by
    the executor, not inferred from a transport or a legacy flag here.
    """

    transport: Transport = Transport.AUTO
    execution: Execution = Execution.AUTO
    target: Target = Target.AUTO

    def __post_init__(self) -> None:
        for name, kind in (("transport", Transport), ("execution", Execution), ("target", Target)):
            object.__setattr__(self, name, _choice(kind, getattr(self, name), f"--{name}"))

    def to_dict(self) -> dict[str, str]:
        return {
            "transport": self.transport.value,
            "execution": self.execution.value,
            "target": self.target.value,
        }


_DEFAULT_ROUTE = RuntimeRoute()

# Process-local, per-context value. ContextVar keeps concurrent threads/async
# tasks isolated and avoids a mutable module global.
_current_route: contextvars.ContextVar[RuntimeRoute] = contextvars.ContextVar(
    "vision_cli_runtime_route", default=_DEFAULT_ROUTE
)


def current_route() -> RuntimeRoute:
    """Return the route bound to the current thread/async context."""
    return _current_route.get()


@contextmanager
def use_route(route: RuntimeRoute | None = None) -> Iterator[RuntimeRoute]:
    """Bind ``route`` for this context only; nesting restores the prior value.

    Passing ``None`` binds the neutral AUTO/AUTO/AUTO route. The binding is
    never visible to other threads or unrelated async tasks.
    """
    resolved = _DEFAULT_ROUTE if route is None else route
    if not isinstance(resolved, RuntimeRoute):
        raise UsageError("route 必须为 RuntimeRoute")
    token = _current_route.set(resolved)
    try:
        yield resolved
    finally:
        _current_route.reset(token)


def normalize_route(
    *,
    transport: str | Transport | None = None,
    execution: str | Execution | None = None,
    target: str | Target | None = None,
    local: bool = False,
    via_daemon: bool = False,
) -> RuntimeRoute:
    """Normalize options without I/O (pass argparse fields as keyword arguments).

    Compatibility aliases: --local means direct execution; --via-daemon means
    daemon execution. Neither chooses a transport or changes the target. Command
    owners must explicitly supply target=sandbox for local kernel operations.
    Matching explicit options are accepted; contradictory ones are usage errors.
    Use None for unspecified new options so explicit conflicts are not hidden.
    """
    if not isinstance(local, bool) or not isinstance(via_daemon, bool):
        raise UsageError("local / via_daemon 必须为布尔值")
    values = {"transport": transport, "execution": execution, "target": target}
    aliases: dict[str, Enum] = {}
    if local and via_daemon:
        raise UsageError("--local 与 --via-daemon 冲突")
    if local:
        aliases["execution"] = Execution.DIRECT
    if via_daemon:
        aliases["execution"] = Execution.DAEMON
    for name, implied in aliases.items():
        if values[name] is not None and values[name] != implied:
            flag = "--local" if local else "--via-daemon"
            raise UsageError(f"{flag} 与 --{name} {values[name]!r} 冲突")
        values[name] = implied
    return RuntimeRoute(**{name: value for name, value in values.items() if value is not None})


@dataclass(frozen=True)
class RouteResolution:
    """Routing evidence for discovery, requests and failures.

    actual=None means no route has been selected/attempted. Selecting HTTP from
    AUTO is not itself a fallback. A backend that really falls back must supply
    a reason. Explicit target and execution cannot silently change during routing;
    an explicitly forced transport must never silently fall back either.
    """

    requested: RuntimeRoute
    actual: RuntimeRoute | None = None
    fallback_reason: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.requested, RuntimeRoute):
            raise UsageError("requested 必须为 RuntimeRoute")
        if self.actual is not None:
            if not isinstance(self.actual, RuntimeRoute):
                raise UsageError("actual 必须为 RuntimeRoute")
            for name in ("transport", "execution", "target"):
                requested = getattr(self.requested, name)
                actual = getattr(self.actual, name)
                if actual.value == "auto":
                    raise UsageError(f"actual {name} 不能为 auto")
                if requested.value != "auto" and requested != actual:
                    raise UsageError(f"路由不能隐式切换显式 {name}")
        if self.fallback_reason is not None:
            if not isinstance(self.fallback_reason, str) or not self.fallback_reason.strip():
                raise UsageError("fallback_reason 必须为非空字符串")
            if self.actual is None or self.requested.transport != Transport.AUTO:
                raise UsageError("fallback 需要 auto 请求与实际路由")

    @property
    def fallback(self) -> bool:
        return self.fallback_reason is not None

    def to_dict(self) -> dict[str, Any]:
        return {
            "requested": self.requested.to_dict(),
            "actual": self.actual.to_dict() if self.actual is not None else None,
            "fallback": self.fallback,
            "fallback_reason": self.fallback_reason,
        }


T = TypeVar("T")


@dataclass(frozen=True)
class RoutedResult(Generic[T]):
    """Keep routing evidence outside provider payloads and legacy return values."""

    value: T
    routing: RouteResolution
