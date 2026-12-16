"""Focused tests for online write safety: checkpoints, postflight and evidence."""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HARNESS_ROOT = Path(__file__).resolve().parents[1]
if str(HARNESS_ROOT) not in sys.path:
    sys.path.insert(0, str(HARNESS_ROOT))

from vision_cli import evidence  # noqa: E402
from vision_cli import host_client as hc  # noqa: E402
from vision_cli.config import RuntimeConfig  # noqa: E402
from vision_cli.domains import runtime as rt_dom  # noqa: E402
from vision_cli.envelope import CommandResult, run_command  # noqa: E402
from vision_cli.errors import UsageError, ValidationError  # noqa: E402


def _make_cfg(root: Path) -> RuntimeConfig:
    return RuntimeConfig.load(
        bin_dir=root / "bin",
        project_dir=root / "Project",
        state_dir=root / ".state",
    )


def _checkpoint_result(checkpoint_id: str = "cp1") -> CommandResult:
    return CommandResult(data={
        "checkpoint_id": checkpoint_id,
        "path": f"{checkpoint_id}.json",
        "count": 2,
        "project": "stub_proj",
        "attrs": {"A.x": "1", "A.y": "1"},
    })


def _set_result() -> dict:
    return {
        "writes": [{"attribute": "A.x", "readback": "2", "consistent": True}],
        "transport": "http",
        "readback_source": "independent_get",
    }


class AttrSetSafetyTests(unittest.TestCase):
    def test_checkpoint_runs_before_write_and_adds_receipt_fields(self) -> None:
        cfg = _make_cfg(Path(tempfile.mkdtemp()))
        order: list[tuple[str, object]] = []

        def fake_checkpoint(cfg, targets, *, name=None, project=None, url=None):
            order.append(("checkpoint", list(targets)))
            return _checkpoint_result()

        def fake_set(base, pairs, *, strict=False):
            order.append(("set", list(pairs)))
            return _set_result()

        with (
            mock.patch.object(rt_dom, "attr_checkpoint", side_effect=fake_checkpoint),
            mock.patch.object(hc, "discover_base", return_value="http://stub/mvp/"),
            mock.patch.object(hc, "set_attributes_verified", side_effect=fake_set),
        ):
            res = rt_dom.attr_set(cfg, ["A.x=2", "A.y=3"], checkpoint=True)

        self.assertEqual([row[0] for row in order], ["checkpoint", "set"])
        self.assertEqual(order[0][1], ["A"])
        self.assertEqual(res.data["checkpoint_id"], "cp1")
        self.assertEqual(res.data["checkpoint_components"], ["A"])
        self.assertEqual(res.data["checkpoint"]["count"], 2)
        # Existing receipt fields remain intact and unchanged.
        self.assertFalse(res.data["persisted_to_xml"])
        self.assertFalse(res.data["persist_queued"])
        self.assertEqual(res.data["effect_tier"], "applied_to_host_runtime")
        self.assertEqual(res.data["writes"][0]["readback"], "2")
        self.assertNotIn("postflight", res.data)

    def test_without_flags_preserves_legacy_behavior(self) -> None:
        cfg = _make_cfg(Path(tempfile.mkdtemp()))
        with (
            mock.patch.object(rt_dom, "attr_checkpoint") as checkpoint,
            mock.patch.object(hc, "discover_base", return_value="http://stub/mvp/"),
            mock.patch.object(hc, "set_attributes_verified", return_value=_set_result()),
            mock.patch.object(hc, "get_attributes") as get_attrs,
        ):
            res = rt_dom.attr_set(cfg, ["A.x=2"])

        checkpoint.assert_not_called()
        get_attrs.assert_not_called()
        self.assertNotIn("checkpoint", res.data)
        self.assertNotIn("checkpoint_id", res.data)
        self.assertNotIn("postflight", res.data)
        self.assertFalse(res.data["persisted_to_xml"])

    def test_write_failure_rolls_back_and_keeps_original_error(self) -> None:
        cfg = _make_cfg(Path(tempfile.mkdtemp()))
        rollback_mock = mock.Mock(return_value=CommandResult(
            data={"checkpoint_id": "cp1", "restored_count": 2}
        ))

        def fail_set(base, pairs, *, strict=False):
            raise ValidationError("write failed", details={"writes": []})

        with (
            mock.patch.object(rt_dom, "attr_checkpoint", return_value=_checkpoint_result()),
            mock.patch.object(rt_dom, "attr_rollback", rollback_mock),
            mock.patch.object(hc, "discover_base", return_value="http://stub/mvp/"),
            mock.patch.object(hc, "set_attributes_verified", side_effect=fail_set),
        ):
            with self.assertRaises(ValidationError) as ctx:
                rt_dom.attr_set(
                    cfg, ["A.x=2"], checkpoint=True, rollback_on_failure=True
                )

        rollback_mock.assert_called_once()
        self.assertIn("write failed", str(ctx.exception))
        self.assertEqual(ctx.exception.details["rollback"]["ok"], True)
        self.assertEqual(ctx.exception.details["rollback"]["restored_count"], 2)
        self.assertEqual(ctx.exception.details["checkpoint"]["checkpoint_id"], "cp1")
        # Written then restored: a proven change, never ``unchanged``.
        self.assertEqual(ctx.exception.details["write_state"], "mismatch")

    def test_write_failure_without_rollback_flag_does_not_rollback(self) -> None:
        cfg = _make_cfg(Path(tempfile.mkdtemp()))
        rollback_mock = mock.Mock()

        def fail_set(base, pairs, *, strict=False):
            raise ValidationError("write failed", details={})

        with (
            mock.patch.object(rt_dom, "attr_checkpoint", return_value=_checkpoint_result()),
            mock.patch.object(rt_dom, "attr_rollback", rollback_mock),
            mock.patch.object(hc, "discover_base", return_value="http://stub/mvp/"),
            mock.patch.object(hc, "set_attributes_verified", side_effect=fail_set),
        ):
            with self.assertRaises(ValidationError) as ctx:
                rt_dom.attr_set(cfg, ["A.x=2"], checkpoint=True)

        rollback_mock.assert_not_called()
        self.assertNotIn("rollback", ctx.exception.details)
        self.assertEqual(ctx.exception.details["checkpoint"]["checkpoint_id"], "cp1")

    def test_persist_still_queues_after_checkpoint(self) -> None:
        cfg = _make_cfg(Path(tempfile.mkdtemp()))
        plan = Path(tempfile.mkdtemp()) / "plan.json"
        with (
            mock.patch.object(rt_dom, "attr_checkpoint", return_value=_checkpoint_result()),
            mock.patch.object(hc, "discover_base", return_value="http://stub/mvp/"),
            mock.patch.object(hc, "set_attributes_verified", return_value=_set_result()),
            mock.patch.object(rt_dom, "queue_persist_writes", return_value=plan) as queue,
        ):
            res = rt_dom.attr_set(
                cfg, ["A.x=2"], checkpoint=True, persist=True, project="stub_proj"
            )

        queue.assert_called_once()
        self.assertTrue(res.data["persist_queued"])
        self.assertEqual(res.data["persist_plan"], str(plan))
        self.assertEqual(res.data["checkpoint_id"], "cp1")
        self.assertEqual(res.data["effect_tier"], "applied_to_host_runtime_queued_persist")


