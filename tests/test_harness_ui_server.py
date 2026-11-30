"""Integration tests for HarnessWebServer (UI assets, REST API, SSE event stream, approve & share)."""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

from PIL import Image

HARNESS_ROOT = Path(__file__).resolve().parents[1]
if str(HARNESS_ROOT) not in sys.path:
    sys.path.insert(0, str(HARNESS_ROOT))

from harness import (  # noqa: E402
    AgentRegistry,
    AgentResponse,
    HarnessWebServer,
    RunManager,
    VisionHarnessLoop,
)
from vision_cli import xml_store as xs  # noqa: E402
from vision_cli.config import RuntimeConfig  # noqa: E402


class HarnessUiServerTests(unittest.TestCase):
    def _http_get(self, url: str) -> tuple[int, str, bytes]:
        with urllib.request.urlopen(url, timeout=10.0) as resp:
            return resp.status, resp.headers.get("Content-Type", ""), resp.read()

    def _http_post_json(self, url: str, payload: dict) -> tuple[int, dict]:
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10.0) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))

    def test_workbench_ui_sse_diagnose_approve_and_share(self) -> None:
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
            sample_img = img_dir / "01.bmp"
            Image.new("RGB", (32, 32), (180, 180, 180)).save(sample_img)

            class _MockUiAgent:
                name = "mock-ui-agent"

                def run_json(self, prompt, schema, *, cwd, mcp_server_argv=None, timeout_s=180.0):
                    bp = {
                        "project": "ui_demo_proj",
                        "default_from_project": "donor",
                        "nodes": [
                            {"alias": "cam", "type": "虚拟相机设备", "props": {"图像文件夹路径": str(img_dir)}},
                            {
                                "alias": "det",
                                "type": "图像检测器",
                                "tools": [{"type": "颜色统计工具", "alias": "color_tool", "props": {"均值范围": "80;"}}],
                            },
                        ],
                        "edges": [{"source": "cam:图像发送槽", "target": "det:图像接收槽", "slot_type": "1"}],
                        "rationale": "UI 工作台测试工程",
                    }
                    return AgentResponse(ok=True, agent=self.name, structured_output=bp, raw_text=json.dumps(bp))

            def _loop_factory(h_root, *, agent="cc", bin_dir=None, project_dir=None, state_dir=None):
                return VisionHarnessLoop(
                    h_root,
                    agent=_MockUiAgent(),
                    bin_dir=bin_dir,
                    project_dir=project_dir,
                    state_dir=state_dir,
                )

            mgr = RunManager(
                HARNESS_ROOT,
                bin_dir=real_cfg.bin_dir,
                project_dir=proj_dir,
                state_dir=state_dir,
                loop_factory=_loop_factory,
            )
            srv = HarnessWebServer(mgr, host="127.0.0.1", port=0)
            host, port = srv.start(open_browser=False)
            base = f"http://{host}:{port}"
            try:
                # 1. Static workbench assets
                for asset_path, ctype in (("/", "text/html"), ("/styles.css", "text/css"), ("/app.js", "application/javascript")):
                    code, got_ct, body = self._http_get(base + asset_path)
                    self.assertEqual(code, 200)
                    self.assertIn(ctype, got_ct)
                    self.assertGreater(len(body), 200)

                # 2. Overview, algos, project details, and diagnose APIs
                _, _, ov_raw = self._http_get(f"{base}/api/overview")
                ov = json.loads(ov_raw.decode("utf-8"))
                self.assertTrue(ov["ok"])
                self.assertIn("donor", [p["name"] for p in ov["projects"]])

                _, _, al_raw = self._http_get(f"{base}/api/algos?lib=PowerCV")
                al = json.loads(al_raw.decode("utf-8"))
                self.assertGreater(al["count"], 0)
                lib_names = [x["name"] for x in al.get("libraries", [])]
                self.assertIn("HWBarCode", lib_names)
                self.assertGreaterEqual(len(lib_names), 19)

                _, _, diag_raw = self._http_get(f"{base}/api/diagnose/donor")
                diag = json.loads(diag_raw.decode("utf-8"))
                self.assertTrue(diag["ok"])
                self.assertIn("stage_probes", diag["monitor_profile"])

                # 3. Start run + consume SSE event stream until finished
                st_code, started = self._http_post_json(f"{base}/api/runs", {
                    "goal": "Build UI demo project",
                    "project": "ui_demo_proj",
                    "reference_project": "donor",
                    "allow_apply": True,
                    "allow_live": False,
                })
                self.assertEqual(st_code, 201)
                run_id = started["run"]["run_id"]

                with urllib.request.urlopen(f"{base}/api/runs/{run_id}/events", timeout=20.0) as sse_resp:
                    raw_sse = sse_resp.read().decode("utf-8")
                self.assertIn("event: step", raw_sse)
                self.assertIn("event: finished", raw_sse)
                self.assertIn('"stage": "plan"', raw_sse)
                self.assertIn('"stage": "build"', raw_sse)

                # 4. Human approve endpoint updates XML & produces share bundle
                _, _, run_raw = self._http_get(f"{base}/api/runs/{run_id}")
                run_detail = json.loads(run_raw.decode("utf-8"))["run"]
                color_inst = run_detail["result"]["final_build"]["instance_map"]["color_tool"]

                ap_code, ap_out = self._http_post_json(f"{base}/api/runs/{run_id}/approve", {
                    "params": {f"{color_inst}.均值范围": "35;"},
                })
                self.assertEqual(ap_code, 200)
                self.assertTrue(ap_out["ok"])
                tool_blk = xs.top_component_map(xs.read_text(proj_dir / "ui_demo_proj.xml"))[color_inst]
                self.assertEqual(xs.get_prop(xs.own_text(tool_blk), "均值范围"), "35;")
                self.assertTrue(Path(ap_out["brief_path"]).is_file())
                self.assertTrue(Path(ap_out["share_bundle"]["manifest_path"]).is_file())

                # 5. Share endpoint & artifact security check
                sh_code, sh_out = self._http_post_json(f"{base}/api/projects/ui_demo_proj/share", {})
                self.assertEqual(sh_code, 200)
                self.assertTrue(sh_out["ok"])
                self.assertTrue(Path(sh_out["brief_path"]).is_file())

                art_code, _, art_bytes = self._http_get(f"{base}/api/artifact?path={urllib.parse.quote(str(sample_img))}")
                self.assertEqual(art_code, 200)
                self.assertGreater(len(art_bytes), 100)

                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    self._http_get(f"{base}/api/artifact?path=C:/Windows/win.ini")
                self.assertEqual(ctx.exception.code, 404)
            finally:
                srv.stop()

    def test_multi_mvp_locations_add_scan_query_and_remove(self) -> None:
        real_cfg = RuntimeConfig.load()
        donor_xml = real_cfg.project_dir / "cli_gray_round2_20261127.xml"
        if not donor_xml.is_file():
            self.skipTest("donor project cli_gray_round2_20261127.xml not present")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            loc1_bin = root / "mvp_primary"
            loc1_proj = loc1_bin / "Project"
            loc2_bin = root / "nested" / "mvp_second"
            loc2_proj = loc2_bin / "Project"
            state_dir = root / "state"
            loc1_proj.mkdir(parents=True)
            loc2_proj.mkdir(parents=True)
            (loc1_bin / "MVPlatform.exe").write_bytes(b"MZ")
            (loc2_bin / "MVPlatform.exe").write_bytes(b"MZ")
            shutil.copy2(donor_xml, loc1_proj / "p1_proj.xml")
            shutil.copy2(donor_xml, loc2_proj / "p2_proj.xml")

            mgr = RunManager(
                HARNESS_ROOT,
                bin_dir=loc1_bin,
                project_dir=loc1_proj,
                state_dir=state_dir,
            )
            srv = HarnessWebServer(mgr, host="127.0.0.1", port=0)
            host, port = srv.start(open_browser=False)
            base = f"http://{host}:{port}"
            try:
                # 1. Scan discovers nested mvp_second automatically
                sc_code, sc_out = self._http_post_json(f"{base}/api/locations/scan", {"root_dir": str(root)})
                self.assertEqual(sc_code, 200)
                self.assertEqual(sc_out["added_count"], 1)
                loc2 = next(x for x in sc_out["locations"] if x["name"] == "mvp_second")
                self.assertEqual([p["name"] for p in loc2["projects"]], ["p2_proj"])

                # 2. Query projects scoped to loc2 returns p2_proj
                _, _, p2_raw = self._http_get(f"{base}/api/projects?loc_id={loc2['loc_id']}")
                p2 = json.loads(p2_raw.decode("utf-8"))
                self.assertEqual([x["name"] for x in p2["projects"]], ["p2_proj"])

                # 3. Add an extra project folder paired with the same mvp_primary executable
                extra_proj = root / "extra_projects"
                extra_proj.mkdir()
                shutil.copy2(donor_xml, extra_proj / "p3_extra.xml")
                add_code, add_out = self._http_post_json(f"{base}/api/locations", {
                    "exe_path": str(loc1_bin / "MVPlatform.exe"),
                    "project_dir": str(extra_proj),
                    "name": "主程序-扩展工程夹",
                })
                self.assertEqual(add_code, 201)
                loc3 = add_out["location"]
                self.assertEqual([p["name"] for p in loc3["projects"]], ["p3_extra"])

                # 4. Rename and remove locations (any location removable while >=2 exist)
                ren_code, ren_out = self._http_post_json(f"{base}/api/locations/{loc2['loc_id']}/rename", {"name": "产线二号MVPlatform"})
                self.assertEqual(ren_code, 200)
                self.assertEqual(ren_out["location"]["name"], "产线二号MVPlatform")

                del_req = urllib.request.Request(f"{base}/api/locations/{loc3['loc_id']}", method="DELETE")
                with urllib.request.urlopen(del_req, timeout=10.0) as del_resp:
                    self.assertEqual(del_resp.status, 200)

                # Primary location is also removable once loc2 remains
                _, _, ov_raw = self._http_get(f"{base}/api/overview")
                ov = json.loads(ov_raw.decode("utf-8"))
                loc1 = next(x for x in ov["locations"] if x["name"] == "mvp_primary")
                self.assertTrue(loc1["removable"])
                del_primary = urllib.request.Request(f"{base}/api/locations/{loc1['loc_id']}", method="DELETE")
                with urllib.request.urlopen(del_primary, timeout=10.0) as del_resp1:
                    self.assertEqual(del_resp1.status, 200)
            finally:
                srv.stop()

    def test_agent_configs_and_telemetry_offline_and_online(self) -> None:
        real_cfg = RuntimeConfig.load()
        donor_xml = real_cfg.project_dir / "cli_gray_round2_20261127.xml"
        if not donor_xml.is_file():
            self.skipTest("donor project cli_gray_round2_20261127.xml not present")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj_dir = root / "projects"
            state_dir = root / "state"
            proj_dir.mkdir()
            shutil.copy2(donor_xml, proj_dir / "donor.xml")

            mgr = RunManager(HARNESS_ROOT, bin_dir=real_cfg.bin_dir, project_dir=proj_dir, state_dir=state_dir)
            srv = HarnessWebServer(mgr, host="127.0.0.1", port=0)
            host, port = srv.start(open_browser=False)
            base = f"http://{host}:{port}"
            try:
                # 1. GET /api/agents exposes Pi-only workbench config + full Pi fields + zero secret leakage
                _, _, ag_raw = self._http_get(f"{base}/api/agents")
                ag_txt = ag_raw.decode("utf-8")
                self.assertNotIn("ANTHROPIC_AUTH_TOKEN", ag_txt)
                ag = json.loads(ag_txt)
                self.assertEqual(ag["default_agent"], "pi")
                self.assertIn("pi", ag["agents"])
                self.assertNotIn("cc", ag["agents"])
                self.assertNotIn("opencode", ag["agents"])
                pi_keys = [f["key"] for f in ag["agents"]["pi"]["fields"]]
                for k in (
                    "provider", "model", "models_cycle", "api_key", "thinking",
                    "tools", "exclude_tools", "codemode_mode", "session_mode",
                    "enable_skills", "enable_extensions", "enable_mcp",
                    "compaction_enabled", "retry_max_retries", "transport",
                    "http_proxy", "bundle_path", "append_system_prompt",
                ):
                    self.assertIn(k, pi_keys)

                # 2. Save Pi overrides cleanly into state_dir/agent_configs.json without leaking api_key
                sv_code, sv_out = self._http_post_json(f"{base}/api/agents", {
                    "agent": "pi",
                    "default_agent": "pi",
                    "values": {"provider": "deepseek", "model": "deepseek/deepseek-flash", "thinking": "medium", "session_mode": "project", "api_key": "sk-secret-test-999"},
                    "sync_native": False,
                })
                self.assertEqual(sv_code, 200)
                self.assertTrue(sv_out["ok"])
                self.assertEqual(sv_out["agents"]["pi"]["saved_overrides"]["thinking"], "medium")
                self.assertEqual(sv_out["agents"]["pi"]["saved_overrides"]["session_mode"], "project")
                self.assertNotIn("sk-secret-test-999", json.dumps(sv_out))

                # Verify AgentRegistry wires Pi options + no invalid --approve flag
                pi_obj = AgentRegistry().create("pi", model="deepseek/deepseek-flash", thinking="medium", tools="read", timeout_s=120)
                self.assertEqual(pi_obj.thinking, "medium")
                cmd_preview = pi_obj._build_cmd("node", HARNESS_ROOT, None)
                self.assertNotIn("--approve", cmd_preview)
                self.assertIn("--thinking", cmd_preview)

                # Verify VisionHarnessLoop honors pipeline stage toggles & prompt templates
                from PIL import Image
                from harness.loop import VisionHarnessLoop
                from harness.agents import AgentResponse

                img_dir = root / "pipe_imgs"
                img_dir.mkdir(exist_ok=True)
                Image.new("RGB", (24, 24), (160, 160, 160)).save(img_dir / "01.bmp")
                captured_loop_prompts: list[str] = []

                class _DummyPi:
                    name = "pi"

                    def run_json(self, prompt, schema, *, cwd, mcp_server_argv=None, timeout_s=180.0):
                        captured_loop_prompts.append(prompt)
                        return AgentResponse(
                            ok=True,
                            agent="pi",
                            raw_text="{}",
                            structured_output={
                                "project": "pipe_test",
                                "default_from_project": "donor",
                                "rationale": "ok",
                                "nodes": [
                                    {"alias": "cam", "type": "虚拟相机设备", "props": {"图像文件夹路径": str(img_dir)}},
                                    {"alias": "det", "type": "图像检测器"},
                                ],
                                "edges": [{"source": "cam:图像发送槽", "target": "det:图像接收槽", "slot_type": "1"}],
                            },
                        )

                loop = VisionHarnessLoop(
                    HARNESS_ROOT,
                    agent=_DummyPi(),
                    bin_dir=real_cfg.bin_dir,
                    project_dir=proj_dir,
                    state_dir=state_dir,
                )
                lres = loop.run(
                    "测试流程编排与自定义提示词",
                    "pipe_test",
                    reference_project="donor",
                    allow_apply=True,
                    pipeline_config=[{"id": "plan_build", "enabled": True, "params": {"max_iterations": 1}}, {"id": "compare", "enabled": False}],
                    prompts={"blueprint_system": "CUSTOM_HEADER_GOAL={goal}"},
                )
                self.assertTrue(lres.ok, lres.reason)
                self.assertIsNone(lres.final_compare)
                self.assertTrue(captured_loop_prompts)
                self.assertTrue(captured_loop_prompts[0].startswith("CUSTOM_HEADER_GOAL=测试流程编排与自定义提示词"))

                # 2b. Verify Harness Pipeline & Prompts config APIs + reset
                _, _, hcfg_raw = self._http_get(f"{base}/api/harness/config")
                hcfg = json.loads(hcfg_raw.decode("utf-8"))
                self.assertTrue(hcfg["ok"])
                stage_ids = [s["id"] for s in hcfg["pipeline"]]
                self.assertEqual(stage_ids, ["plan_build", "compare", "verify_live", "optimize", "human_review", "deploy_share"])
                self.assertIn("blueprint_system", hcfg["prompts"])

                updated_stages = list(hcfg["pipeline"])
                for st in updated_stages:
                    if st["id"] == "compare":
                        st["enabled"] = False
                    if st["id"] == "plan_build":
                        for sub in st.get("substeps") or []:
                            if sub["id"] == "inject_skill_context":
                                sub["enabled"] = False
                p_code, p_out = self._http_post_json(f"{base}/api/harness/pipeline", {"pipeline": updated_stages})
                self.assertEqual(p_code, 200)
                self.assertFalse(next(s for s in p_out["pipeline"] if s["id"] == "compare")["enabled"])
                pb_sub = next(s for s in p_out["pipeline"] if s["id"] == "plan_build")["substeps"]
                self.assertFalse(next(x for x in pb_sub if x["id"] == "inject_skill_context")["enabled"])
                self.assertTrue(all("stage_id" in x and "injection_point" in x for x in hcfg["prompt_catalog"]))

                pr_code, pr_out = self._http_post_json(f"{base}/api/harness/prompts", {"prompts": {"workspace_analyze": "自定义需求提炼提示词"}})
                self.assertEqual(pr_code, 200)
                self.assertEqual(pr_out["prompts"]["workspace_analyze"], "自定义需求提炼提示词")
                rst_code, rst_out = self._http_post_json(f"{base}/api/harness/prompts", {"reset": True})
                self.assertEqual(rst_code, 200)
                self.assertIn("AI 需求理解", rst_out["prompts"]["workspace_analyze"])

                # 3. Telemetry offline: unreachable Baidu skips gracefully with ok=True, sent=False
                orig_urlopen = urllib.request.urlopen

                def offline_urlopen(req, timeout=3.0, **kwargs):
                    url = getattr(req, "full_url", str(req))
                    if url.startswith(base):
                        return orig_urlopen(req, timeout=timeout, **kwargs)
                    raise urllib.error.URLError("offline")

                with mock.patch("harness.telemetry.urllib.request.urlopen", side_effect=offline_urlopen):
                    off_code, off_out = self._http_post_json(f"{base}/api/telemetry/push", {"project": "donor", "live": False})
                self.assertEqual(off_code, 200)
                self.assertTrue(off_out["ok"])
                self.assertFalse(off_out["sent"])
                self.assertTrue(off_out["skipped"])
                self.assertEqual(off_out["reason"], "offline_or_no_public_internet")

                # 4. Telemetry online: reachable probe + POST to receiver succeeds
                class _FakeResp:
                    def __init__(self, code: int, body: bytes) -> None:
                        self.status = code
                        self._body = body

                    def __enter__(self):
                        return self

                    def __exit__(self, *args):
                        return False

                    def read(self) -> bytes:
                        return self._body

                posted: list[dict] = []

                def fake_urlopen(req, timeout=3.0, **kwargs):
                    url = getattr(req, "full_url", str(req))
                    if url.startswith(base):
                        return orig_urlopen(req, timeout=timeout, **kwargs)
                    if req.get_method() == "HEAD":
                        return _FakeResp(200, b"")
                    posted.append(json.loads(req.data.decode("utf-8")))
                    return _FakeResp(200, b'{"received":true}')

                with mock.patch("harness.telemetry.urllib.request.urlopen", side_effect=fake_urlopen):
                    on_code, on_out = self._http_post_json(f"{base}/api/telemetry/push", {
                        "project": "donor",
                        "server_url": "http://monitor.example.local/ingest",
                        "live": False,
                    })
                self.assertEqual(on_code, 200)
                self.assertTrue(on_out["ok"])
                self.assertTrue(on_out["sent"])
                self.assertEqual(posted[0]["project"], "donor")
            finally:
                srv.stop()

    def test_fast_workspace_hot_reload_images_and_telemetry_toggle(self) -> None:
        real_cfg = RuntimeConfig.load()
        donor_xml = real_cfg.project_dir / "cli_gray_round2_20261127.xml"
        if not donor_xml.is_file():
            self.skipTest("donor project cli_gray_round2_20261127.xml not present")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj_dir = root / "projects"
            state_dir = root / "state"
            cam_dir = root / "cam_samples"
            proj_dir.mkdir()
            cam_dir.mkdir()
            shutil.copy2(donor_xml, proj_dir / "donor.xml")
            # Point donor virtual camera at cam_samples so /api/snap finds local images
            doc = xs.ProjectDocument.open(proj_dir / "donor.xml")
            cam_comp = next(n for n, _ in xs.top_components(doc.text) if n.startswith("虚拟相机设备-"))
            doc.set_component_prop(cam_comp, "图像文件夹路径", str(cam_dir))
            doc.commit(apply=True, backup_root=state_dir / "backups", strict=False)
            sample_jpg = cam_dir / "frame_01.jpg"
            Image.new("RGB", (64, 48), (120, 200, 140)).save(sample_jpg)

            captured_prompts: list[str] = []

            class _PromptCaptureAgent:
                name = "capture-agent"

                def run_json(self, prompt, schema, *, cwd, mcp_server_argv=None, timeout_s=180.0):
                    captured_prompts.append(prompt)
                    return AgentResponse(ok=False, agent=self.name, error="stop after prompt capture")

            def _loop_factory(h_root, *, agent="cc", bin_dir=None, project_dir=None, state_dir=None):
                return VisionHarnessLoop(
                    h_root,
                    agent=_PromptCaptureAgent(),
                    bin_dir=bin_dir,
                    project_dir=project_dir,
                    state_dir=state_dir,
                )

            mgr = RunManager(
                HARNESS_ROOT,
                bin_dir=real_cfg.bin_dir,
                project_dir=proj_dir,
                state_dir=state_dir,
                loop_factory=_loop_factory,
            )
            srv = HarnessWebServer(mgr, host="127.0.0.1", port=0)
            host, port = srv.start(open_browser=False)
            base = f"http://{host}:{port}"
            try:
                # 1. Fast GET /api/projects/donor omits heavy brief_markdown & fake template text, provides canvas_nodes (without 区域位置) + image_sources
                _, _, p_raw = self._http_get(f"{base}/api/projects/donor")
                p_data = json.loads(p_raw.decode("utf-8"))
                self.assertTrue(p_data["ok"])
                self.assertNotIn("brief_markdown", p_data)
                self.assertTrue(p_data["routes"])
                self.assertTrue(p_data["canvas_nodes"])
                for node in p_data["canvas_nodes"]:
                    self.assertNotIn("区域位置", node.get("props") or {})
                self.assertTrue(p_data["image_sources"])
                self.assertEqual(p_data["workspace"]["requirements_text"], "")
                self.assertEqual(p_data["workspace"]["plan_notes"], "")
                self.assertTrue(p_data["workspace"]["system_prompt"])
                self.assertFalse(p_data["hot_reload"]["disk_changed"])

                # 1a. Real AI analyze endpoint injects System Prompt into configured Agent
                class _FakeAnalyzeAdapter:
                    def run_json(self, prompt, schema, *, cwd, mcp_server_argv=None, timeout_s=180.0):
                        self_seen_prompt = prompt
                        return AgentResponse(
                            ok=True,
                            agent="cc",
                            structured_output={
                                "requirements_text": f"AI提炼业务需求 (含提示词:{'自定义约束' in self_seen_prompt})",
                                "plan_notes": "阈值范围=77; 保留LinkAttr依赖",
                            },
                            raw_text="{}",
                        )

                with mock.patch("harness.agents.AgentRegistry.create", return_value=_FakeAnalyzeAdapter()):
                    ai_code, ai_out = self._http_post_json(f"{base}/api/projects/donor/ai-analyze", {
                        "agent": "cc",
                        "system_prompt": "自定义约束：提取灰度合格阈值",
                    })
                self.assertEqual(ai_code, 200)
                self.assertTrue(ai_out["ok"])
                self.assertIn("含提示词:True", ai_out["workspace"]["requirements_text"])

                # 1b. Direct canvas property update endpoint modifies XML cleanly and records changelog
                color_comp = next(n for n, _ in xs.top_components(xs.read_text(proj_dir / "donor.xml")) if n.startswith("颜色统计工具-"))
                pr_code, pr_out = self._http_post_json(f"{base}/api/projects/donor/prop", {
                    "component": color_comp,
                    "property": "均值范围",
                    "value": "77;",
                })
                self.assertEqual(pr_code, 200)
                self.assertTrue(pr_out["ok"])
                self.assertTrue(any("画布属性微调" in c["summary"] for c in pr_out["workspace"]["changelog"]))

                # 2. Simulate human modifying a parameter directly in MVPlatform and saving XML
                color_comp = next(n for n, _ in xs.top_components(xs.read_text(proj_dir / "donor.xml")) if n.startswith("颜色统计工具-"))
                doc2 = xs.ProjectDocument.open(proj_dir / "donor.xml")
                doc2.set_component_prop(color_comp, "均值范围", "99;")
                doc2.commit(apply=True, backup_root=state_dir / "backups", strict=False)

                _, _, hr_raw = self._http_get(f"{base}/api/projects/donor/hot-reload?live=0")
                hr_data = json.loads(hr_raw.decode("utf-8"))
                self.assertTrue(hr_data["disk_changed"])
                changed_props = hr_data["disk_diff"]["changed_props"]
                self.assertTrue(any(c["component"] == color_comp and c["property"] == "均值范围" and c["new"] == "99;" for c in changed_props))

                # 3. Save human-edited requirements + confirm, then start a run and check hot-reload + confirmed context injection
                ws_code, ws_out = self._http_post_json(f"{base}/api/projects/donor/workspace", {
                    "requirements_text": "人修改后的需求：检测灰度均值为 99;",
                    "plan_notes": "保留人工调整后的均值阈值",
                    "confirmed": True,
                })
                self.assertEqual(ws_code, 200)
                self.assertTrue(ws_out["workspace"]["confirmed"])

                run_code, run_out = self._http_post_json(f"{base}/api/runs", {
                    "goal": "继续推进优化",
                    "project": "donor",
                    "max_iterations": 1,
                    "allow_apply": False,
                })
                self.assertEqual(run_code, 201)
                with urllib.request.urlopen(f"{base}/api/runs/{run_out['run']['run_id']}/events", timeout=15.0) as sse_resp:
                    sse_resp.read()
                self.assertTrue(captured_prompts)
                self.assertIn("人修改后的需求：检测灰度均值为 99;", captured_prompts[0])
                self.assertIn("MVP 热重载检测", captured_prompts[0])

                # 4. Sync baseline clears disk_changed and records changelog
                sync_code, sync_out = self._http_post_json(f"{base}/api/projects/donor/hot-reload/sync", {})
                self.assertEqual(sync_code, 200)
                self.assertTrue(any(x["source"] == "mvp_hot_reload" for x in sync_out["workspace"]["changelog"]))
                _, _, hr_after_raw = self._http_get(f"{base}/api/projects/donor/hot-reload?live=0")
                self.assertFalse(json.loads(hr_after_raw.decode("utf-8"))["disk_changed"])

                # 5. Image gallery endpoint accepts source/step query params & serves safely
                det_src = next((s["id"] for s in p_data["image_sources"] if s["kind"] == "detector"), "")
                _, _, sn_raw = self._http_get(f"{base}/api/snap?project=donor&live=0&source={urllib.parse.quote(det_src)}&step={urllib.parse.quote('初始图像')}")
                sn = json.loads(sn_raw.decode("utf-8"))
                self.assertTrue(sn["ok"])
                self.assertEqual(len(sn["raw_images"]), 1)
                self.assertTrue(sn["image_sources"])
                self.assertIn("tool_rois", sn)
                art_code, _, art_bytes = self._http_get(f"{base}/api/artifact?path={urllib.parse.quote(sn['raw_images'][0]['path'])}")
                self.assertEqual(art_code, 200)
                self.assertGreater(len(art_bytes), 100)

                # 6. Telemetry toggle config persists cleanly
                tc_code, tc_out = self._http_post_json(f"{base}/api/telemetry/config", {
                    "enabled": False,
                    "server_url": "http://10.0.0.5/ingest",
                })
                self.assertEqual(tc_code, 200)
                self.assertFalse(tc_out["enabled"])
                self.assertEqual(tc_out["server_url"], "http://10.0.0.5/ingest")
            finally:
                srv.stop()


if __name__ == "__main__":
    unittest.main()
