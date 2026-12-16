"""Write-receipt vocabulary and five-state derivation (single source of truth).

Command implementations report ``effect_tier``; automation needs a smaller,
stable answer to "did this change anything". This module owns both vocabularies
and the mapping, so the CLI envelope, tests and docs cannot drift apart.

States are documented in ``docs/contracts/write-semantics.md``:

* ``unchanged``: provably not modified by this call (preview, no-op, rejected
  before any write, or a read-only command).
* ``verified``: a write happened and an independent read-back confirmed it.
* ``rejected``: a hard gate refused the write before it started.
* ``mismatch``: a write happened but verification disagreed (may be partial).
* ``unknown``: a write may have happened and no evidence can decide it.
"""

from __future__ import annotations

from typing import Any, Mapping

UNCHANGED = "unchanged"
VERIFIED = "verified"
REJECTED = "rejected"
MISMATCH = "mismatch"
UNKNOWN = "unknown"

WRITE_STATES = frozenset({UNCHANGED, VERIFIED, REJECTED, MISMATCH, UNKNOWN})

# Every literal allowed in a receipt's ``effect_tier``.
RECEIPT_TIERS = frozenset({
    "none",
    "previewed",
    "noop",
    "read",
    "read_only",
    "backed_up",
    "applied_to_disk",
    "persisted",
    "applied_to_host_runtime",
    "applied_to_host_runtime_queued_persist",
    "runtime_verified",
    "applied_to_system",
    "applied_to_device",
    "applied_to_device_and_xml",
    "applied_to_hub",
    "applied_to_hub_noop",
    "rejected_compile_failed",
})

# Static-registry tiers describe a command's *potential* reach, not a receipt.
REGISTRY_TIERS = frozenset({
    "none", "applied_to_disk", "applied_to_host_runtime", "conditional", "dynamic",
})

_TIER_STATES: dict[str, str] = {    "none": UNCHANGED,
    "previewed": UNCHANGED,
    "noop": UNCHANGED,
    "read": UNCHANGED,
    "read_only": UNCHANGED,
    "backed_up": UNCHANGED,
    "applied_to_disk": VERIFIED,
    "persisted": VERIFIED,
    "applied_to_host_runtime": VERIFIED,
    "applied_to_host_runtime_queued_persist": VERIFIED,
    "runtime_verified": VERIFIED,
    "applied_to_system": VERIFIED,
    "applied_to_device": VERIFIED,
    "applied_to_device_and_xml": VERIFIED,
    "applied_to_hub": VERIFIED,
    "applied_to_hub_noop": UNCHANGED,
    "rejected_compile_failed": REJECTED,
}

# Error classes that cannot have started a write.
_PRE_WRITE_ERRORS = frozenset({"UsageError", "ConflictError"})
_READ_ONLY_ERRORS = frozenset({"CheckFailed"})


def state_from_tier(effect_tier: Any) -> str | None:
    """Map one receipt tier to a five-state value, or ``None`` when unknown."""
    if not isinstance(effect_tier, str):
        return None
    return _TIER_STATES.get(effect_tier)


# Which scopes a tier proves. Commands that need finer detail (e.g. runtime
# written but disk queued) set ``scope_states`` explicitly; everything else is
# derived here so no command has to be touched individually.
_SCOPES_BY_TIER: dict[str, dict[str, str]] = {
    "applied_to_disk": {"disk": VERIFIED},
    "persisted": {"disk": VERIFIED},
    "backed_up": {"disk": UNCHANGED},
    "applied_to_host_runtime": {"runtime": VERIFIED},
    "runtime_verified": {"runtime": VERIFIED},
    "applied_to_host_runtime_queued_persist": {"runtime": VERIFIED, "disk": UNCHANGED},
    "applied_to_hub": {"hub": VERIFIED},
    "applied_to_hub_noop": {"hub": UNCHANGED},
    "applied_to_device": {"device": VERIFIED},
    "applied_to_device_and_xml": {"device": VERIFIED, "disk": VERIFIED},
    "applied_to_system": {"system": VERIFIED},
}


def scope_states_from_tier(effect_tier: Any) -> dict[str, str]:
    """Derive per-scope states from a receipt tier (``{}`` when not applicable)."""
    if not isinstance(effect_tier, str):
        return {}
    return dict(_SCOPES_BY_TIER.get(effect_tier, {}))


def derive_write_state(
    *,
    returncode: int,
    data: Mapping[str, Any] | None = None,
    mutating: bool | None = None,
    error_type: str | None = None,
    partial: bool = False,
) -> str | None:
    """Derive a five-state value; never guesses when nothing proves a write.

    ``mutating`` comes from the static registry (``CommandSpec.mutating``).
    ``None`` means the operation is unknown, in which case failures return
    ``None`` (no claim) instead of guessing.
    """
    payload = data or {}
    explicit = payload.get("write_state")
    if isinstance(explicit, str) and explicit in WRITE_STATES:
        return explicit

    tier_state = state_from_tier(payload.get("effect_tier"))
    if tier_state is not None:
        # A partial success whose receipt still claims a verified tier means
        # read-back disagreed: report the weaker, honest state.
        return MISMATCH if partial and tier_state == VERIFIED else tier_state

    applied = payload.get("applied")
    if returncode == 0:
        if isinstance(applied, bool):
            return VERIFIED if applied else UNCHANGED
        return UNCHANGED if mutating is False else None

    if mutating is False:
        return UNCHANGED
    if error_type in _READ_ONLY_ERRORS:
        return UNCHANGED
    if error_type in _PRE_WRITE_ERRORS:
        return REJECTED
    if mutating is None:
        return None
    # A failed write with no receipt cannot be proven absent: never claim
    # ``unchanged`` here.
    return UNKNOWN
