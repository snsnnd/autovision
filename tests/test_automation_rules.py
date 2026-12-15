"""Declarative post-command automation rules: load, match, execute and safety."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from argparse import Namespace
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from vision_cli import automation
from vision_cli.config import RuntimeConfig
from vision_cli.envelope import CommandResult


def _cfg(tmp: Path) -> RuntimeConfig:
    return RuntimeConfig.load(
        bin_dir=tmp / "bin",
        project_dir=tmp / "projects",
        state_dir=tmp / "state",
    )


def _rules_path(cfg: RuntimeConfig) -> Path:
    return cfg.state_dir / "automation" / "rules.json"


def _write_rules(
    cfg: RuntimeConfig,
    rules: list[dict],
    *,
    version: int = 1,
    enabled: bool = True,
) -> Path:
    path = _rules_path(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"version": version, "enabled": enabled, "rules": rules}),
        encoding="utf-8",
    )
    return path


def _rule(**overrides) -> dict:
    rule = {
        "id": "r1",
        "on": {"op": "skill.list"},
        "run": {"command": "skill list", "args": []},
        "apply": "never",
        "on_error": "report",
        "allow_mutating": False,
    }
    rule.update(overrides)
    return rule


def _ns(path: Path, **overrides) -> Namespace:
    namespace = Namespace(automation_rules=str(path))
    for key, value in overrides.items():
        setattr(namespace, key, value)
    return namespace


def _result(
    data: dict | None = None,
    *,
    returncode: int = 0,
    phase: str = "ok",
    error: str | None = None,
) -> CommandResult:
    return CommandResult(
        data={} if data is None else data,
        returncode=returncode,
        phase=phase,
        error=error,
    )


def _fake_invoke(calls: list[list[str]], *, returncode: int = 0, phase: str = "ok"):
    def invoke(argv: list[str]) -> CommandResult:
        calls.append(list(argv))
        return CommandResult(
            data={"echo": list(argv)},
            returncode=returncode,
            phase=phase,
            error="child failed" if returncode else None,
        )

    return invoke


class RulesFileTests(unittest.TestCase):
    def test_valid_file_loads_and_validates(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _cfg(Path(td))
            path = _write_rules(
                cfg,
                [
                    {
                        "id": "para-after-cam-config",
                        "on": {"op": "cam.configure"},
                        "when": {"returncode": 0},
                        "run": {
                            "command": "cam para-check",
                            "args": ["--serial", "${data.camera.serial}"],
                        },
                        "apply": "never",
                        "on_error": "report",
                        # cam.para-check is conservatively device-mutating.
                        "allow_mutating": True,
                    }
                ],
            )
            loaded = automation.load_rules(cfg)
            self.assertTrue(loaded.exists)
            self.assertTrue(loaded.enabled)
            self.assertEqual(loaded.errors, ())
            self.assertEqual([rule.id for rule in loaded.rules], ["para-after-cam-config"])
            validated = automation.automation_validate(cfg)
            self.assertEqual(validated.returncode, 0)
            self.assertEqual(validated.data["source"], str(path))
            self.assertTrue(validated.data["valid"])

    def test_missing_file_is_noop_with_validate_warning(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _cfg(Path(td))
            loaded = automation.load_rules(cfg)
            self.assertFalse(loaded.exists)
            self.assertEqual(loaded.rules, ())
            self.assertEqual(loaded.errors, ())
            self.assertTrue(loaded.warnings)
            validated = automation.automation_validate(cfg)
            self.assertEqual(validated.returncode, 0)
            self.assertFalse(validated.data["exists"])
            self.assertTrue(validated.data["warnings"])

    def test_bad_json_and_bad_schema_fail_validate_with_exit_4(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _cfg(Path(td))
            path = _rules_path(cfg)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("{not-json", encoding="utf-8")
            loaded = automation.load_rules(cfg)
            self.assertTrue(loaded.errors)
            self.assertEqual(automation.automation_validate(cfg).returncode, 4)

            _write_rules(cfg, [], version=2)
            loaded = automation.load_rules(cfg)
            self.assertTrue(any("version" in error for error in loaded.errors))
            self.assertEqual(automation.automation_validate(cfg).returncode, 4)

    def test_unknown_op_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _cfg(Path(td))
            _write_rules(cfg, [_rule(on={"op": "no.such.operation"})])
            loaded = automation.load_rules(cfg)
            self.assertTrue(any("on.op" in error for error in loaded.errors))

    def test_mutating_target_requires_allow_mutating(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _cfg(Path(td))
            _write_rules(
                cfg,
                [
                    _rule(
                        run={"command": "comp set", "args": []},
                        allow_mutating=False,
                    )
                ],
            )
            loaded = automation.load_rules(cfg)
            self.assertTrue(
                any("mutating" in error for error in loaded.errors),
                loaded.errors,
            )
            _write_rules(
                cfg,
                [
                    _rule(
                        run={"command": "comp set", "args": []},
                        allow_mutating=True,
                    )
                ],
            )
            self.assertEqual(automation.load_rules(cfg).errors, ())

    def test_apply_always_and_denied_target_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _cfg(Path(td))
            _write_rules(cfg, [_rule(apply="always")])
            loaded = automation.load_rules(cfg)
            self.assertTrue(any('always' in error for error in loaded.errors))

            _write_rules(
                cfg,
                [_rule(run={"command": "daemon status", "args": []})],
            )
            loaded = automation.load_rules(cfg)
            self.assertTrue(any("禁止自动执行目标域" in error for error in loaded.errors))

    def test_run_args_must_be_string_list(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _cfg(Path(td))
            _write_rules(cfg, [_rule(run={"command": "skill list", "args": [1]})])
            loaded = automation.load_rules(cfg)
            self.assertTrue(any("run.args" in error for error in loaded.errors))

            _write_rules(
                cfg,
                [
                    _rule(
                        run={"command": "history clear", "args": ["--apply"]},
                        allow_mutating=True,
                    )
                ],
            )
            loaded = automation.load_rules(cfg)
            self.assertTrue(any("--apply" in error for error in loaded.errors))


class MatchingTests(unittest.TestCase):
    def test_when_matches_returncode_phase_and_data_path(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _cfg(Path(td))
            path = _write_rules(
                cfg,
                [
                    _rule(
                        when={
                            "returncode": 0,
                            "phase": "ok",
                            "data.camera.serial": "SN-1",
                        }
                    )
                ],
            )
            calls: list[list[str]] = []
            parent = _result({"camera": {"serial": "SN-1"}})
            out = automation.apply_after(
                parent,
                args=_ns(path),
                op="skill.list",
                cfg=cfg,
                argv=["skill", "list"],
                invoke=_fake_invoke(calls),
            )
            self.assertEqual(len(calls), 1)
            receipts = out.data["automation"]["rules"]
            self.assertEqual(receipts[0]["id"], "r1")
            self.assertFalse(receipts[0]["skipped"])
            self.assertTrue(receipts[0]["ok"])

    def test_condition_mismatch_does_not_run_or_attach(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _cfg(Path(td))
            path = _write_rules(
                cfg, [_rule(when={"data.camera.serial": "OTHER"})]
            )
            calls: list[list[str]] = []
            parent = _result({"camera": {"serial": "SN-1"}})
            out = automation.apply_after(
                parent,
                args=_ns(path),
                op="skill.list",
                cfg=cfg,
                argv=["skill", "list"],
                invoke=_fake_invoke(calls),
            )
            self.assertEqual(calls, [])
            self.assertIs(out, parent)
            self.assertNotIn("automation", out.data)

    def test_omitted_when_requires_success(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _cfg(Path(td))
            path = _write_rules(cfg, [_rule()])
            calls: list[list[str]] = []
            parent = _result(returncode=1, phase="runtime", error="boom")
            out = automation.apply_after(
                parent,
                args=_ns(path),
                op="skill.list",
                cfg=cfg,
                argv=["skill", "list"],
                invoke=_fake_invoke(calls),
            )
            self.assertEqual(calls, [])
            self.assertIs(out, parent)

    def test_missing_template_path_skips_with_reason(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _cfg(Path(td))
            path = _write_rules(
                cfg,
                [
                    _rule(
                        run={
                            "command": "skill list",
                            "args": ["--domain", "${data.camera.serial}"],
                        }
                    )
                ],
            )
            calls: list[list[str]] = []
            parent = _result({"camera": {}})
            out = automation.apply_after(
                parent,
                args=_ns(path),
                op="skill.list",
                cfg=cfg,
                argv=["skill", "list"],
                invoke=_fake_invoke(calls),
            )
            self.assertEqual(calls, [])
            receipt = out.data["automation"]["rules"][0]
            self.assertTrue(receipt["skipped"])
            self.assertIn("data.camera.serial", receipt["reason"])
            self.assertEqual(out.returncode, parent.returncode)

    def test_no_auto_flag_and_env_disable(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _cfg(Path(td))
            path = _write_rules(cfg, [_rule()])
            calls: list[list[str]] = []
            parent = _result({})
            out = automation.apply_after(
                parent,
                args=_ns(path, no_auto=True),
                op="skill.list",
                cfg=cfg,
                invoke=_fake_invoke(calls),
            )
            self.assertEqual(calls, [])
            self.assertIs(out, parent)

            with mock.patch.dict(os.environ, {automation.NO_AUTO_ENV: "1"}):
                out = automation.apply_after(
                    parent,
                    args=_ns(path),
                    op="skill.list",
                    cfg=cfg,
                    invoke=_fake_invoke(calls),
                )
            self.assertEqual(calls, [])
            self.assertIs(out, parent)

    def test_enabled_false_disables_file(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _cfg(Path(td))
            path = _write_rules(cfg, [_rule()], enabled=False)
            calls: list[list[str]] = []
            parent = _result({})
            out = automation.apply_after(
                parent,
                args=_ns(path),
                op="skill.list",
                cfg=cfg,
                invoke=_fake_invoke(calls),
            )
            self.assertEqual(calls, [])
            self.assertIs(out, parent)

    def test_parent_prefixes_are_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _cfg(Path(td))
            path = _write_rules(cfg, [_rule(on={"op": "*"})])
            for op in ("daemon.status", "automation.list"):
                calls: list[list[str]] = []
                parent = _result({})
                out = automation.apply_after(
                    parent,
                    args=_ns(path),
                    op=op,
                    cfg=cfg,
                    invoke=_fake_invoke(calls),
                )
                self.assertEqual(calls, [], op)
                self.assertIs(out, parent, op)


class ExecutionTests(unittest.TestCase):
    def test_child_argv_uses_cfg_and_substitution_and_receipt_is_attached(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _cfg(Path(td))
            path = _write_rules(
                cfg,
                [
                    _rule(
                        run={
                            "command": "skill list",
                            "args": [
                                "--domain",
                                "${data.camera.serial}",
                                "prefix-${data.count}",
                            ],
                        }
                    )
                ],
            )
            calls: list[list[str]] = []
            parent = _result({"camera": {"serial": "SN-9"}, "count": 3})
            out = automation.apply_after(
                parent,
                args=_ns(path),
                op="skill.list",
                cfg=cfg,
                argv=["skill", "list"],
                invoke=_fake_invoke(calls),
            )
            argv = calls[0]
            self.assertEqual(argv[:6], [
                "--bin-dir", str(cfg.bin_dir),
                "--project-dir", str(cfg.project_dir),
                "--state-dir", str(cfg.state_dir),
            ])
            self.assertEqual(argv[6:], ["skill", "list", "--domain", "SN-9", "prefix-3"])
            receipt = out.data["automation"]["rules"][0]
            self.assertEqual(receipt["op"], "skill.list")
            self.assertEqual(receipt["returncode"], 0)
            self.assertIn("data", receipt)
            # Copy-on-write: the parent object is untouched.
            self.assertNotIn("automation", parent.data)
            self.assertEqual(out.returncode, parent.returncode)

    def test_child_failure_is_recorded_without_changing_parent_rc(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _cfg(Path(td))
            path = _write_rules(cfg, [_rule()])
            calls: list[list[str]] = []
            parent = _result({"value": 1}, returncode=0)
            out = automation.apply_after(
                parent,
                args=_ns(path),
                op="skill.list",
                cfg=cfg,
                invoke=_fake_invoke(calls, returncode=7, phase="runtime"),
            )
            self.assertEqual(out.returncode, 0)
            self.assertEqual(out.data["value"], 1)
            receipt = out.data["automation"]["rules"][0]
            self.assertFalse(receipt["ok"])
            self.assertEqual(receipt["returncode"], 7)
            self.assertEqual(receipt["phase"], "runtime")
            self.assertNotIn("reported", receipt)

    def test_on_error_ignore_marks_not_reported(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _cfg(Path(td))
            path = _write_rules(cfg, [_rule(on_error="ignore")])
            calls: list[list[str]] = []
            out = automation.apply_after(
                _result({}),
                args=_ns(path),
                op="skill.list",
                cfg=cfg,
                invoke=_fake_invoke(calls, returncode=7, phase="runtime"),
            )
            receipt = out.data["automation"]["rules"][0]
            self.assertFalse(receipt["ok"])
            self.assertFalse(receipt["reported"])

    def test_apply_inheritance_rules(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _cfg(Path(td))

            def run(apply_mode: str, parent_argv: list[str]) -> list[str]:
                path = _write_rules(
                    cfg,
                    [
                        _rule(
                            on={"op": "history.clear"},
                            run={"command": "history clear", "args": []},
                            apply=apply_mode,
                            allow_mutating=True,
                        )
                    ],
                )
                calls: list[list[str]] = []
                parent = _result({})
                automation.apply_after(
                    parent,
                    args=_ns(path),
                    op="history.clear",
                    cfg=cfg,
                    argv=parent_argv,
                    invoke=_fake_invoke(calls),
                )
                return calls[0]

            self.assertNotIn(
                "--apply", run("inherit", ["history", "clear"])
            )
            self.assertIn(
                "--apply", run("inherit", ["history", "clear", "--apply"])
            )
            self.assertNotIn(
                "--apply", run("never", ["history", "clear", "--apply"])
            )

    def test_recursion_guard_prevents_child_rules(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _cfg(Path(td))
            path = _write_rules(cfg, [_rule()])
            calls: list[list[str]] = []
            namespace = _ns(path)

            def invoke(argv: list[str]) -> CommandResult:
                calls.append(list(argv))
                if len(calls) > 3:
                    raise AssertionError("automation recursion guard failed")
                # Simulate a child handler trying to re-enter the CLI hook.
                nested = automation.apply_after(
                    _result({}),
                    args=namespace,
                    op="skill.list",
                    cfg=cfg,
                    argv=["skill", "list"],
                    invoke=invoke,
                )
                self.assertNotIn("automation", nested.data)
                return CommandResult(data={}, returncode=0)

            out = automation.apply_after(
                _result({}),
                args=namespace,
                op="skill.list",
                cfg=cfg,
                invoke=invoke,
            )
            self.assertEqual(len(calls), 1)
            self.assertIn("automation", out.data)


class CliReportingTests(unittest.TestCase):
    def test_list_reports_rules_and_errors_read_only(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _cfg(Path(td))
            path = _write_rules(cfg, [_rule()])
            result = automation.automation_list(cfg)
            self.assertEqual(result.returncode, 0)
            self.assertEqual(result.data["source"], str(path))
            self.assertEqual(result.data["count"], 1)
            self.assertEqual(result.data["rules"][0]["id"], "r1")

            _write_rules(cfg, [_rule(on={"op": "unknown.op"})])
            result = automation.automation_list(cfg)
            self.assertEqual(result.returncode, 0)
            self.assertTrue(result.data["errors"])

    def test_validate_exit_4_for_invalid_rules(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _cfg(Path(td))
            _write_rules(cfg, [_rule(apply="always")])
            result = automation.automation_validate(cfg)
            self.assertEqual(result.returncode, 4)
            self.assertEqual(result.phase, "validation")
            self.assertTrue(result.data["errors"])


def _cfg_argv(cfg: RuntimeConfig) -> list[str]:
    """Same overrides the parent handler would resolve from its parsed args."""
    return [
        "--bin-dir", str(cfg.bin_dir),
        "--project-dir", str(cfg.project_dir),
        "--state-dir", str(cfg.state_dir),
    ]


class DaemonHookTests(unittest.TestCase):
    def test_execute_cli_attaches_automation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _cfg(Path(td))
            _write_rules(cfg, [_rule()])
            from vision_cli.daemon import VcliDaemonServer

            server = VcliDaemonServer(cfg, write_state_file=False)
            payload = server.execute_cli(_cfg_argv(cfg) + ["skill", "list"])
            envelope = payload["envelope"]
            self.assertEqual(envelope["operation"], "skill.list")
            self.assertTrue(envelope["ok"], envelope)
            receipts = envelope["data"]["automation"]["rules"]
            self.assertEqual(receipts[0]["id"], "r1")

    def test_execute_cli_honors_no_auto(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _cfg(Path(td))
            _write_rules(cfg, [_rule()])
            from vision_cli.daemon import VcliDaemonServer

            server = VcliDaemonServer(cfg, write_state_file=False)
            payload = server.execute_cli(_cfg_argv(cfg) + ["skill", "list", "--no-auto"])
            envelope = payload["envelope"]
            self.assertTrue(envelope["ok"], envelope)
            self.assertNotIn("automation", envelope["data"])


if __name__ == "__main__":
    unittest.main()
