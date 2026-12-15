"""Contracts for global output profiles: --quiet, --fields and --profile."""

from __future__ import annotations

import argparse
import io
import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from vision_cli import cli  # noqa: E402
from vision_cli.envelope import CommandResult, run_command  # noqa: E402
from vision_cli.errors import UsageError, ValidationError  # noqa: E402

ENVELOPE_KEYS = ("ok", "returncode", "operation", "phase", "error")


def _capture(fn):
    out, err = io.StringIO(), io.StringIO()
    with patch("sys.stdout", out), patch("sys.stderr", err):
        rc = fn()
    return rc, out.getvalue(), err.getvalue()


class QuietTests(unittest.TestCase):
    def test_quiet_read_only_success_emits_nothing(self) -> None:
        rc, out, err = _capture(
            lambda: run_command(
                "project.list",
                True,
                lambda: CommandResult(data={"types": [1]}, text="row"),
                quiet=True,
            )
        )
        self.assertEqual(rc, 0)
        self.assertEqual(out, "")
        self.assertEqual(err, "")

    def test_quiet_failure_still_emits_json_and_nonzero_exit(self) -> None:
        def fail() -> CommandResult:
            raise UsageError("bad input")

        rc, out, err = _capture(
            lambda: run_command("project.list", True, fail, quiet=True)
        )
        self.assertNotEqual(rc, 0)
        payload = json.loads(out)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"], "bad input")

    def test_quiet_failure_emits_text_on_stderr(self) -> None:
        def fail() -> CommandResult:
            raise UsageError("bad text")

        rc, out, err = _capture(
            lambda: run_command("project.list", False, fail, quiet=True)
        )
        self.assertNotEqual(rc, 0)
        self.assertEqual(out, "")
        self.assertIn("bad text", err)


class FieldsProjectionTests(unittest.TestCase):
    def test_fields_projects_nested_data_and_keeps_envelope(self) -> None:
        data = {
            "best": {"params": {"lr": 0.1, "drop": ""}, "score": 9},
            "run_id": "run-1",
            "extra": 5,
        }
        rc, out, _ = _capture(
            lambda: run_command(
                "project.list",
                True,
                lambda: CommandResult(data=data),
                compact_json=True,
                fields="best.params,run_id,missing.path",
            )
        )
        self.assertEqual(rc, 0)
        payload = json.loads(out)
        # Missing path omitted; min-json pruning runs after projection.
        self.assertEqual(
            payload["data"], {"best": {"params": {"lr": 0.1}}, "run_id": "run-1"}
        )
        for key in ENVELOPE_KEYS:
            self.assertIn(key, payload)

    def test_fields_supports_array_indices(self) -> None:
        data = {
            "projects": [
                {"name": "alpha", "size": 1, "extra": True},
                {"name": "beta", "size": 2, "extra": False},
            ]
        }
        rc, out, _ = _capture(
            lambda: run_command(
                "project.list",
                True,
                lambda: CommandResult(data=data),
                compact_json=True,
                fields="projects.0.name,projects.1.size,projects.5.name",
            )
        )
        self.assertEqual(rc, 0)
        payload = json.loads(out)
        self.assertEqual(
            payload["data"],
            {"projects": [{"name": "alpha"}, {"size": 2}]},
        )
        for key in ENVELOPE_KEYS:
            self.assertIn(key, payload)

    def test_fields_can_select_whole_array(self) -> None:
        data = {"projects": [{"name": "alpha"}, {"name": "beta"}], "extra": 1}
        rc, out, _ = _capture(
            lambda: run_command(
                "project.list",
                True,
                lambda: CommandResult(data=data),
                compact_json=True,
                fields="projects",
            )
        )
        self.assertEqual(rc, 0)
        payload = json.loads(out)
        self.assertEqual(payload["data"], {"projects": [{"name": "alpha"}, {"name": "beta"}]})

    def _project(self, data, fields):
        rc, out, _ = _capture(
            lambda: run_command(
                "project.list",
                True,
                lambda: CommandResult(data=data),
                compact_json=True,
                fields=fields,
            )
        )
        self.assertEqual(rc, 0)
        return json.loads(out)["data"]

    def test_fields_wildcard_scalar_returns_flat_list(self) -> None:
        data = {"projects": [{"name": "a", "size": 1}, {"name": "b", "size": 2}]}
        projected = self._project(data, "projects[*].name")
        self.assertEqual(projected, {"projects": ["a", "b"]})

    def test_fields_wildcard_whole_items(self) -> None:
        data = {"projects": [{"name": "a", "size": 1}, {"name": "b", "size": 2}]}
        projected = self._project(data, "projects[*]")
        self.assertEqual(
            projected,
            {"projects": [{"name": "a", "size": 1}, {"name": "b", "size": 2}]},
        )

    def test_fields_multiple_wildcards_merge_per_index(self) -> None:
        data = {"projects": [{"name": "a", "size": 1}, {"name": "b", "size": 2}]}
        projected = self._project(data, "projects[*].name,projects[*].size")
        self.assertEqual(
            projected,
            {"projects": [{"name": "a", "size": 1}, {"name": "b", "size": 2}]},
        )

    def test_fields_negative_indices(self) -> None:
        data = {"projects": [{"name": "a"}, {"name": "b"}, {"name": "c"}]}
        self.assertEqual(
            self._project(data, "projects.-1.name"), {"projects": [{"name": "c"}]}
        )
        self.assertEqual(
            self._project(data, "projects.-2.name"), {"projects": [{"name": "b"}]}
        )
        # Out-of-range negative indices are omitted, not errors.
        self.assertEqual(self._project(data, "projects.-9.name"), {})

    def test_fields_nested_wildcard(self) -> None:
        data = {
            "groups": [
                {"items": [{"name": "x0"}, {"name": "x1"}]},
                {"items": [{"name": "y0"}, {"name": "y1"}]},
            ]
        }
        projected = self._project(data, "groups[*].items[0].name")
        self.assertEqual(
            projected,
            {
                "groups": [
                    {"items": [{"name": "x0"}]},
                    {"items": [{"name": "y0"}]},
                ]
            },
        )

    def test_fields_wildcard_over_non_list_is_omitted(self) -> None:
        data = {"projects": {"name": "a"}}
        self.assertEqual(self._project(data, "projects[*].name"), {})

    def test_fields_implies_json_in_output_settings(self) -> None:
        args = argparse.Namespace(
            profile="human", fields="a.b", json=False, min_json=False, quiet=False
        )
        profile, as_json, compact_json, quiet, fields = cli._output_settings(
            args, "project.list"
        )
        self.assertEqual(profile, "human")
        self.assertTrue(as_json)
        self.assertFalse(compact_json)
        self.assertFalse(quiet)
        self.assertEqual(fields, "a.b")


