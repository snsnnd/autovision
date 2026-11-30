"""Write guard with guaranteed pre-mutation recovery anchors."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .executor import CliExecutor, ExecutionResult
from .observer import HarnessObserver


@dataclass(frozen=True)
class RecoveryAnchor:
    """Verified baseline captured BEFORE any runtime write is attempted."""

    project: str
    attribute: str
    previous_value: str
    previous_value_verified: bool = True


@dataclass
class MutationOutcome:
    ok: bool
    anchor: RecoveryAnchor | None
    write_result: ExecutionResult | None
    readback_value: str | None
    error: str | None = None


class WriteGuard:
    """Guard runtime attribute mutations so write-then-timeout/mismatch always recovers."""

    def __init__(self, executor: CliExecutor) -> None:
        self.executor = executor
        self.observer = HarnessObserver(executor)

    def mutate_runtime(
        self,
        project: str,
        attribute: str,
        value: Any,
        *,
        strict: bool = True,
        dry_run: bool = False,
    ) -> MutationOutcome:
        if dry_run:
            return MutationOutcome(ok=True, anchor=None, write_result=None, readback_value=None)

        ctx, _ = self.observer.observe_host(project=project)
        id_obs = ctx.get("host.identity_verified")
        if id_obs is None or id_obs.value is not True:
            return MutationOutcome(
                ok=False,
                anchor=None,
                write_result=None,
                readback_value=None,
                error="host identity is not verified before runtime write",
            )

        attr_ctx, _ = self.observer.observe_attribute(attribute)
        prev_obs = attr_ctx.get(f"attr.{attribute}.value")
        if prev_obs is None or prev_obs.value is None:
            return MutationOutcome(
                ok=False,
                anchor=None,
                write_result=None,
                readback_value=None,
                error=f"previous value for {attribute} is Unknown",
            )

        # Anchor is created BEFORE sending attr set, so even timeout/unknown readback keeps it.
        anchor = RecoveryAnchor(
            project=project,
            attribute=attribute,
            previous_value=str(prev_obs.value),
            previous_value_verified=True,
        )

        args = ["attr", "set", f"{attribute}={value}"]
        if strict:
            args.append("--strict")
        write_res = self.executor.run(args)
        writes = write_res.data.get("writes") if isinstance(write_res.data, dict) else None
        readback = None
        if isinstance(writes, list) and writes:
            raw_rb = writes[0].get("readback")
            readback = None if raw_rb is None else str(raw_rb)

        if not write_res.ok:
            return MutationOutcome(
                ok=False,
                anchor=anchor,
                write_result=write_res,
                readback_value=readback,
                error=write_res.error or "runtime attribute write failed",
            )
        return MutationOutcome(
            ok=True,
            anchor=anchor,
            write_result=write_res,
            readback_value=readback,
        )

    def restore(self, anchor: RecoveryAnchor, *, strict: bool = True) -> ExecutionResult:
        if not anchor.previous_value_verified:
            raise ValueError("refusing to restore an unverified previous value")
        args = ["attr", "set", f"{anchor.attribute}={anchor.previous_value}"]
        if strict:
            args.append("--strict")
        return self.executor.run(args)
