"""Tests for unified Harness gate, guard, auto-layout, blueprint builder, and comparator."""

from __future__ import annotations

import io
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image

HARNESS_ROOT = Path(__file__).resolve().parents[1]
if str(HARNESS_ROOT) not in sys.path:
    sys.path.insert(0, str(HARNESS_ROOT))

from harness import (  # noqa: E402
    BusinessOracle,
    CliExecutor,
    EvidencePackageWriter,
    ExecutionPolicy,
    ExecutionResult,
    ExecutionStatus,
    PixelAuditVerifier,
    PolicyViolation,
    ProjectBlueprint,
    ProjectBuilder,
    ToolGateway,
    WriteGuard,
    compare_projects,
)
from harness.layout import compute_canvas_layout, route_orthogonal_wires  # noqa: E402
from vision_cli import xml_store as xs  # noqa: E402
from vision_cli.config import RuntimeConfig  # noqa: E402


class PolicyGateTests(unittest.TestCase):
    def test_read_only_policy_blocks_mutations_and_lifecycle(self) -> None:
        gw = ToolGateway.for_policy(HARNESS_ROOT, ExecutionPolicy.read_only(allowed_projects=("demo",)))
        for blocked_cmd in (
            ["comp", "set", "demo", "a.b=1", "--apply"],
            ["host", "start", "--project", "demo"],
            ["attr", "set", "a.b=1"],
            ["project", "validate", "other_proj"],
        ):
            res = gw.invoke(blocked_cmd)
            self.assertFalse(res["allowed"], f"should block {blocked_cmd}")

    def test_offline_build_allows_scoped_apply_but_blocks_host_and_other_project(self) -> None:
        policy = ExecutionPolicy.offline_build(allowed_projects=("target_proj",), allow_apply=True)
        policy.check_argv(["project", "sync", "target_proj", "--plan", "p.json", "--apply"])
        with self.assertRaises(PolicyViolation):
            policy.check_argv(["project", "sync", "other_proj", "--plan", "p.json", "--apply"])
        with self.assertRaises(PolicyViolation):
            policy.check_argv(["host", "start", "--project", "target_proj"])


class WriteGuardTests(unittest.TestCase):
    def test_write_guard_preserves_anchor_when_write_fails(self) -> None:
        fake_exec = mock.MagicMock(spec=CliExecutor)

        def side_effect(args, **_kwargs):
            if args[:2] == ["host", "status"]:
                return ExecutionResult(tuple(args), ExecutionStatus.COMPLETED, 0, True, "host.status", "ok", {"running": True, "pids": [1]}, None, "", "", 1.0)
            if args[:2] == ["host", "verify"]:
                return ExecutionResult(tuple(args), ExecutionStatus.COMPLETED, 0, True, "host.verify", "ok", {
                    "checks": [
                        {"name": "process", "ok": True},
                        {"name": "project_identity", "ok": True},
                        {"name": "webapi", "ok": True},
                    ],
                    "components": ["颜色统计工具-5"],
                }, None, "", "", 1.0)
            if args[:2] == ["attr", "info"]:
                return ExecutionResult(tuple(args), ExecutionStatus.COMPLETED, 0, True, "attr.info", "ok", {
                    "attributes": [{"name": "区域位置", "value": "(10,10),(50,50)", "type": 100, "range": ""}],
                }, None, "", "", 1.0)
            if args[:2] == ["attr", "get"]:
                return ExecutionResult(tuple(args), ExecutionStatus.COMPLETED, 0, True, "attr.get", "ok", {
                    "values": {"颜色统计工具-5.区域位置": "(10,10),(50,50)"},
                }, None, "", "", 1.0)
            if args[:2] == ["attr", "set"]:
                return ExecutionResult(tuple(args), ExecutionStatus.TIMEOUT, None, False, "timeout", "timeout", {}, "timed out", "", "", 60000.0)
            raise AssertionError(f"unexpected call: {args}")

        fake_exec.run.side_effect = side_effect
        guard = WriteGuard(fake_exec)
        outcome = guard.mutate_runtime("demo", "颜色统计工具-5.区域位置", "(20,20),(40,40)")
        self.assertFalse(outcome.ok)
        self.assertIsNotNone(outcome.anchor)
        self.assertEqual(outcome.anchor.previous_value, "(10,10),(50,50)")


