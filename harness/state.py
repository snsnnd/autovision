"""Tri-state observations and immutable observation context."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Mapping


class TruthValue(str, Enum):
    TRUE = "true"
    FALSE = "false"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class Observation:
    key: str
    value: Any
    source: str
    observed_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    details: Mapping[str, Any] = field(default_factory=dict)

    @property
    def truth(self) -> TruthValue:
        if self.value is True:
            return TruthValue.TRUE
        if self.value is False:
            return TruthValue.FALSE
        return TruthValue.UNKNOWN

    def as_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "value": self.value,
            "truth": self.truth.value,
            "source": self.source,
            "observed_at": self.observed_at,
            "details": dict(self.details),
        }


class StateContext:
    """Fresh snapshot of observations (never treated as a cache across writes)."""

    def __init__(self, observations: Mapping[str, Observation] | None = None) -> None:
        self._obs = dict(observations or {})

    def get(self, key: str) -> Observation | None:
        return self._obs.get(key)

    def as_dict(self) -> dict[str, dict[str, Any]]:
        return {k: v.as_dict() for k, v in self._obs.items()}