class AgentProfileTests(unittest.TestCase):
    def _settings(self, operation: str, **kwargs):
        args = argparse.Namespace(profile="agent", **kwargs)
        return cli._output_settings(args, operation)

    def test_agent_check_success_is_silent(self) -> None:
        profile, as_json, compact_json, quiet, fields = self._settings(
            "project.validate"
        )
        self.assertEqual(profile, "agent")
        self.assertTrue(as_json)
        self.assertTrue(compact_json)
        self.assertTrue(quiet)
        self.assertIsNone(fields)
        rc, out, err = _capture(
            lambda: run_command(
                "project.validate",
                as_json,
                lambda: CommandResult(data={"syntax_valid": True}),
                compact_json=compact_json,
                quiet=quiet,
                fields=fields,
            )
        )
        self.assertEqual(rc, 0)
        self.assertEqual(out, "")
        self.assertEqual(err, "")

    def test_agent_query_still_returns_data(self) -> None:
        for operation in (
            "project.list",
            "catalog.list",
            "algo.info",
            "history.stats",
            "algo.tune_runs_list",
        ):
            with self.subTest(operation=operation):
                _, as_json, compact_json, quiet, fields = self._settings(operation)
                self.assertTrue(as_json)
                self.assertTrue(compact_json)
                self.assertFalse(quiet)  # queries are not check ops
                rc, out, _ = _capture(
                    lambda: run_command(
                        operation,
                        as_json,
                        lambda: CommandResult(data={"count": 2}),
                        compact_json=compact_json,
                        quiet=quiet,
                        fields=fields,
                    )
                )
                self.assertEqual(rc, 0)
                payload = json.loads(out)
                self.assertEqual(payload["data"]["count"], 2)

    def test_quiet_check_operation_set_is_explicit(self) -> None:
        expected = {
            "project.validate",
            "project.acceptance",
            "project.resources",
            "route.check",
            "host.verify",
            "doctor",
            "diagnose",
            "flow.validate",
            "workspace.verify",
            "buffer.baseline_run",
            "watch.scan",
        }
        self.assertEqual(cli.QUIET_CHECK_OPERATIONS, frozenset(expected))
        # Queries and flow.run are intentionally excluded.
        for operation in (
            "project.list",
            "catalog.list",
            "algo.info",
            "history.stats",
            "algo.tune_runs_list",
            "flow.run",
        ):
            self.assertNotIn(operation, cli.QUIET_CHECK_OPERATIONS)

    def test_agent_mutating_success_emits_min_json_receipt(self) -> None:
        profile, as_json, compact_json, quiet, fields = self._settings("comp.set")
        self.assertFalse(quiet)  # mutating commands must stay visible
        receipt = {
            "applied": True,
            "effect_tier": "previewed",
            "persisted_to_disk": False,
            "noise": "",
        }
        rc, out, _ = _capture(
            lambda: run_command(
                "comp.set",
                as_json,
                lambda: CommandResult(data=receipt),
                compact_json=compact_json,
                quiet=quiet,
                fields=fields,
            )
        )
        self.assertEqual(rc, 0)
        self.assertNotIn("\n", out.strip())  # min-json single line
        payload = json.loads(out)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["data"]["applied"], True)
        self.assertEqual(payload["data"]["effect_tier"], "previewed")
        self.assertEqual(payload["data"]["persisted_to_disk"], False)
        self.assertNotIn("noise", payload["data"])

    def test_agent_failure_is_visible_even_for_quiet_check(self) -> None:
        _, as_json, compact_json, quiet, fields = self._settings("project.validate")
        self.assertTrue(quiet)

        def fail() -> CommandResult:
            raise ValidationError("invalid xml")

        rc, out, _ = _capture(
            lambda: run_command(
                "project.list",
                as_json,
                fail,
                compact_json=compact_json,
                quiet=quiet,
                fields=fields,
            )
        )
        self.assertNotEqual(rc, 0)
        payload = json.loads(out)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["phase"], "validation")

    def test_flow_run_gets_problems_only_not_blanket_quiet(self) -> None:
        _, _, compact_json, quiet, _ = self._settings("flow.run")
        self.assertTrue(compact_json)
        self.assertFalse(quiet)  # compactness comes from --problems-only
        args = argparse.Namespace(profile="agent", problems_only=False)
        extra = cli._apply_agent_profile(args, "flow.run", "agent")
        self.assertTrue(args.problems_only)
        self.assertIn("--problems-only", extra)

    def test_diagnose_gets_errors_only_when_present(self) -> None:
        args = argparse.Namespace(profile="agent", errors_only=False)
        extra = cli._apply_agent_profile(args, "diagnose", "agent")
        self.assertTrue(args.errors_only)
        self.assertIn("--errors-only", extra)

        bare = argparse.Namespace(profile="agent")
        self.assertEqual(cli._apply_agent_profile(bare, "diagnose", "agent"), [])

    def test_agent_overrides_reach_parsed_namespaces(self) -> None:
        parser = cli.build_parser()
        flow_ns = parser.parse_args(["flow", "run", "--profile", "agent"])
        self.assertFalse(flow_ns.problems_only)
        cli._apply_agent_profile(flow_ns, flow_ns.op, "agent")
        self.assertTrue(flow_ns.problems_only)

        diag_ns = parser.parse_args(["diagnose", "demo", "--profile", "agent"])
        self.assertFalse(diag_ns.errors_only)
        cli._apply_agent_profile(diag_ns, diag_ns.op, "agent")
        self.assertTrue(diag_ns.errors_only)