class AutoLayoutTests(unittest.TestCase):
    def test_dag_layout_and_orthogonal_wires_pass_strict_check(self) -> None:
        boxes = compute_canvas_layout(
            ["cam", "det", "agg", "ctrl"],
            [("cam", "det"), ("det", "agg"), ("agg", "ctrl"), ("agg", "ctrl")],
        )
        self.assertLess(boxes["cam"].x2, boxes["det"].x1)
        self.assertLess(boxes["det"].x2, boxes["agg"].x1)
        self.assertLess(boxes["agg"].x2, boxes["ctrl"].x1)
        wires = route_orthogonal_wires(
            boxes,
            [
                ("cam", "图像发送槽", "det", "图像接收槽"),
                ("det", "检测结果发送槽", "agg", "检测结果接收槽位0"),
                ("agg", "正确结果发送槽", "ctrl", "OK"),
                ("agg", "错误结果发送槽", "ctrl", "NG"),
            ],
        )
        for wire in wires:
            checked = xs.check_line_points(wire)
            self.assertTrue(checked.endswith(","))
        # Two parallel branches between agg and ctrl must have distinct corridors
        self.assertNotEqual(wires[2], wires[3])


class BlueprintBuilderAndCompareTests(unittest.TestCase):
    def test_build_from_scratch_in_isolated_dir_and_compare(self) -> None:
        real_cfg = RuntimeConfig.load()
        donor_xml = real_cfg.project_dir / "cli_gray_round2_20261127.xml"
        if not donor_xml.is_file():
            self.skipTest("donor project cli_gray_round2_20261127.xml not present")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            proj_dir = tmp_path / "projects"
            state_dir = tmp_path / "state"
            proj_dir.mkdir()
            shutil.copy2(donor_xml, proj_dir / "donor.xml")

            # Create a dummy sample image dir so project resources check passes cleanly
            img_dir = tmp_path / "samples"
            img_dir.mkdir()
            Image.new("RGB", (64, 64), (180, 180, 180)).save(img_dir / "01.bmp")

            bp = ProjectBlueprint.from_mapping({
                "project": "built_gray",
                "default_from_project": "donor",
                "ensure_webapi": True,
                "webapi_port": 8090,
                "nodes": [
                    {
                        "alias": "cam",
                        "type": "虚拟相机设备",
                        "props": {"图像文件夹路径": str(img_dir), "是否循环发送": "true"},
                    },
                    {
                        "alias": "det",
                        "type": "图像检测器",
                        "tools": [
                            {
                                "type": "颜色统计工具",
                                "alias": "gray",
                                "props": {"区域位置": "(10,10),(40,40)"},
                            }
                        ],
                    },
                    {"alias": "agg", "type": "检测结果综合"},
                ],
                "edges": [
                    {"source": "cam:图像发送槽", "target": "det:图像接收槽", "slot_type": "1"},
                    {"source": "det:检测结果发送槽", "target": "agg:检测结果接收槽位0", "slot_type": "1"},
                ],
            })

            builder = ProjectBuilder(
                HARNESS_ROOT,
                policy=ExecutionPolicy.offline_build(allowed_projects=("built_gray",), allow_apply=True),
                bin_dir=real_cfg.bin_dir,
                project_dir=proj_dir,
                state_dir=state_dir,
            )
            ev_dir = tmp_path / "evidence" / "build_01"
            outcome = builder.build(bp, apply=True, evidence_dir=ev_dir)
            self.assertTrue(outcome.ok, outcome.error)
            self.assertTrue(outcome.static_verify and outcome.static_verify.passed)
            self.assertTrue((proj_dir / "built_gray.xml").is_file())
            self.assertTrue(EvidencePackageWriter.verify(ev_dir)["valid"])

            # Compare newly built project against itself and against donor
            ex = CliExecutor(
                HARNESS_ROOT,
                policy=ExecutionPolicy.read_only(allowed_projects=("built_gray", "donor")),
                bin_dir=real_cfg.bin_dir,
                project_dir=proj_dir,
                state_dir=state_dir,
            )
            self_cmp = compare_projects(ex, "built_gray", "built_gray")
            self.assertTrue(self_cmp["ok"])
            donor_cmp = compare_projects(ex, "built_gray", "donor")
            self.assertTrue(donor_cmp["structural"]["equal"] is False)


class VerifierUnitTests(unittest.TestCase):
    def test_pixel_audit_and_business_oracle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            img_path = Path(tmp) / "test.jpg"
            img = Image.new("RGB", (40, 20), (180, 180, 180))
            img.save(img_path, format="JPEG")
            import hashlib

            sha = hashlib.sha256(img_path.read_bytes()).hexdigest()
            px = PixelAuditVerifier.audit(
                {"path": str(img_path), "sha256": sha},
                {"width": 40, "height": 20, "gray_mean": 180.0, "gray_mean_tolerance": 2.0},
            )
            self.assertTrue(px.passed)

            bo = BusinessOracle.evaluate(
                {"实际均值": "180;", "是否合格": "true"},
                {"equals": {"是否合格": True}, "ranges": {"实际均值": {"min": 150, "max": 210}}},
            )
            self.assertTrue(bo.passed)


if __name__ == "__main__":
    unittest.main()
