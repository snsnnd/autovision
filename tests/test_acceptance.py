import contextlib
import hashlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mvpcli import acceptops, attrops, cli, paths, projectops, resourceops

_CHECK_CHAIN = acceptops._check_chain


class AcceptanceContracts(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.target = self.root / "sample.xml"
        self.target.write_bytes(b"static project fixture")
        self.images = self.root / "images"
        self.images.mkdir()
        self.image = self.images / "one.bmp"
        self.image.write_bytes(b"fixture pixels")
        self.plan = {"version": 1, "project": "sample", "camera": "相机-2",
                     "detector": "检测器-3", "summary": "综合-4", "samples": [
                         {"file": str(self.image), "sha256": hashlib.sha256(self.image.read_bytes()).hexdigest(),
                          "expected": True, "expect": {"工具-5.实际均值": {"value": 180, "tolerance": 0.01}}}]}
        self.plan_file = self.root / "plan.json"
        self.report = self.root / "report.json"
        self.output = io.StringIO()
        stack.enter_context(contextlib.redirect_stdout(self.output))
        stack.enter_context(patch.object(paths, "project_file", return_value=self.target))
        self.static = stack.enter_context(patch.object(projectops, "validate_file", return_value=(True, ["OK"])))
        self.chain = stack.enter_context(patch.object(acceptops, "_check_chain"))
        self.resources = stack.enter_context(patch.object(resourceops, "collect", return_value={"ok": True, "entries": []}))
        self.post = stack.enter_context(patch.object(attrops, "_post", side_effect=self.request))
        self.meta = stack.enter_context(patch.object(attrops, "attr_meta", side_effect=self.metadata))
        self.write = stack.enter_context(patch.object(attrops, "set_attrs", side_effect=self.set_attrs))
        self.values = {"组件管理器.当前工程名称": "sample.xml", "组件管理器.工作状态": "空闲状态",
                       "组件管理器.启停开关": "false", "相机-2.启停开关": "false", "相机-2.发送帧数": "0",
                       "相机-2.是否循环发送": "false", "相机-2.触发模式": "内部定时触发",
                       "相机-2.定时间隔(ms)": "1000", "相机-2.图片数量": "1",
                       "相机-2.图像文件夹路径": str(self.images), "综合-4.输入槽位个数": "1",
                       "综合-4.检测总数": "0", "综合-4.不合格数": "0", "综合-4.当前结果": "",
                       "相机-2.当前文件": "", "检测器-3.是否合格": "false", "工具-5.实际均值": "0;"}
        self.overrides = {}
        self.advance = True
        self.increment = 1
        self.cleanup_failure = False

    def metadata(self, base, comp):
        return {key.split(".", 1)[1]: {} for key in self.values if key.startswith(comp + ".")}

    def set_attrs(self, base, pairs):
        for pair in pairs:
            key, value = pair.split("=", 1)
            if self.cleanup_failure and pair == "相机-2.启停开关=false":
                raise SystemExit("stop failed")
            self.values[key] = value
            if pair == "组件管理器.启停开关=true":
                self.values["组件管理器.工作状态"] = "正在运行"
        return 0

    def request(self, url, payload, timeout):
        keys = payload["attrNames"]
        if self.advance and "相机-2.当前文件" in keys and "综合-4.检测总数" in keys and self.values["相机-2.启停开关"] == "true":
            self.advance = False
            self.values.update({"综合-4.检测总数": str(self.increment), "相机-2.发送帧数": "1",
                                "相机-2.当前文件": str(self.image), "检测器-3.是否合格": "true",
                                "综合-4.当前结果": "合格", "工具-5.实际均值": "180;"})
            self.values.update(self.overrides)
        return 200, {"attrVals": [self.values[k] for k in keys]}, "application/json"

    def run_accept(self, apply=True, **kwargs):
        self.plan_file.write_text(json.dumps(self.plan), encoding="utf-8")
        return acceptops.run("sample", str(self.plan_file), url=attrops.base_of(8090),
                             apply=apply, out=str(self.report), as_json=True, **kwargs)

    def test_preview_is_offline_and_does_not_create_report(self):
        self.assertEqual(self.run_accept(apply=False), 0)
        self.post.assert_not_called()
        self.write.assert_not_called()
        self.assertFalse(self.report.exists())
        self.assertIsNone(json.loads(self.output.getvalue())["passed"])

    def test_success_has_valid_json_evidence_and_stops_camera(self):
        self.assertEqual(self.run_accept(), 0)
        evidence = json.loads(self.report.read_text(encoding="utf-8"))
        self.assertTrue(evidence["passed"])
        self.assertEqual(len(evidence["records"]), 1)
        identity = evidence["records"][0]["frame_identity"]
        self.assertTrue(identity["id"].startswith("mvpcli-derived-"))
        self.assertTrue(identity["verified"])
        self.assertFalse(identity["native"])
        self.assertEqual(identity["basis"]["image_role"], "input_sample")
        self.assertEqual(self.values["相机-2.启停开关"], "false")
        self.assertTrue(json.loads(self.output.getvalue())["passed"])

    def test_wrong_project_does_not_write(self):
        self.values["组件管理器.当前工程名称"] = "other.xml"
        self.assertEqual(self.run_accept(), 4)
        self.write.assert_not_called()

    def test_changed_image_is_rejected_before_network(self):
        self.image.write_bytes(b"changed")
        self.assertEqual(self.run_accept(), 4)
        self.post.assert_not_called()

    def test_wrong_metric_fails_and_stops_camera(self):
        self.overrides["工具-5.实际均值"] = "70;"
        self.assertEqual(self.run_accept(), 4)
        self.assertEqual(self.values["相机-2.启停开关"], "false")
        self.assertFalse(json.loads(self.report.read_text(encoding="utf-8"))["passed"])

    def test_wrong_summary_and_skipped_frames_are_failures(self):
        self.overrides["综合-4.当前结果"] = "不合格"
        self.assertEqual(self.run_accept(), 4)
        self.assertIn("检测结果", json.loads(self.output.getvalue())["error"])

    def test_skipped_counter_is_not_accepted(self):
        self.increment = 2
        self.assertEqual(self.run_accept(), 4)
        self.assertIn("跳帧", json.loads(self.output.getvalue())["error"])

    def test_timeout_stops_camera_and_reports_failure(self):
        self.advance = False
        with patch.object(acceptops.time, "monotonic", side_effect=[0, 20]):
            self.assertEqual(self.run_accept(), 4)
        self.assertEqual(self.values["相机-2.启停开关"], "false")
        self.assertIn("超时", json.loads(self.output.getvalue())["error"])

    def test_cleanup_failure_cannot_leave_passed_evidence(self):
        self.cleanup_failure = True
        self.assertEqual(self.run_accept(), 4)
        evidence = json.loads(self.report.read_text(encoding="utf-8"))
        self.assertFalse(evidence["passed"])
        self.assertIn("stop failed", evidence["cleanup_error"])

    def test_nonfinite_expectation_is_rejected(self):
        self.plan["samples"][0]["expect"]["工具-5.实际均值"]["value"] = float("nan")
        self.assertEqual(self.run_accept(), 4)
        self.post.assert_not_called()

    def test_negative_tolerance_is_rejected(self):
        self.plan["samples"][0]["expect"]["工具-5.实际均值"]["tolerance"] = -1
        self.assertEqual(self.run_accept(), 4)
        self.post.assert_not_called()

    def test_missing_attribute_is_not_silently_ignored(self):
        self.plan["samples"][0]["expect"]["不存在-9.分数"] = ""
        self.assertEqual(self.run_accept(), 4)
        self.write.assert_not_called()

    def test_existing_report_is_never_overwritten(self):
        self.report.write_bytes(b"keep")
        self.assertEqual(self.run_accept(), 4)
        self.assertEqual(self.report.read_bytes(), b"keep")
        self.post.assert_not_called()

    def test_missing_resources_fail_before_host_is_contacted(self):
        self.resources.return_value = {"ok": False, "entries": []}
        self.assertEqual(self.run_accept(), 4)
        self.post.assert_not_called()

    def test_already_consumed_sequence_is_rejected_before_start(self):
        self.values["相机-2.发送帧数"] = "4"
        self.assertEqual(self.run_accept(), 4)
        self.write.assert_not_called()

    def test_extra_image_in_camera_directory_is_not_ignored(self):
        (self.images / "extra.bmp").write_bytes(b"extra")
        self.assertEqual(self.run_accept(), 4)
        self.write.assert_not_called()

    def test_relative_sample_paths_are_resolved_from_plan_directory(self):
        self.plan["samples"][0]["file"] = "images/one.bmp"
        self.assertEqual(self.run_accept(), 0)

    def test_relative_runtime_camera_path_uses_bin_base(self):
        self.values["相机-2.图像文件夹路径"] = "images"
        with patch.object(paths, "BIN", self.root):
            self.assertEqual(self.run_accept(), 0)

    def test_selected_chain_must_be_proven_before_host_is_contacted(self):
        self.chain.side_effect = ValueError("主链路由不符")
        self.assertEqual(self.run_accept(), 4)
        self.post.assert_not_called()

    def test_stop_ack_without_effect_is_not_a_pass(self):
        def ignored_stop(base, pairs):
            if pairs == ["相机-2.启停开关=false"]:
                return 0
            return self.set_attrs(base, pairs)
        self.write.side_effect = ignored_stop
        self.assertEqual(self.run_accept(), 4)
        self.assertIn("状态不一致", json.loads(self.output.getvalue())["cleanup_error"])

    def test_chain_checks_factory_membership_and_real_routes(self):
        def comp(name, body):
            return '<Component name="%s">%s</Component>' % (name, body)
        def prop(key, val):
            return '<%s><Val>%s</Val></%s>' % (key, val, key)
        text = (comp("虚拟相机设备", prop("创建的组件", "相机-2;"))
                + comp("图像检测器", prop("创建的组件", "检测器-3;"))
                + comp("检测结果综合", prop("创建的组件", "综合-4;"))
                + comp("相机-2", comp("图像发送槽", prop("接收槽位列表", "检测器-3:图像接收槽;")))
                + comp("检测器-3", comp("检测结果发送槽", prop("接收槽位列表", "综合-4:检测结果接收槽位0;")))
                + comp("综合-4", ""))
        with patch.object(projectops, "read_text", return_value=text):
            _CHECK_CHAIN(self.target, self.plan)
        with patch.object(projectops, "read_text", return_value=text.replace("综合-4:检测结果接收槽位0", "综合-9:检测结果接收槽位0")):
            with self.assertRaisesRegex(ValueError, "主链路由"):
                _CHECK_CHAIN(self.target, self.plan)
        with patch.object(projectops, "read_text", return_value=text.replace("相机-2;", "相机-9;")):
            with self.assertRaisesRegex(ValueError, "指定类型"):
                _CHECK_CHAIN(self.target, self.plan)

    def test_cli_accept_and_resources_dispatch(self):
        with patch.object(acceptops, "run", return_value=4) as run:
            self.assertEqual(cli.main(["mvp", "accept", "sample", "--plan", "p.json", "--json"]), 4)
        self.assertFalse(run.call_args.args[3])
        with patch.object(resourceops, "check", return_value=4) as check:
            self.assertEqual(cli.main(["mvp", "resources", "sample", "--json"]), 4)
        check.assert_called_once_with("sample", True)


if __name__ == "__main__":
    unittest.main()
