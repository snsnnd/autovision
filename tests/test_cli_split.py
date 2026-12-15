"""Contracts for the split ``vision_cli.commands`` parser registration."""

from __future__ import annotations

import argparse
import importlib
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from vision_cli import command_registry as registry
from vision_cli import cli

COMMAND_MODULES = (
    "discovery",
    "editing",
    "project",
    "host",
    "runtime",
    "field",
    "flow",
    "misc",
    "hub",
    "ui",
)


def _subparser(parser: argparse.ArgumentParser, path: tuple[str, ...]) -> argparse.ArgumentParser:
    node = parser
    for name in path:
        action = next(a for a in node._actions if isinstance(a, argparse._SubParsersAction))
        node = action.choices[name]
    return node


class CliSplitTests(unittest.TestCase):
    def test_build_parser_constructs(self) -> None:
        parser = cli.build_parser()
        self.assertIsInstance(parser, argparse.ArgumentParser)
        self.assertIn("vcli", parser.format_usage())

    def test_operation_set_matches_registry(self) -> None:
        parser = cli.build_parser()
        rows = registry.parser_command_metadata(parser)
        operations = [row["operation"] for row in rows]
        self.assertEqual(len(rows), len(registry.COMMAND_REGISTRY))
        self.assertEqual(set(operations), set(registry.COMMAND_REGISTRY))
        # The registry is sorted; the parser keeps the historical help order.
        self.assertEqual(
            [row["command"][0] for row in rows if row["operation"] == "doctor"],
            ["doctor"],
        )
        self.assertEqual(operations[0], "doctor")
        self.assertEqual(operations[-1], "ui.launch")

    def test_key_commands_expose_expected_arguments(self) -> None:
        parser = cli.build_parser()
        cases = {
            ("project", "validate"): {"project", "strict", "with_resources"},
            ("flow", "run"): {
                "spec_file", "spec_json", "name", "vars", "verbose",
                "strict_plan", "stop_after", "max_steps",
            },
            ("attr", "set"): {"pairs", "strict", "persist", "project", "url"},
            ("hub", "deploy"): {
                "repo", "project_hub", "ref", "commit_oid", "pipeline", "wait",
                "poll_seconds", "wait_timeout", "download_artifacts", "apply",
            },
            ("algo", "auto-tune"): {
                "type", "image", "image_limit", "space", "objective",
                "validation_image", "plan_only", "constraints", "strategy",
                "max_evals", "seed", "libs", "wait_ms", "out_dir",
                "apply_component", "persist", "apply",
            },
        }
        for path, expected in cases.items():
            with self.subTest(command=" ".join(path)):
                node = _subparser(parser, path)
                dests = {action.dest for action in node._actions}
                self.assertTrue(expected <= dests, expected - dests)

    def test_validate_parser_registry_passes(self) -> None:
        registry.validate_parser_registry(cli.build_parser())

    def test_command_modules_expose_register(self) -> None:
        package = importlib.import_module("vision_cli.commands")
        self.assertTrue(callable(package.register_all))
        self.assertTrue(callable(package.CommandContext))
        for name in COMMAND_MODULES:
            with self.subTest(module=name):
                module = importlib.import_module(f"vision_cli.commands.{name}")
                self.assertTrue(callable(getattr(module, "register", None)))

    def test_cli_delegates_domain_parsers_and_keeps_helpers(self) -> None:
        source = (ROOT / "vision_cli" / "cli.py").read_text(encoding="utf-8")
        self.assertIn("commands.register_all(sub, common", source)
        self.assertNotIn("sub.add_parser(", source)
        # Registry owners still point at cli.py, so these helpers must stay.
        for helper in (
            "_catalog_list",
            "_catalog_show",
            "_catalog_native_refresh",
            "_snap",
        ):
            self.assertIn(f"def {helper}(", source)

    def test_commands_are_registered_by_domain_modules(self) -> None:
        for name in COMMAND_MODULES:
            with self.subTest(module=name):
                source = (
                    ROOT / "vision_cli" / "commands" / f"{name}.py"
                ).read_text(encoding="utf-8")
                self.assertIn("def register(", source)
                self.assertIn("sub.add_parser(", source)


if __name__ == "__main__":
    unittest.main()