class AttrSetCliWiringTests(unittest.TestCase):
    """The CLI must wire safety flags so they cannot silently do nothing."""

    def _handler_call(self, *extra: str) -> mock.Mock:
        from vision_cli.cli import build_parser

        args = build_parser().parse_args(["attr", "set", "A.x=2", *extra])
        with mock.patch.object(rt_dom, "attr_set", return_value=CommandResult(data={})) as patched:
            args.handler(args)
        return patched

    def test_rollback_on_failure_implies_a_checkpoint(self) -> None:
        kwargs = self._handler_call("--rollback-on-failure").call_args.kwargs
        self.assertTrue(kwargs["checkpoint"])
        self.assertTrue(kwargs["rollback_on_failure"])

    def test_no_checkpoint_still_disables_it(self) -> None:
        kwargs = self._handler_call("--rollback-on-failure", "--no-checkpoint").call_args.kwargs
        self.assertFalse(kwargs["checkpoint"])


class PersistTargetTests(unittest.TestCase):
    def test_unresolvable_project_fails_before_any_write(self) -> None:
        cfg = _make_cfg(Path(tempfile.mkdtemp()))
        write = mock.Mock(return_value=_set_result())
        with (
            mock.patch.object(rt_dom, "attr_checkpoint", return_value=_checkpoint_result()) as checkpoint,
            mock.patch.object(hc, "discover_base", return_value="http://stub/mvp/"),
            mock.patch.object(hc, "set_attributes_verified", write),
            mock.patch.object(hc, "get_attributes", side_effect=OSError("host gone")),
        ):
            with self.assertRaises(ValidationError) as ctx:
                rt_dom.attr_set(cfg, ["A.x=2"], checkpoint=True, persist=True)

        write.assert_not_called()
        checkpoint.assert_not_called()
        self.assertIn("--project", str(ctx.exception))

    def test_queue_failure_keeps_the_written_receipt(self) -> None:
        cfg = _make_cfg(Path(tempfile.mkdtemp()))
        with (
            mock.patch.object(hc, "discover_base", return_value="http://stub/mvp/"),
            mock.patch.object(hc, "set_attributes_verified", return_value=_set_result()),
            mock.patch.object(
                rt_dom, "queue_persist_writes", side_effect=ValidationError("持久化计划损坏")
            ),
        ):
            with self.assertRaises(ValidationError) as ctx:
                rt_dom.attr_set(cfg, ["A.x=2"], persist=True, project="stub_proj")

        self.assertTrue(ctx.exception.partial)
        self.assertEqual(ctx.exception.details["writes"], _set_result()["writes"])
        self.assertEqual(ctx.exception.details["effect_tier"], "applied_to_host_runtime")
        self.assertEqual(ctx.exception.details["persist_project"], "stub_proj")