class HumanProfileTests(unittest.TestCase):
    def test_human_defaults_unchanged(self) -> None:
        args = argparse.Namespace(profile="human")
        profile, as_json, compact_json, quiet, fields = cli._output_settings(
            args, "project.list"
        )
        self.assertEqual(profile, "human")
        self.assertFalse(as_json)
        self.assertFalse(compact_json)
        self.assertFalse(quiet)
        self.assertIsNone(fields)

    def test_human_success_keeps_text_behavior(self) -> None:
        args = argparse.Namespace(profile="human")
        _, as_json, compact_json, quiet, fields = cli._output_settings(
            args, "project.list"
        )
        rc, out, err = _capture(
            lambda: run_command(
                "project.list",
                as_json,
                lambda: CommandResult(data={"count": 1}, text="row"),
                compact_json=compact_json,
                quiet=quiet,
                fields=fields,
            )
        )
        self.assertEqual(rc, 0)
        self.assertEqual(out.strip(), "row")
        self.assertEqual(err, "")

    def test_env_profile_is_the_default_and_invalid_falls_back(self) -> None:
        with patch.dict(os.environ, {"VCLI_PROFILE": "agent"}):
            profile, _, compact_json, quiet, _ = cli._output_settings(
                argparse.Namespace(), "project.validate"
            )
        self.assertEqual(profile, "agent")
        self.assertTrue(compact_json)
        self.assertTrue(quiet)

        with patch.dict(os.environ, {"VCLI_PROFILE": "nonsense"}):
            self.assertEqual(
                cli._output_settings(argparse.Namespace(), "project.validate")[0],
                "human",
            )

    def test_explicit_quiet_works_in_human_profile(self) -> None:
        args = argparse.Namespace(profile="human", quiet=True)
        _, as_json, _, quiet, _ = cli._output_settings(args, "comp.set")
        self.assertFalse(as_json)
        self.assertTrue(quiet)


if __name__ == "__main__":
    unittest.main()
