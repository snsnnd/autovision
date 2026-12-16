"""Write-receipt vocabulary guard.

The CLI exposes ``effect_tier`` in nearly every mutating receipt. Agents decide
"did it change anything" from that field, so the literal vocabulary must stay in
one place: this test scans the AST instead of only exercising individual
commands, which is why it catches cross-command drift that per-command tests
cannot see.
"""

from __future__ import annotations

import ast
import json
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from vision_cli import command_registry as registry
from vision_cli import write_semantics as ws

# Vocabularies live in the implementation module so receipts, tests and docs
# share one source of truth.
RECEIPT_VOCABULARY = ws.RECEIPT_TIERS
REGISTRY_VOCABULARY = ws.REGISTRY_TIERS


def _strings(node: ast.AST) -> list[str]:
    """Collect string constants, including the branches of conditionals."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node.value]
    if isinstance(node, ast.IfExp):
        return _strings(node.body) + _strings(node.orelse)
    if isinstance(node, ast.BoolOp):
        found: list[str] = []
        for value in node.values:
            found.extend(_strings(value))
        return found
    return []


def _iter_tier_literals(path: Path):
    """Yield ``(line, literal)`` for every literal assigned to ``effect_tier``."""
    tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values):
                if isinstance(key, ast.Constant) and key.value == "effect_tier":
                    for literal in _strings(value):
                        yield node.lineno, literal
        elif isinstance(node, ast.keyword) and node.arg == "effect_tier":
            for literal in _strings(node.value):
                yield node.lineno, literal
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                name = None
                if isinstance(target, ast.Subscript) and isinstance(target.slice, ast.Constant):
                    name = target.slice.value
                elif isinstance(target, ast.Attribute):
                    name = target.attr
                if name == "effect_tier":
                    for literal in _strings(node.value):
                        yield node.lineno, literal


class EffectTierVocabularyTests(unittest.TestCase):
    def test_effect_tier_literals_use_the_documented_vocabulary(self) -> None:
        offenders: list[str] = []
        for path in sorted((ROOT / "vision_cli").rglob("*.py")):
            for line, literal in _iter_tier_literals(path):
                if literal not in RECEIPT_VOCABULARY:
                    offenders.append(f"{path.relative_to(ROOT)}:{line} -> {literal!r}")
        self.assertEqual(
            offenders,
            [],
            "effect_tier 字面量不在 docs/contracts/write-semantics.md 的词表中",
        )

    def test_registry_tiers_stay_in_their_own_declared_vocabulary(self) -> None:
        tiers = {spec.effect_tier for spec in registry.list_command_specs()}
        self.assertLessEqual(tiers, REGISTRY_VOCABULARY)
        self.assertEqual(sorted(RECEIPT_VOCABULARY & REGISTRY_VOCABULARY),
                         ["applied_to_disk", "applied_to_host_runtime", "none"])

    def test_vocabulary_is_not_accidentally_empty(self) -> None:
        # A regression guard: a typo in the scan would silently pass everything.
        self.assertGreaterEqual(len(RECEIPT_VOCABULARY), 15)
        seen = {
            literal
            for path in (ROOT / "vision_cli").rglob("*.py")
            for _line, literal in _iter_tier_literals(path)
        }
        self.assertGreaterEqual(len(seen), 10, "扫描未取到足够的 effect_tier 字面量")


class DeriveWriteStateTests(unittest.TestCase):
    """The derivation must never claim ``unchanged`` without proof."""

    def test_tier_mapping_covers_both_directions(self) -> None:
        self.assertEqual(ws.state_from_tier("previewed"), ws.UNCHANGED)
        self.assertEqual(ws.state_from_tier("noop"), ws.UNCHANGED)
        self.assertEqual(ws.state_from_tier("applied_to_disk"), ws.VERIFIED)
        self.assertEqual(ws.state_from_tier("rejected_compile_failed"), ws.REJECTED)
        self.assertIsNone(ws.state_from_tier("not_a_tier"))
        self.assertIsNone(ws.state_from_tier(None))

    def test_success_without_tier_falls_back_to_applied(self) -> None:
        self.assertEqual(
            ws.derive_write_state(returncode=0, data={"applied": True}, mutating=True),
            ws.VERIFIED,
        )
        self.assertEqual(
            ws.derive_write_state(returncode=0, data={"applied": False}, mutating=True),
            ws.UNCHANGED,
        )

    def test_partial_success_with_verified_tier_is_mismatch(self) -> None:
        self.assertEqual(
            ws.derive_write_state(
                returncode=4,
                data={"effect_tier": "applied_to_host_runtime"},
                mutating=True,
                error_type="ValidationError",
                partial=True,
            ),
            ws.MISMATCH,
        )

    def test_read_only_failures_are_unchanged(self) -> None:
        for error_type in ("CheckFailed", "ValidationError", "RuntimeFailure"):
            with self.subTest(error_type=error_type):
                self.assertEqual(
                    ws.derive_write_state(returncode=1, mutating=False, error_type=error_type),
                    ws.UNCHANGED,
                )

    def test_pre_write_errors_are_rejected_for_mutating_commands(self) -> None:
        for error_type in ("UsageError", "ConflictError"):
            with self.subTest(error_type=error_type):
                self.assertEqual(
                    ws.derive_write_state(returncode=2, mutating=True, error_type=error_type),
                    ws.REJECTED,
                )

    def test_unprovable_write_failure_is_unknown(self) -> None:
        self.assertEqual(
            ws.derive_write_state(returncode=5, mutating=True, error_type="RuntimeFailure"),
            ws.UNKNOWN,
        )
        self.assertEqual(
            ws.derive_write_state(returncode=4, mutating=True, error_type="ValidationError"),
            ws.UNKNOWN,
        )

    def test_unknown_operation_makes_no_claim(self) -> None:
        self.assertIsNone(
            ws.derive_write_state(returncode=5, mutating=None, error_type="RuntimeFailure")
        )


class EnvelopeWriteStateTests(unittest.TestCase):
    """End-to-end: the envelope must expose ``write_state`` on both paths."""

    def _run(self, *args: str) -> tuple[int, dict]:
        proc = subprocess.run(
            [sys.executable, "-m", "vision_cli", *args, "--json"],
            cwd=str(ROOT), capture_output=True, text=True,
            encoding="utf-8", errors="replace",
        )
        return proc.returncode, json.loads(proc.stdout)

    def test_read_only_success_reports_unchanged(self) -> None:
        rc, payload = self._run("state", "status")
        self.assertEqual(rc, 0, payload)
        self.assertEqual(payload["write_state"], "unchanged")

    def test_mutating_usage_error_reports_rejected(self) -> None:
        rc, payload = self._run("attr", "set", "badformat")
        self.assertEqual(rc, 2, payload)
        self.assertEqual(payload["write_state"], "rejected")

    def test_parse_error_is_structured_for_retry(self) -> None:
        rc, payload = self._run("project", "validate")
        self.assertEqual(rc, 2, payload)
        self.assertEqual(payload["operation"], "cli.parse")
        self.assertEqual(payload["data"]["issue"], "missing_required")
        self.assertEqual(payload["data"]["domain"], "project")
        self.assertEqual(payload["data"]["action"], "validate")
        self.assertEqual(payload["data"]["missing"], ["project"])
        self.assertEqual(payload["write_state"], "unchanged")

    def test_preview_receipt_hands_over_the_apply_command(self) -> None:
        rc, payload = self._run("state", "gc")
        self.assertEqual(rc, 0, payload)
        self.assertEqual(payload["write_state"], "unchanged")
        self.assertEqual(payload["next"]["reason"], "apply_preview")
        self.assertEqual(payload["next"]["argv"][-1], "--apply")

    def test_executed_write_has_no_next(self) -> None:
        from vision_cli.envelope import attach_write_state

        payload = {"ok": True, "data": {"effect_tier": "applied_to_disk"}, "returncode": 0}
        attach_write_state(
            payload, operation="state.gc", data=payload["data"], returncode=0,
            argv=["state", "gc", "--apply"],
        )
        self.assertNotIn("next", payload)


class ScopeStatesTests(unittest.TestCase):
    """Scopes are derived for every command from its receipt tier."""

    def test_tier_derives_scopes(self) -> None:
        self.assertEqual(ws.scope_states_from_tier("applied_to_disk"), {"disk": "verified"})
        self.assertEqual(
            ws.scope_states_from_tier("applied_to_device_and_xml"),
            {"device": "verified", "disk": "verified"},
        )
        self.assertEqual(
            ws.scope_states_from_tier("applied_to_host_runtime_queued_persist"),
            {"runtime": "verified", "disk": "unchanged"},
        )
        self.assertEqual(ws.scope_states_from_tier("applied_to_hub"), {"hub": "verified"})
        self.assertEqual(ws.scope_states_from_tier("previewed"), {})
        self.assertEqual(ws.scope_states_from_tier("rejected_compile_failed"), {})

    def test_envelope_injects_derived_scopes(self) -> None:
        from vision_cli.envelope import attach_write_state

        payload = {"ok": True, "data": {"effect_tier": "applied_to_disk"}, "returncode": 0}
        attach_write_state(
            payload, operation="blueprint.apply", data=payload["data"], returncode=0
        )
        self.assertEqual(payload["data"]["scope_states"], {"disk": "verified"})
        self.assertEqual(payload["write_state"], "verified")

    def test_explicit_scopes_are_never_overwritten(self) -> None:
        from vision_cli.envelope import attach_write_state

        explicit = {"runtime": "verified", "disk": "unchanged"}
        payload = {
            "ok": True,
            "data": {"effect_tier": "applied_to_host_runtime", "scope_states": explicit},
            "returncode": 0,
        }
        attach_write_state(payload, operation="attr.set", data=payload["data"], returncode=0)
        self.assertEqual(payload["data"]["scope_states"], explicit)

    def test_partial_failure_downgrades_derived_scopes(self) -> None:
        from vision_cli.envelope import attach_write_state

        payload = {
            "ok": False,
            "partial": True,
            "data": {"effect_tier": "applied_to_host_runtime"},
            "returncode": 4,
        }
        attach_write_state(
            payload, operation="attr.set", data=payload["data"],
            returncode=4, error_type="ValidationError",
        )
        self.assertEqual(payload["write_state"], "mismatch")
        self.assertEqual(payload["data"]["scope_states"], {"runtime": "mismatch"})


class DaemonEnvelopeTests(unittest.TestCase):
    """Direct, daemon and client paths must expose the same ``write_state``."""

    def test_daemon_dispatch_exposes_the_same_write_state(self) -> None:
        import tempfile

        from vision_cli.config import RuntimeConfig
        from vision_cli.daemon import VcliDaemonServer

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = RuntimeConfig.load(
                bin_dir=root / "bin",
                project_dir=root / "projects",
                state_dir=root / "state",
            )
            out = VcliDaemonServer(cfg).execute_cli(["state", "status", "--json"])
        self.assertEqual(out["envelope"]["write_state"], "unchanged")


if __name__ == "__main__":
    unittest.main()
