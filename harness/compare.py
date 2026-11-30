"""Semantic & behavioral project comparator."""

from __future__ import annotations

from typing import Any, Mapping

from .executor import CliExecutor


def compare_projects(
    executor: CliExecutor,
    project_a: str,
    project_b: str,
    *,
    runtime_a: Mapping[str, Any] | None = None,
    runtime_b: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Compare two projects structurally (via vcli project diff) and optionally behaviorally."""
    diff_res = executor.run(["project", "diff", project_a, project_b])
    if not diff_res.ok:
        return {
            "ok": False,
            "error": diff_res.error or "project diff failed",
            "structural": diff_res.as_dict(),
            "behavioral": None,
        }

    structural = dict(diff_res.data)
    behavioral: dict[str, Any] | None = None
    behavior_equal = True
    if runtime_a is not None and runtime_b is not None:
        snaps_a = runtime_a.get("snapshots") or []
        snaps_b = runtime_b.get("snapshots") or []
        diffs = []
        if len(snaps_a) != len(snaps_b):
            behavior_equal = False
            diffs.append(f"snapshot count mismatch: {len(snaps_a)} != {len(snaps_b)}")
        for idx, (sa, sb) in enumerate(zip(snaps_a, snaps_b)):
            attrs_a = (sa.get("snapshot") or {}).get("data", {}).get("attrs") or {}
            attrs_b = (sb.get("snapshot") or {}).get("data", {}).get("attrs") or {}
            if attrs_a != attrs_b:
                behavior_equal = False
                diffs.append({"index": idx, "attrs_a": attrs_a, "attrs_b": attrs_b})
        behavioral = {"equal": behavior_equal, "diffs": diffs}

    return {
        "ok": bool(structural.get("equal")) and behavior_equal,
        "structural_equal": bool(structural.get("equal")),
        "behavior_equal": behavior_equal,
        "structural": structural,
        "behavioral": behavioral,
    }
