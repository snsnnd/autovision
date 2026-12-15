"""CLI-level checks for the orthogonal runtime route flags."""

from __future__ import annotations

import io
import json
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path

HARNESS_ROOT = Path(__file__).resolve().parents[1]
if str(HARNESS_ROOT) not in sys.path:
    sys.path.insert(0, str(HARNESS_ROOT))

from vision_cli import cli
from vision_cli.errors import UsageError
from vision_cli.runtime_route import Execution, Target, Transport, current_route, use_route


class CliRouteFlagTests(unittest.TestCase):
    def test_route_flags_parse_without_touching_legacy_target(self) -> None:
        parser = cli.build_parser()
        args = parser.parse_args([
            "skill", "list", "--transport", "native", "--execution", "direct",
            "--runtime-target", "sandbox",
        ])
        self.assertEqual(args.transport, "native")
        self.assertEqual(args.execution, "direct")
        self.assertEqual(args.runtime_target, "sandbox")
        self.assertFalse(hasattr(args, "target"))

    def test_host_target_flag_remains_available(self) -> None:
        parser = cli.build_parser()
        args = parser.parse_args(["host", "status", "--target", "console"])
        self.assertEqual(args.target, "console")
        self.assertEqual(args.op, "host.status")

    def test_route_normalization_and_alias_conflict(self) -> None:
        parser = cli.build_parser()
        args = parser.parse_args(["skill", "list", "--transport", "http", "--local"])
        route = cli._route_from_args(args)
        self.assertIs(route.transport, Transport.HTTP)
        self.assertIs(route.execution, Execution.DIRECT)
        self.assertIs(route.target, Target.AUTO)

        conflicting = parser.parse_args(["skill", "list", "--local", "--execution", "daemon"])
        with self.assertRaises(UsageError):
            cli._route_from_args(conflicting)

    def test_context_binding_is_scoped(self) -> None:
        self.assertIs(current_route().transport, Transport.AUTO)
        parser = cli.build_parser()
        route = cli._route_from_args(parser.parse_args(["skill", "list", "--transport", "native"]))
        with use_route(route):
            self.assertIs(current_route().transport, Transport.NATIVE)
        self.assertIs(current_route().transport, Transport.AUTO)

    def test_conflict_emits_structured_json(self) -> None:
        out = io.StringIO()
        with redirect_stdout(out):
            rc = cli.main(["--local", "--execution", "daemon", "skill", "list", "--min-json"])
        self.assertEqual(rc, 2)
        payload = json.loads(out.getvalue().strip().splitlines()[-1])
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["returncode"], 2)
        self.assertEqual(payload["phase"], "parse")
        self.assertEqual(payload["code"], "USAGE_ERROR")


if __name__ == "__main__":
    unittest.main()