class PostflightTests(unittest.TestCase):
    def test_postflight_ok_across_frames(self) -> None:
        cfg = _make_cfg(Path(tempfile.mkdtemp()))
        values = {"A.x": "2", "A.y": "3"}
        with (
            mock.patch.object(hc, "discover_base", return_value="http://stub/mvp/"),
            mock.patch.object(hc, "set_attributes_verified", return_value=_set_result()),
            mock.patch.object(hc, "get_attributes", return_value=dict(values)) as get_attrs,
        ):
            res = rt_dom.attr_set(
                cfg, ["A.x=2"], verify=["A.x=2", "A.y=3"], verify_frames=2
            )

        self.assertEqual(get_attrs.call_count, 2)
        postflight = res.data["postflight"]
        self.assertTrue(postflight["ok"])
        self.assertEqual(postflight["frames"], 2)
        self.assertEqual(len(postflight["checks"]), 4)
        self.assertTrue(all(check["ok"] for check in postflight["checks"]))

    def test_postflight_mismatch_marks_partial_and_rolls_back(self) -> None:
        cfg = _make_cfg(Path(tempfile.mkdtemp()))
        rollback_mock = mock.Mock(return_value=CommandResult(
            data={"checkpoint_id": "cp1", "restored_count": 2}
        ))
        with (
            mock.patch.object(rt_dom, "attr_checkpoint", return_value=_checkpoint_result()),
            mock.patch.object(rt_dom, "attr_rollback", rollback_mock),
            mock.patch.object(hc, "discover_base", return_value="http://stub/mvp/"),
            mock.patch.object(hc, "set_attributes_verified", return_value=_set_result()),
            mock.patch.object(hc, "get_attributes", return_value={"A.x": "1"}),
        ):
            with self.assertRaises(ValidationError) as ctx:
                rt_dom.attr_set(
                    cfg,
                    ["A.x=2"],
                    checkpoint=True,
                    verify=["A.x=2"],
                    rollback_on_postflight_failure=True,
                )

        rollback_mock.assert_called_once()
        self.assertTrue(ctx.exception.partial)
        self.assertIn("postflight", str(ctx.exception))
        details = ctx.exception.details
        self.assertFalse(details["postflight"]["ok"])
        self.assertFalse(details["postflight"]["checks"][0]["ok"])
        self.assertEqual(details["postflight"]["checks"][0]["actual"], "1")
        self.assertEqual(details["rollback"]["ok"], True)
        self.assertEqual(details["checkpoint_id"], "cp1")

    def test_postflight_mismatch_without_rollback_leaves_write_applied(self) -> None:
        cfg = _make_cfg(Path(tempfile.mkdtemp()))
        with (
            mock.patch.object(hc, "discover_base", return_value="http://stub/mvp/"),
            mock.patch.object(hc, "set_attributes_verified", return_value=_set_result()),
            mock.patch.object(hc, "get_attributes", return_value={"A.x": "9"}),
        ):
            with self.assertRaises(ValidationError) as ctx:
                rt_dom.attr_set(cfg, ["A.x=2"], verify=["A.x=2"])

        self.assertTrue(ctx.exception.partial)
        self.assertNotIn("rollback", ctx.exception.details)
        self.assertFalse(ctx.exception.details["postflight"]["ok"])

    def test_postflight_read_failure_is_structured(self) -> None:
        cfg = _make_cfg(Path(tempfile.mkdtemp()))
        with (
            mock.patch.object(hc, "discover_base", return_value="http://stub/mvp/"),
            mock.patch.object(hc, "set_attributes_verified", return_value=_set_result()),
            mock.patch.object(
                hc, "get_attributes", side_effect=RuntimeError("read transport down")
            ),
        ):
            with self.assertRaises(ValidationError) as ctx:
                rt_dom.attr_set(cfg, ["A.x=2"], verify=["A.x=2"])

        self.assertTrue(ctx.exception.partial)
        postflight = ctx.exception.details["postflight"]
        self.assertFalse(postflight["ok"])
        self.assertEqual(postflight["checks"][0]["actual"], None)
        self.assertIn("read transport down", postflight["checks"][0]["error"])

    def test_invalid_verify_frames_is_usage_error(self) -> None:
        cfg = _make_cfg(Path(tempfile.mkdtemp()))
        with self.assertRaises(UsageError):
            rt_dom.attr_set(cfg, ["A.x=2"], verify=["A.x=2"], verify_frames=0)


