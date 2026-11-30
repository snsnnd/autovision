"""Tests for slim MCP server, algo/skill/slot CLI, swappable Agents, and 4-stage VisionHarnessLoop."""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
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
    AcceptanceSpec,
    AgentRegistry,
    AgentResponse,
    ClaudeCodeAgent,
    CliExecutor,
    EvidencePackageWriter,
    ExecutionPolicy,
    ExecutionResult,
    ExecutionStatus,
    ProjectBlueprint,
    ProjectBuilder,
    SampleCase,
    ToolGateway,
    TunableParamSpec,
    VisionHarnessLoop,
    import_shared_project,
)
from harness.__main__ import main as harness_cli_main  # noqa: E402
from harness.mcp_server import VisionMcpServer  # noqa: E402
from vision_cli import cli as vcli  # noqa: E402
from vision_cli import xml_store as xs  # noqa: E402
from vision_cli.config import RuntimeConfig  # noqa: E402


class McpServerTests(unittest.TestCase):
    def test_mcp_initialize_list_and_slim_tools(self) -> None:
        real_cfg = RuntimeConfig.load()
        gw = ToolGateway.for_policy(HARNESS_ROOT, ExecutionPolicy.read_only(), bin_dir=real_cfg.bin_dir)
        srv = VisionMcpServer(gw)

        init_resp = srv.handle_request({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
        self.assertEqual(init_resp["result"]["serverInfo"]["name"], "vision-harness")

        list_resp = srv.handle_request({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        tool_names = [t["name"] for t in list_resp["result"]["tools"]]
        self.assertEqual(tool_names, ["vcli_skill", "vcli_read"])

        # Level-1 skill list
        skill_list_resp = srv.handle_request({
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "vcli_skill", "arguments": {"action": "list"}},
        })
        self.assertFalse(skill_list_resp["result"]["isError"])
        p1 = json.loads(skill_list_resp["result"]["content"][0]["text"])
        self.assertTrue(p1["allowed"])
        self.assertIn("algorithms", p1["result"]["data"]["topics"])

        # Level-2 progressive disclosure
        skill_show_resp = srv.handle_request({
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "vcli_skill", "arguments": {"action": "show", "topic": "algorithms"}},
        })
        self.assertFalse(skill_show_resp["result"]["isError"])
        p2 = json.loads(skill_show_resp["result"]["content"][0]["text"])
        self.assertTrue(p2["result"]["ok"])

        # Dynamic context
        skill_ctx_resp = srv.handle_request({
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {"name": "vcli_skill", "arguments": {"action": "context"}},
        })
        self.assertFalse(skill_ctx_resp["result"]["isError"])
        p3 = json.loads(skill_ctx_resp["result"]["content"][0]["text"])
        self.assertGreater(len(p3["result"]["data"]["ready_algorithms"]), 0)

        # Read-only CLI gateway works for read commands and blocks writes
        read_resp = srv.handle_request({
            "jsonrpc": "2.0",
            "id": 6,
            "method": "tools/call",
            "params": {"name": "vcli_read", "arguments": {"argv": ["doctor"]}},
        })
        self.assertFalse(read_resp["result"]["isError"])
        p4 = json.loads(read_resp["result"]["content"][0]["text"])
        self.assertTrue(p4["allowed"])
        self.assertTrue(p4["result"]["ok"])

        blocked_resp = srv.handle_request({
            "jsonrpc": "2.0",
            "id": 7,
            "method": "tools/call",
            "params": {"name": "vcli_read", "arguments": {"argv": ["project", "sync", "x", "--apply"]}},
        })
        self.assertTrue(blocked_resp["result"]["isError"])
        p5 = json.loads(blocked_resp["result"]["content"][0]["text"])
        self.assertFalse(p5["allowed"])


class AgentAdapterTests(unittest.TestCase):
    def test_registry_supports_cc_pi_opencode(self) -> None:
        reg = AgentRegistry()
        for name in ("cc", "pi", "opencode"):
            self.assertIn(name, reg.available())

        cc = reg.create("cc")
        self.assertEqual(cc.name, "cc")

    def test_claude_code_agent_invokes_restricted_mcp_and_parses_structured_output(self) -> None:
        cc = ClaudeCodeAgent(executable="claude.cmd")
        fake_stdout = json.dumps({
            "is_error": False,
            "subtype": "success",
            "session_id": "sess-1",
            "duration_ms": 123,
            "total_cost_usd": 0.01,
            "num_turns": 1,
            "result": "{}",
            "structured_output": {"project": "demo", "nodes": [], "edges": []},
        })
        with mock.patch("subprocess.run") as run_mock:
            run_mock.return_value = subprocess.CompletedProcess(
                args=["claude.cmd"],
                returncode=0,
                stdout=fake_stdout,
                stderr="",
            )
            res = cc.run_json(
                "build demo",
                {"type": "object"},
                cwd=HARNESS_ROOT,
                mcp_server_argv=[sys.executable, "-m", "harness.mcp_server"],
            )
            self.assertTrue(res.ok)
            self.assertEqual(res.structured_output["project"], "demo")
            invoked_cmd = run_mock.call_args[0][0]
            self.assertIn("--strict-mcp-config", invoked_cmd)
            self.assertIn("--tools", invoked_cmd)
            self.assertIn("mcp__vision_harness__*", invoked_cmd)
            self.assertEqual(run_mock.call_args.kwargs["input"], "build demo")


class AlgoSkillAndSlotTests(unittest.TestCase):
    def _run_vcli(self, *args: str) -> dict:
        import contextlib
        import io

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            vcli.main([*args, "--json"])
        return json.loads(buf.getvalue())

    def test_algo_list_info_add_and_multi_slot_fusion(self) -> None:
        real_cfg = RuntimeConfig.load()
        donor_xml = real_cfg.project_dir / "cli_gray_round2_20261127.xml"
        if not donor_xml.is_file():
            self.skipTest("donor project cli_gray_round2_20261127.xml not present")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj_dir = root / "projects"
            state_dir = root / "state"
            img_dir = root / "imgs"
            proj_dir.mkdir()
            img_dir.mkdir()
            shutil.copy2(donor_xml, proj_dir / "donor.xml")
            Image.new("RGB", (24, 24), (160, 160, 160)).save(img_dir / "01.bmp")

            base_flags = [
                "--bin-dir", str(real_cfg.bin_dir),
                "--project-dir", str(proj_dir),
                "--state-dir", str(state_dir),
            ]
            # algo list / info & skill list / show / context
            res_list = self._run_vcli("algo", "list", "--category", "measure", *base_flags)
            self.assertTrue(res_list["ok"])
            self.assertIn("颜色统计工具", [a["name"] for a in res_list["data"]["algorithms"]])

            res_info = self._run_vcli("algo", "info", "颜色统计工具", *base_flags)
            self.assertTrue(res_info["ok"])
            self.assertGreater(len(res_info["data"]["sample_props"]), 0)

            res_sk = self._run_vcli("skill", "show", "acceptance-optimize", *base_flags)
            self.assertTrue(res_sk["ok"])
            self.assertIn("WriteGuard", res_sk["data"]["markdown"])

            # Build multi-detector fusion blueprint to exercise auto slot expansion
            bp = ProjectBlueprint.from_mapping({
                "project": "multi_det",
                "default_from_project": "donor",
                "nodes": [
                    {"alias": "cam", "type": "虚拟相机设备", "props": {"图像文件夹路径": str(img_dir)}},
                    {"alias": "det1", "type": "图像检测器"},
                    {"alias": "det2", "type": "图像检测器"},
                    {"alias": "synth", "type": "检测结果综合"},
                ],
                "edges": [
                    {"source": "cam:图像发送槽", "target": "det1:图像接收槽", "slot_type": "1"},
                    {"source": "cam:图像发送槽", "target": "det2:图像接收槽", "slot_type": "1"},
                    {"source": "det1:检测结果发送槽", "target": "synth:检测结果接收槽位0", "slot_type": "3"},
                    {"source": "det2:检测结果发送槽", "target": "synth:检测结果接收槽位1", "slot_type": "3"},
                ],
            })
            builder = ProjectBuilder(
                HARNESS_ROOT,
                policy=ExecutionPolicy.offline_build(allowed_projects=("multi_det",), allow_apply=True),
                bin_dir=real_cfg.bin_dir,
                project_dir=proj_dir,
                state_dir=state_dir,
            )
            out = builder.build(bp, apply=True)
            self.assertTrue(out.ok, out.error)
            synth_inst = out.instance_map["synth"]
            det1_inst = out.instance_map["det1"]

            # Verify slot count and slot block exist in generated XML
            text = xs.read_text(proj_dir / "multi_det.xml")
            comps = xs.top_component_map(text)
            self.assertEqual(xs.get_prop(xs.own_text(comps[synth_inst]), "输入槽位个数"), "2")
            slot_names = [sn for sn, _ in xs.child_blocks(comps[synth_inst])]
            self.assertIn("检测结果接收槽位1", slot_names)

            # Attach algorithm via vcli algo add onto det1
            res_add = self._run_vcli(
                "algo", "add", "multi_det", det1_inst, "颜色统计工具",
                "--from-project", "donor",
                "--param", "中心均值=190;",
                "--apply",
                *base_flags,
            )
            self.assertTrue(res_add["ok"])
            added_tool = res_add["data"]["added"]
            res_get = self._run_vcli("comp", "get", "multi_det", f"{added_tool}.中心均值", *base_flags)
            self.assertEqual(res_get["data"]["value"], "190;")

            # Verify diagnose command produces 4-stage monitor_profile & triage rules
            res_diag = self._run_vcli("diagnose", "multi_det", *base_flags)
            self.assertTrue(res_diag["ok"])
            self.assertIn("capture", res_diag["data"]["monitor_profile"]["stage_probes"])
            self.assertIn("aggregate", res_diag["data"]["monitor_profile"]["stage_probes"])
            self.assertGreater(len(res_diag["data"]["qapp_bindings"]["output_display_lines"]), 0)

    def test_com_dll_library_discovery_and_ui_schema(self) -> None:
        res_lib = self._run_vcli("algo", "list", "--lib", "PowerCV")
        self.assertTrue(res_lib["ok"])
        names = {a["name"]: a for a in res_lib["data"]["algorithms"]}
        self.assertIn("EX多点直线查找工具", names)
        self.assertIn("PowerCV", names["EX多点直线查找工具"]["library_dlls"])
        self.assertEqual(names["可缩放的形状匹配工具"]["category"], "locate")

        res_ui = self._run_vcli("algo", "info", "结构光测量工具")
        self.assertTrue(res_ui["ok"])
        self.assertIn("分割阈值", res_ui["data"]["ui_schema"]["inputs"])
        self.assertIn("位置参考", res_ui["data"]["ui_schema"]["links"])

        res_ctx = self._run_vcli("skill", "context")
        self.assertTrue(res_ctx["ok"])
        self.assertGreater(len(res_ctx["data"]["library_algorithms"]), len(res_ctx["data"]["ready_algorithms"]))


class HarnessLoopRepairTests(unittest.TestCase):
    def test_loop_repairs_bad_blueprint_on_second_iteration_and_compares(self) -> None:
        real_cfg = RuntimeConfig.load()
        donor_xml = real_cfg.project_dir / "cli_gray_round2_20261127.xml"
        if not donor_xml.is_file():
            self.skipTest("donor project cli_gray_round2_20261127.xml not present")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj_dir = root / "projects"
            state_dir = root / "state"
            img_dir = root / "samples"
            proj_dir.mkdir()
            img_dir.mkdir()
            shutil.copy2(donor_xml, proj_dir / "donor.xml")
            Image.new("RGB", (32, 32), (180, 180, 180)).save(img_dir / "01.bmp")

            prompts_seen: list[str] = []

            class _TwoStepMockAgent:
                name = "mock-agent"

                def run_json(self, prompt, schema, *, cwd, mcp_server_argv=None, timeout_s=180.0):
                    prompts_seen.append(prompt)
                    if len(prompts_seen) == 1:
                        bp = {
                            "project": "repaired_proj",
                            "default_from_project": "donor",
                            "nodes": [
                                {"alias": "cam", "type": "虚拟相机设备", "props": {"图像文件夹路径": str(img_dir)}},
                                {"alias": "det", "type": "图像检测器"},
                            ],
                            "edges": [{"source": "cam:图像发送槽", "target": "det:不存在的槽", "slot_type": "1"}],
                        }
                    else:
                        bp = {
                            "project": "repaired_proj",
                            "default_from_project": "donor",
                            "nodes": [
                                {"alias": "cam", "type": "虚拟相机设备", "props": {"图像文件夹路径": str(img_dir)}},
                                {
                                    "alias": "det",
                                    "type": "图像检测器",
                                    "tools": [{"type": "颜色统计工具", "props": {"区域位置": "(4,4),(20,20)"}}],
                                },
                            ],
                            "edges": [{"source": "cam:图像发送槽", "target": "det:图像接收槽", "slot_type": "1"}],
                        }
                    return AgentResponse(ok=True, agent=self.name, structured_output=bp, raw_text=json.dumps(bp))

            ev_dir = root / "evidence" / "loop1"
            loop = VisionHarnessLoop(
                HARNESS_ROOT,
                agent=_TwoStepMockAgent(),
                bin_dir=real_cfg.bin_dir,
                project_dir=proj_dir,
                state_dir=state_dir,
            )
            res = loop.run(
                "Build a camera-to-detector gray inspection project",
                "repaired_proj",
                reference_project="donor",
                max_iterations=3,
                allow_apply=True,
                evidence_dir=ev_dir,
            )
            self.assertTrue(res.ok, res.reason)
            self.assertEqual(len(res.iterations), 2)
            self.assertIn("不存在接收槽位", prompts_seen[1])
            self.assertIn("vcli_skill", prompts_seen[0])
            self.assertIsNotNone(res.final_compare)
            self.assertTrue(EvidencePackageWriter.verify(ev_dir)["valid"])

    def test_full_four_stage_lifecycle_with_optimize_and_deploy(self) -> None:
        real_cfg = RuntimeConfig.load()
        donor_xml = real_cfg.project_dir / "cli_gray_round2_20261127.xml"
        if not donor_xml.is_file():
            self.skipTest("donor project cli_gray_round2_20261127.xml not present")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj_dir = root / "projects"
            state_dir = root / "state"
            pos_dir = root / "pos_imgs"
            neg_dir = root / "neg_imgs"
            proj_dir.mkdir()
            pos_dir.mkdir()
            neg_dir.mkdir()
            shutil.copy2(donor_xml, proj_dir / "donor.xml")
            Image.new("RGB", (32, 32), (180, 180, 180)).save(pos_dir / "ok.bmp")
            Image.new("RGB", (32, 32), (60, 60, 60)).save(neg_dir / "ng.bmp")

            class _OneShotAgent:
                name = "mock-lifecycle-agent"

                def run_json(self, prompt, schema, *, cwd, mcp_server_argv=None, timeout_s=180.0):
                    bp = {
                        "project": "live_lifecycle_proj",
                        "default_from_project": "donor",
                        "nodes": [
                            {"alias": "cam", "type": "虚拟相机设备", "props": {"图像文件夹路径": str(pos_dir)}},
                            {
                                "alias": "det",
                                "type": "图像检测器",
                                "tools": [{
                                    "type": "颜色统计工具",
                                    "alias": "color_tool",
                                    "props": {"区域位置": "(4,4),(20,20)", "均值范围": "150;"},
                                }],
                            },
                        ],
                        "edges": [{"source": "cam:图像发送槽", "target": "det:图像接收槽", "slot_type": "1"}],
                    }
                    return AgentResponse(ok=True, agent=self.name, structured_output=bp, raw_text=json.dumps(bp))

            # Stateful simulated host backing live CLI commands while keeping offline CLI commands real
            live_state: dict[str, object] = {
                "running": False,
                "image_dir": str(pos_dir),
                "range_val": "150;",  # Too wide at baseline: neg_imgs falsely passes!
            }
            orig_run = CliExecutor.run

            def _ok_res(op: str, data: dict, cmd: list[str]) -> ExecutionResult:
                return ExecutionResult(
                    argv=tuple(cmd),
                    status=ExecutionStatus.COMPLETED,
                    returncode=0,
                    ok=True,
                    operation=op,
                    phase="ok",
                    data=data,
                    error=None,
                    stdout="",
                    stderr="",
                    duration_ms=1.0,
                )

            def hybrid_cli_run(self_exec: CliExecutor, argv, *, timeout_s: float = 30.0, background_possible: bool = False):
                cmd = list(argv)
                if cmd[:2] == ["host", "status"]:
                    return _ok_res(
                        "host.status",
                        {"running": bool(live_state["running"]), "pids": [4242] if live_state["running"] else []},
                        cmd,
                    )
                if cmd[:2] == ["host", "start"]:
                    live_state["running"] = True
                    return _ok_res("host.start", {"pid": 4242, "running": True}, cmd)
                if cmd[:2] == ["host", "stop"]:
                    live_state["running"] = False
                    return _ok_res("host.stop", {"stopped": True}, cmd)
                if cmd[:2] == ["host", "verify"]:
                    running = bool(live_state["running"])
                    return _ok_res(
                        "host.verify",
                        {
                            "passed": running,
                            "project": "live_lifecycle_proj",
                            "state": "running" if running else "stopped",
                            "components": ["虚拟相机设备-2", "图像检测器-3", "颜色统计工具-4"],
                            "checks": [
                                {"name": "process", "ok": running},
                                {"name": "project_identity", "ok": running},
                                {"name": "webapi", "ok": running},
                            ],
                        },
                        cmd,
                    )
                if cmd[:2] == ["attr", "info"]:
                    return _ok_res(
                        "attr.info",
                        {
                            "attributes": [
                                {"name": "图像文件夹路径", "type": "string", "range": ""},
                                {"name": "均值范围", "type": "string", "range": ""},
                            ]
                        },
                        cmd,
                    )
                if cmd[:2] == ["attr", "get"]:
                    key = cmd[2]
                    prop = key.split(".", 1)[1] if "." in key else key
                    val = live_state["image_dir"] if prop == "图像文件夹路径" else live_state["range_val"]
                    return _ok_res("attr.get", {"values": {key: val}}, cmd)
                if cmd[:2] == ["attr", "set"]:
                    writes = []
                    for pair in cmd[2:]:
                        if "=" in pair and not pair.startswith("-"):
                            k, v = pair.split("=", 1)
                            if k.endswith(".图像文件夹路径"):
                                live_state["image_dir"] = v
                            elif k.endswith(".均值范围"):
                                live_state["range_val"] = v
                            writes.append({"key": k, "value": v, "readback": v})
                    return _ok_res("attr.set", {"writes": writes}, cmd)
                if cmd and cmd[0] == "snap":
                    out_arg = Path(cmd[cmd.index("--out") + 1])
                    is_pos = live_state["image_dir"] == str(pos_dir)
                    # pos image mean=180 always passes; neg image mean=60 fails (false positive) if range >= 130
                    range_num = float(str(live_state["range_val"]).rstrip(";") or "30")
                    detected_ok = "true" if (is_pos or range_num >= 130.0) else "false"
                    rgb = (180, 180, 180) if is_pos else (60, 60, 60)
                    out_arg.parent.mkdir(parents=True, exist_ok=True)
                    Image.new("RGB", (32, 32), rgb).save(out_arg)
                    raw_sha = hashlib.sha256(out_arg.read_bytes()).hexdigest()
                    return _ok_res(
                        "snap",
                        {
                            "attrs": {"是否合格": detected_ok},
                            "image": {"path": str(out_arg), "sha256": raw_sha, "width": 32, "height": 32},
                        },
                        cmd,
                    )
                return orig_run(self_exec, cmd, timeout_s=timeout_s, background_possible=background_possible)

            acceptance = AcceptanceSpec.from_mapping({
                "component": "det",
                "attrs": ["是否合格"],
                "wait_s": 0.0,
                "min_pass_rate": 1.0,
                "reference_project": "donor",
                "samples": [
                    {
                        "case_id": "ok_sample",
                        "camera_component": "cam",
                        "image_dir": str(pos_dir),
                        "expected_attrs": {"是否合格": "true"},
                        "ground_truth": "positive",
                    },
                    {
                        "case_id": "ng_sample",
                        "camera_component": "cam",
                        "image_dir": str(neg_dir),
                        "expected_attrs": {"是否合格": "false"},
                        "ground_truth": "negative",
                    },
                ],
                "tunable_params": [
                    {"attribute": "color_tool.均值范围", "candidates": ["150;", "30;"]},
                ],
                "max_optimize_rounds": 3,
            })

            events: list[dict] = []
            ev_dir = root / "evidence" / "full_lifecycle"
            share_dir = root / "share_bundle"
            loop = VisionHarnessLoop(
                HARNESS_ROOT,
                agent=_OneShotAgent(),
                bin_dir=real_cfg.bin_dir,
                project_dir=proj_dir,
                state_dir=state_dir,
            )
            with mock.patch.object(CliExecutor, "run", new=hybrid_cli_run):
                res = loop.run(
                    "Build and tune a gray pass/fail inspection project",
                    "live_lifecycle_proj",
                    acceptance=acceptance,
                    max_iterations=2,
                    allow_apply=True,
                    allow_live=True,
                    auto_approve=True,
                    evidence_dir=ev_dir,
                    share_dir=share_dir,
                    on_event=events.append,
                )

            self.assertTrue(res.ok, res.reason)
            self.assertEqual(res.review_status, "approved")
            self.assertIsNotNone(res.final_optimize)
            self.assertTrue(res.final_optimize["ok"])
            self.assertEqual(res.final_optimize["baseline"]["pass_rate"], 0.5)
            self.assertEqual(res.final_optimize["best_eval"]["pass_rate"], 1.0)
            self.assertIsNotNone(res.final_deploy)
            self.assertTrue(res.final_deploy["ok"])

            # Verify winning parameter was actually persisted to XML by Stage 4 ProjectDeployer
            color_inst = res.final_build.instance_map["color_tool"]
            persisted_xml = xs.read_text(proj_dir / "live_lifecycle_proj.xml")
            tool_blk = xs.top_component_map(persisted_xml)[color_inst]
            self.assertEqual(xs.get_prop(xs.own_text(tool_blk), "均值范围"), "30;")

            # Verify event stream, monitoring, PROJECT_BRIEF.md, share_manifest.json, and evidence bundle
            stages = [e.get("stage") for e in events if "stage" in e]
            for expected_stage in ("plan", "build", "verify_live", "optimize", "deploy", "done"):
                self.assertIn(expected_stage, stages)
            self.assertFalse(live_state["running"])
            self.assertTrue((ev_dir / "PROJECT_BRIEF.md").is_file())
            self.assertTrue((ev_dir / "monitoring" / "monitor_profile.json").is_file())
            self.assertTrue((share_dir / "share_manifest.json").is_file())
            self.assertTrue((share_dir / "PROJECT_BRIEF.md").is_file())
            self.assertTrue(EvidencePackageWriter.verify(ev_dir)["valid"])


class SoftAdvisoryHumanGateAndShareTests(unittest.TestCase):
    def test_soft_advisory_pauses_for_human_review_even_when_samples_fail_then_approves_and_shares(self) -> None:
        real_cfg = RuntimeConfig.load()
        donor_xml = real_cfg.project_dir / "cli_gray_round2_20261127.xml"
        if not donor_xml.is_file():
            self.skipTest("donor project cli_gray_round2_20261127.xml not present")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj_dir = root / "projects"
            state_dir = root / "state"
            img_dir = root / "imgs"
            proj_dir.mkdir()
            img_dir.mkdir()
            shutil.copy2(donor_xml, proj_dir / "donor.xml")
            Image.new("RGB", (32, 32), (180, 180, 180)).save(img_dir / "01.bmp")

            class _OneShotSoftAgent:
                name = "mock-soft-agent"

                def run_json(self, prompt, schema, *, cwd, mcp_server_argv=None, timeout_s=180.0):
                    bp = {
                        "project": "soft_proj",
                        "default_from_project": "donor",
                        "nodes": [
                            {"alias": "cam", "type": "虚拟相机设备", "props": {"图像文件夹路径": str(img_dir)}},
                            {
                                "alias": "det",
                                "type": "图像检测器",
                                "tools": [{"type": "颜色统计工具", "alias": "color_tool", "props": {"均值范围": "30;"}}],
                            },
                        ],
                        "edges": [{"source": "cam:图像发送槽", "target": "det:图像接收槽", "slot_type": "1"}],
                        "rationale": "相机直连灰度颜色统计，软约束验收交由人工复核。",
                    }
                    return AgentResponse(ok=True, agent=self.name, structured_output=bp, raw_text=json.dumps(bp))

            live_state = {"running": False, "image_dir": str(img_dir)}
            orig_run = CliExecutor.run

            def soft_cli_run(self_exec: CliExecutor, argv, *, timeout_s: float = 30.0, background_possible: bool = False):
                cmd = list(argv)
                def _ok(op, data):
                    return ExecutionResult(tuple(cmd), ExecutionStatus.COMPLETED, 0, True, op, "ok", data, None, "", "", 1.0)
                if cmd[:2] == ["host", "status"]:
                    return _ok("host.status", {"running": bool(live_state["running"]), "pids": [101] if live_state["running"] else []})
                if cmd[:2] == ["host", "start"]:
                    live_state["running"] = True
                    return _ok("host.start", {"pid": 101, "running": True})
                if cmd[:2] == ["host", "stop"]:
                    live_state["running"] = False
                    return _ok("host.stop", {"stopped": True})
                if cmd[:2] == ["host", "verify"]:
                    r = bool(live_state["running"])
                    return _ok("host.verify", {
                        "passed": r, "project": "soft_proj", "components": ["虚拟相机设备-2", "图像检测器-3"],
                        "checks": [{"name": "process", "ok": r}, {"name": "project_identity", "ok": r}, {"name": "webapi", "ok": r}],
                    })
                if cmd[:2] == ["attr", "info"]:
                    return _ok("attr.info", {"attributes": [{"name": "图像文件夹路径", "type": "string", "range": ""}]})
                if cmd[:2] == ["attr", "get"]:
                    return _ok("attr.get", {"values": {cmd[2]: live_state["image_dir"]}})
                if cmd[:2] == ["attr", "set"]:
                    writes = []
                    for p in cmd[2:]:
                        if "=" in p and not p.startswith("-"):
                            k, v = p.split("=", 1)
                            writes.append({"key": k, "value": v, "readback": v})
                    return _ok("attr.set", {"writes": writes})
                if cmd and cmd[0] == "snap":
                    out_arg = Path(cmd[cmd.index("--out") + 1])
                    out_arg.parent.mkdir(parents=True, exist_ok=True)
                    Image.new("RGB", (32, 32), (180, 180, 180)).save(out_arg)
                    raw_sha = hashlib.sha256(out_arg.read_bytes()).hexdigest()
                    # Deliberately disagree with acceptance oracle to prove soft-constraint doesn't block human gate
                    return _ok("snap", {"attrs": {"是否合格": "false"}, "image": {"path": str(out_arg), "sha256": raw_sha, "width": 32, "height": 32}})
                return orig_run(self_exec, cmd, timeout_s=timeout_s, background_possible=background_possible)

            acceptance = AcceptanceSpec.from_mapping({
                "component": "det",
                "attrs": ["是否合格"],
                "wait_s": 0.0,
                "strict": False,
                "min_pass_rate": 1.0,
                "samples": [{"case_id": "c1", "camera_component": "cam", "image_dir": str(img_dir), "expected_attrs": {"是否合格": "true"}}],
            })

            ev_dir = root / "ev_soft"
            share_dir = root / "share_soft"
            loop = VisionHarnessLoop(
                HARNESS_ROOT,
                agent=_OneShotSoftAgent(),
                bin_dir=real_cfg.bin_dir,
                project_dir=proj_dir,
                state_dir=state_dir,
            )
            with mock.patch.object(CliExecutor, "run", new=soft_cli_run):
                res = loop.run(
                    "Soft advisory test",
                    "soft_proj",
                    acceptance=acceptance,
                    allow_apply=True,
                    allow_live=True,
                    auto_approve=False,
                    evidence_dir=ev_dir,
                    share_dir=share_dir,
                )

            # Soft-constraint: ok=True, pending_human_review, failed sample recorded for human inspection
            self.assertTrue(res.ok, res.reason)
            self.assertEqual(res.review_status, "pending_human_review")
            self.assertEqual(res.advisory_report["mode"], "soft_advisory")
            self.assertFalse(res.advisory_report["advisory_passed"])
            self.assertEqual(len(res.advisory_report["failed_cases"]), 1)
            self.assertTrue((ev_dir / "PROJECT_BRIEF.md").is_file())
            self.assertTrue((share_dir / "share_manifest.json").is_file())
            self.assertTrue((share_dir / "monitor_profile.json").is_file())
            self.assertFalse(live_state["running"])

            # Human reviews snapshots and approves with an explicit parameter adjustment
            color_inst = res.final_build.instance_map["color_tool"]
            with mock.patch.object(CliExecutor, "run", new=soft_cli_run):
                rc = harness_cli_main([
                    "approve", "soft_proj",
                    "--param", f"{color_inst}.均值范围=45;",
                    "--evidence-dir", str(root / "ev_approved"),
                    "--share-dir", str(root / "share_approved"),
                    "--bin-dir", str(real_cfg.bin_dir),
                    "--project-dir", str(proj_dir),
                    "--state-dir", str(state_dir),
                ])
            self.assertEqual(rc, 0)
            tool_blk = xs.top_component_map(xs.read_text(proj_dir / "soft_proj.xml"))[color_inst]
            self.assertEqual(xs.get_prop(xs.own_text(tool_blk), "均值范围"), "45;")

            # Shared bundle imports cleanly as a new project
            imp_cfg = RuntimeConfig.load(bin_dir=real_cfg.bin_dir, project_dir=root / "imported_projects", state_dir=state_dir)
            imp = import_shared_project(root / "share_approved", imp_cfg, target_name="reused_proj")
            self.assertTrue(imp["ok"])
            self.assertTrue((root / "imported_projects" / "reused_proj.xml").is_file())


if __name__ == "__main__":
    unittest.main()