class EvidenceBundleTests(unittest.TestCase):
    def test_failure_writes_evidence_bundle_and_exposes_path(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td))

            def fail_fn() -> CommandResult:
                raise ValidationError("boom", details={"component": "A"})

            buf = io.StringIO()
            with (
                mock.patch.object(sys, "stdout", buf),
                mock.patch.dict(os.environ, {"VCLI_EVIDENCE": "0"}),
            ):
                rc = run_command(
                    "attr.set",
                    True,
                    fail_fn,
                    evidence_cfg=cfg,
                    argv=["attr", "set", "A.x=2"],
                )

            self.assertEqual(rc, 4)
            payload = json.loads(buf.getvalue())
            evidence_dir = Path(payload["data"]["evidence_dir"])
            self.assertEqual(payload["evidence_dir"], str(evidence_dir))
            self.assertTrue(evidence_dir.is_dir())
            command = json.loads((evidence_dir / "command.json").read_text(encoding="utf-8"))
            self.assertEqual(command["operation"], "attr.set")
            self.assertEqual(command["argv"], ["attr", "set", "A.x=2"])
            stored = json.loads((evidence_dir / "result.json").read_text(encoding="utf-8"))
            self.assertFalse(stored["ok"])
            self.assertEqual(stored["operation"], "attr.set")
            self.assertIn("boom", (evidence_dir / "error.txt").read_text(encoding="utf-8"))

    def test_success_writes_no_evidence_and_keeps_output_stable(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td))
            buf = io.StringIO()
            with mock.patch.object(sys, "stdout", buf):
                rc = run_command(
                    "attr.set",
                    True,
                    lambda: CommandResult(data={"writes": []}, text="OK"),
                    evidence_cfg=cfg,
                    argv=["attr", "set", "A.x=2"],
                )

            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertEqual(payload["data"], {"writes": []})
            self.assertNotIn("evidence_dir", payload)
            self.assertFalse(cfg.evidence_dir.exists())

    def test_usage_error_skips_evidence_unless_enabled(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td))

            def usage_fn() -> CommandResult:
                raise UsageError("bad input")

            with (
                mock.patch.object(sys, "stdout", io.StringIO()),
                mock.patch.dict(os.environ, {"VCLI_EVIDENCE": "0"}),
            ):
                rc = run_command("attr.set", True, usage_fn, evidence_cfg=cfg, argv=["attr", "set"])
            self.assertEqual(rc, 2)
            self.assertFalse(cfg.evidence_dir.exists())

            with (
                mock.patch.object(sys, "stdout", io.StringIO()),
                mock.patch.dict(os.environ, {"VCLI_EVIDENCE": "1"}),
            ):
                rc = run_command("attr.set", True, usage_fn, evidence_cfg=cfg, argv=["attr", "set"])
            self.assertEqual(rc, 2)
            self.assertTrue(cfg.evidence_dir.is_dir())

    def test_write_evidence_never_overwrites_same_trace(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td))
            first = evidence.write_evidence(
                cfg,
                trace_id="tr_same",
                operation="attr.set",
                argv=["attr", "set"],
                result={"ok": False},
                error="first",
                extra={"note.txt": "hello"},
            )
            second = evidence.write_evidence(
                cfg,
                trace_id="tr_same",
                operation="attr.set",
                argv=["attr", "set"],
                result={"ok": False},
                error="second",
            )

            self.assertNotEqual(first, second)
            self.assertIn("first", (first / "error.txt").read_text(encoding="utf-8"))
            self.assertIn("second", (second / "error.txt").read_text(encoding="utf-8"))
            self.assertEqual((first / "note.txt").read_text(encoding="utf-8"), "hello")


if __name__ == "__main__":
    unittest.main()
