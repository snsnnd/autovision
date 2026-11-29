# -*- coding: utf-8 -*-
import hashlib
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from mvpcli import errors, snapops


class SnapEvidenceContracts(unittest.TestCase):
    def test_image_evidence_contains_dimensions_hash_and_format(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = b"jpg fixture bytes"
            path = str(Path(tmp) / "result.jpg")
            evidence = snapops._write_image_evidence(
                path, data, 12, 8, "输出图像", "jpg", False, False)
            self.assertEqual(evidence["bytes"], len(data))
            self.assertEqual(evidence["width"], 12)
            self.assertEqual(evidence["height"], 8)
            self.assertEqual(evidence["format"], "jpg")
            self.assertFalse(evidence["lossless"])
            self.assertEqual(evidence["sha256"], hashlib.sha256(data).hexdigest())
            self.assertEqual(Path(path).read_bytes(), data)

    def test_sync_component_supplies_counter_schema_and_json_identity(self):
        output = io.StringIO()
        def fake_get(_base, attrs):
            return {key: "7" for key in attrs}

        with patch.object(snapops.attrops, "_need_url",
                          return_value="http://test/mvp/"), \
                patch.object(snapops, "_info", side_effect=[
                    {"attrNames": ["检测结果"]},
                    {"attrNames": ["检测总数"]},
                ]), \
                patch.object(snapops, "_get", side_effect=fake_get), \
                patch.object(snapops.attrops, "fetch_images", return_value=[]), \
                redirect_stdout(output):
            self.assertEqual(snapops.snap(
                "颜色统计工具-5", attrs=[], wait=0, as_json=True,
                url="http://test/mvp/", sync_comp="检测结果综合-4"), 4)

        payload = json.loads(output.getvalue())
        self.assertEqual(payload["sync"]["component"], "检测结果综合-4")
        self.assertEqual(payload["sync"]["counter_attributes"], ["检测总数"])
        self.assertFalse(payload["sync"]["atomic_frame_id"])

    def test_sync_without_counter_is_explicitly_unproven(self):
        output = io.StringIO()
        with patch.object(snapops.attrops, "_need_url",
                          return_value="http://test/mvp/"), \
                patch.object(snapops, "_info", side_effect=[
                    {"attrNames": ["检测结果"]},
                    {"attrNames": ["实际均值"]},
                ]), \
                patch.object(snapops, "_get", return_value={}), \
                redirect_stdout(output):
            self.assertEqual(snapops.snap(
                "颜色统计工具-5", attrs=[], wait=1, as_json=True,
                url="http://test/mvp/", sync_comp="无计数组件-1"), 4)

        payload = json.loads(output.getvalue())
        self.assertIsNone(payload["sync"]["fresh"])
        self.assertEqual(payload["sync"]["correlation"], "no_counter_available")
        self.assertTrue(any("没有可用计数器" in note for note in payload["notes"]))

    def test_snap_wait_without_counter_returns_structured_failure(self):
        output = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(snapops.attrops, "_need_url",
                             return_value="http://test/mvp/"), \
                patch.object(snapops, "_info", side_effect=[
                    {"attrNames": ["输出图像"]},
                    {"attrNames": ["实际均值"]},
                ]), \
                patch.object(snapops, "_get", return_value={}), \
                patch.object(snapops.attrops, "fetch_images", return_value=[
                    {"attribute": "输出图像", "data": b"jpg", "width": 1, "height": 1}]), \
                redirect_stdout(output):
            rc = snapops.snap(
                "工具-1", attrs=[], wait=0.01, as_json=True,
                url="http://test/mvp/", out=str(Path(tmp) / "x.jpg"))
        payload = json.loads(output.getvalue())
        self.assertEqual(rc, 4)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["returncode"], 4)
        self.assertEqual(payload["failure"]["phase"], "sync")
        self.assertEqual(payload["failure"]["reason"], "no_counter_available")

    def test_snap_json_domain_error_is_single_structured_object(self):
        output = io.StringIO()
        with patch.object(snapops.attrops, "_need_url",
                          return_value="http://test/mvp/"), \
                patch.object(snapops, "_info",
                             side_effect=SystemExit("组件不存在或名称不对：坏组件")), \
                redirect_stdout(output):
            rc = snapops.snap("坏组件", as_json=True, url="http://test/mvp/")
        payload = json.loads(output.getvalue())
        self.assertEqual(rc, 4)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["phase"], "component")
        self.assertEqual(payload["returncode"], 4)

    def _capture(self, folder, readings, sync_attrs=None, target_attrs=None,
                 attrs=None, wait=0.05):
        output = io.StringIO()
        with patch.object(snapops.attrops, "_need_url",
                          return_value="http://test/mvp/"), \
                patch.object(snapops, "_info", side_effect=[
                    {"attrNames": target_attrs or ["输出图像"]},
                    {"attrNames": sync_attrs or ["检测总数"]},
                ]), \
                patch.object(snapops, "_get", side_effect=readings), \
                patch.object(snapops.attrops, "fetch_images", return_value=[
                    {"attribute": "输出图像", "data": b"jpg fixture",
                     "width": 12, "height": 8}]), \
                redirect_stdout(output):
            rc = snapops.snap(
                "工具-1", attrs=attrs, wait=wait, as_json=True,
                url="http://test/mvp/", sync_comp="综合-2",
                out=str(Path(folder) / "result.jpg"))
        payload = json.loads(output.getvalue())
        self.assertEqual(rc, payload["returncode"])
        return rc, payload

    def test_new_frame_success_includes_image_attrs_and_verified_identity(self):
        key = "综合-2.检测总数"
        with tempfile.TemporaryDirectory() as tmp:
            rc, payload = self._capture(tmp, [
                {key: "4"}, {key: "5"}, {"工具-1.实际均值": "180;"}, {key: "5"}
            ], target_attrs=["输出图像", "实际均值"], attrs=["实际均值"])
            self.assertEqual(rc, 0)
            self.assertTrue(payload["ok"])
            self.assertTrue(payload["fresh"])
            self.assertEqual(payload["attrs"], {"实际均值": "180;"})
            self.assertEqual(payload["operation"], "snap")
            image = payload["image"]
            self.assertEqual((image["width"], image["height"]), (12, 8))
            self.assertEqual(hashlib.sha256(Path(image["path"]).read_bytes()).hexdigest(),
                             image["sha256"])
            self.assertTrue(payload["sync"]["frame_identity"]["verified"])
            self.assertFalse(payload["sync"]["atomic_frame_id"])

    def test_capture_race_returns_failure_but_keeps_image(self):
        key = "综合-2.检测总数"
        with tempfile.TemporaryDirectory() as tmp:
            rc, payload = self._capture(tmp, [{key: "4"}, {key: "5"}, {key: "6"}])
            self.assertEqual(rc, 4)
            self.assertTrue(Path(payload["image"]["path"]).is_file())
        self.assertFalse(payload["ok"])
        self.assertFalse(payload["sync"]["frame_identity"]["verified"])
        self.assertEqual(payload["failure"], {
            "phase": "capture", "reason": "counter_changed_during_capture"})

    def test_missing_post_capture_counter_is_not_verified(self):
        key = "综合-2.检测总数"
        with tempfile.TemporaryDirectory() as tmp:
            rc, payload = self._capture(tmp, [{key: "4"}, {key: "5"}, {key: None}])
        self.assertEqual(rc, 4)
        self.assertEqual(payload["failure"]["reason"], "invalid_counter_evidence")

    def test_counter_jump_returns_failure(self):
        key = "综合-2.检测总数"
        with tempfile.TemporaryDirectory() as tmp:
            rc, payload = self._capture(tmp, [{key: "4"}, {key: "7"}, {key: "7"}])
        self.assertEqual(rc, 4)
        self.assertFalse(payload["sync"]["frame_identity"]["verified"])
        self.assertEqual(payload["sync"]["frame_identity"]["confidence"], "low")

    def test_processing_duration_and_ng_count_cannot_supply_frame_proof(self):
        with tempfile.TemporaryDirectory() as tmp:
            rc, payload = self._capture(tmp, [], sync_attrs=["总处理时间", "不合格数"])
        self.assertEqual(rc, 4)
        self.assertEqual(payload["sync"]["counter_attributes"], [])
        self.assertEqual(payload["failure"]["reason"], "no_counter_available")

    def test_snapshot_wait_uses_monotonic_clock(self):
        key = "综合-2.检测总数"
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(snapops.time, "time", side_effect=AssertionError("wall clock")):
            rc, payload = self._capture(tmp, [{key: "4"}, {key: "5"}, {key: "5"}])
        self.assertEqual(rc, 0)
        self.assertTrue(payload["fresh"])

    def test_snapshot_wait_timeout_retains_unproven_image(self):
        key = "综合-2.检测总数"
        with tempfile.TemporaryDirectory() as tmp:
            rc, payload = self._capture(tmp, lambda *_: {key: "4"}, wait=0.01)
            self.assertTrue(Path(payload["image"]["path"]).is_file())
        self.assertEqual(rc, 4)
        self.assertFalse(payload["fresh"])
        self.assertIsNone(payload["sync"]["frame_identity"]["id"])
        self.assertEqual(payload["failure"]["reason"], "no_counter_change")

    def test_reset_and_invalid_baseline_fail_without_proving_fresh_frame(self):
        key = "综合-2.检测总数"
        for readings, reason in (([{key: "4"}, {key: "0"}, {key: "0"}], "counter_reset"),
                                 ([{key: None}, {key: "5"}], "invalid_counter_evidence")):
            with self.subTest(reason=reason), tempfile.TemporaryDirectory() as tmp:
                rc, payload = self._capture(tmp, readings)
            self.assertEqual(rc, 4)
            self.assertFalse(payload["fresh"])
            self.assertEqual(payload["failure"], {"phase": "sync", "reason": reason})

    def test_completion_counter_has_priority_over_camera_send_counter(self):
        total, sent = "综合-2.检测总数", "综合-2.发送帧数"
        with tempfile.TemporaryDirectory() as tmp:
            rc, payload = self._capture(tmp, [
                {total: "4", sent: "4"}, {total: "4", sent: "5"},
                {total: "5", sent: "5"}, {total: "5", sent: "5"},
            ], sync_attrs=["总处理时间", "发送帧数", "检测总数", "不合格数"], wait=1.0)
        self.assertEqual(rc, 0)
        self.assertEqual(payload["sync"]["counter_attributes"], ["检测总数", "发送帧数"])
        self.assertTrue(payload["sync"]["frame_identity"]["verified"])

    def test_snapshot_filesystem_failure_is_structured_runtime_failure(self):
        key = "综合-2.检测总数"
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(snapops, "_write_image_evidence", side_effect=PermissionError("不可写")):
            rc, payload = self._capture(tmp, [{key: "4"}, {key: "5"}])
        self.assertEqual(rc, 5)
        self.assertEqual(payload["phase"], "runtime")
        self.assertIn("不可写", payload["error"])

    def test_negative_wait_returns_usage_failure_before_webapi(self):
        output = io.StringIO()
        with patch.object(snapops, "_info") as info, redirect_stdout(output):
            rc = snapops.snap("工具-1", wait=-1, as_json=True, url="http://test/mvp/")
        payload = json.loads(output.getvalue())
        info.assert_not_called()
        self.assertEqual(rc, 2)
        self.assertEqual(payload["phase"], "parse")

    def test_nonfinite_wait_is_rejected_before_webapi(self):
        for wait in (float("nan"), float("inf"), float("-inf")):
            with self.subTest(wait=wait):
                output = io.StringIO()
                with patch.object(snapops, "_info") as info, redirect_stdout(output):
                    rc = snapops.snap("工具-1", wait=wait, as_json=True, url="http://test/mvp/")
                info.assert_not_called()
                self.assertEqual(rc, 2)
                self.assertEqual(json.loads(output.getvalue())["phase"], "parse")

    def _requested_snapshot(self, available, values=None, frames=None, **kwargs):
        output = io.StringIO()
        with patch.object(snapops.attrops, "_need_url", return_value="http://test/mvp/"), \
                patch.object(snapops, "_info", return_value={"attrNames": available}), \
                patch.object(snapops, "_get", return_value=values or {}), \
                patch.object(snapops.attrops, "fetch_images", return_value=frames or []), \
                patch.object(snapops.attrops, "log_size", return_value=0), \
                patch.object(snapops.attrops, "image_log_reasons", return_value=[]), \
                patch.object(snapops, "_empty_image_notes", return_value=[]), \
                redirect_stdout(output):
            rc = snapops.snap("工具-1", url="http://test/mvp/", as_json=True, **kwargs)
        payload = json.loads(output.getvalue())
        self.assertEqual(rc, payload["returncode"])
        return rc, payload

    def test_explicit_image_requirements_cannot_succeed_with_metrics_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "previous.jpg"
            path.write_bytes(b"previous image")
            for options in ({"image_attr": "输出图像"}, {"out": str(path)}, {"png": True}):
                with self.subTest(options=options):
                    rc, payload = self._requested_snapshot(
                        ["实际均值", "输出图像"], {"工具-1.实际均值": "180;"},
                        attrs=["实际均值"], **options)
                    self.assertEqual(rc, 4)
                    self.assertFalse(payload["ok"])
                    self.assertEqual(payload["attrs"], {"实际均值": "180;"})
                    self.assertIsNone(payload["image"])
                    self.assertEqual(payload["failure"], {
                        "phase": "capture", "reason": "requested_image_unavailable"})
            self.assertEqual(path.read_bytes(), b"previous image")

    def test_missing_preferred_image_does_not_fall_back_to_another_attribute(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "unexpected.jpg"
            rc, payload = self._requested_snapshot(
                ["实际均值", "结果图像"], {"工具-1.实际均值": "180;"},
                frames=[{"attribute": "工具-1.结果图像", "data": b"other image",
                         "width": 12, "height": 8}],
                image_attr="不存在的图像", attrs=["实际均值"], out=str(path))
            self.assertFalse(path.exists())
        self.assertEqual(rc, 4)
        self.assertIsNone(payload["image"])
        self.assertEqual(payload["failure"]["reason"], "requested_image_unavailable")
        self.assertTrue(any("不存在的图像" in note for note in payload["notes"]))

    def test_missing_requested_metrics_fail_but_preserve_available_image_and_values(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "partial.jpg"
            rc, payload = self._requested_snapshot(
                ["实际均值", "区域位置", "输出图像"],
                {"工具-1.实际均值": "180;", "工具-1.区域位置": None},
                frames=[{"attribute": "工具-1.输出图像", "data": b"image",
                         "width": 12, "height": 8}],
                attrs=["实际均值", "区域位置", "不存在的指标"], out=str(path))
            self.assertTrue(path.is_file())
            self.assertEqual(payload["image"]["sha256"], hashlib.sha256(path.read_bytes()).hexdigest())
        self.assertEqual(rc, 4)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["attrs"], {"实际均值": "180;", "区域位置": None})
        self.assertEqual(payload["failure"], {"phase": "attributes",
                         "reason": "requested_attributes_unavailable",
                         "attributes": ["区域位置", "不存在的指标"]})

    def test_explicit_metric_without_readback_fails_instead_of_accepting_null(self):
        rc, payload = self._requested_snapshot(["实际均值"], attrs=["实际均值"])
        self.assertEqual(rc, 4)
        self.assertEqual(payload["failure"]["reason"], "requested_attributes_unavailable")
        self.assertEqual(payload["failure"]["attributes"], ["实际均值"])

    def test_attributes_only_accepts_zero_false_and_empty_text_without_image(self):
        for value in (0, False, ""):
            with self.subTest(value=value):
                rc, payload = self._requested_snapshot(
                    ["指标"], {"工具-1.指标": value}, attrs=["指标"])
                self.assertEqual(rc, 0)
                self.assertEqual(payload["attrs"], {"指标": value})
                self.assertIsNone(payload["image"])

    def test_null_default_metric_does_not_count_as_successful_evidence(self):
        rc, payload = self._requested_snapshot(["总处理时间"], {"工具-1.总处理时间": None})
        self.assertEqual(rc, 4)
        self.assertEqual(payload["failure"]["reason"], "no_image_or_attributes")

    def test_explicit_empty_attrs_does_not_silently_read_defaults(self):
        rc, payload = self._requested_snapshot(
            ["总处理时间"], {"工具-1.总处理时间": "15"}, attrs=[])
        self.assertEqual(rc, 4)
        self.assertEqual(payload["attrs"], {})

    def test_named_metric_response_is_mapped_by_name_not_response_position(self):
        keys = ["工具-1.实际均值", "工具-1.区域位置"]
        response = {"attrNames": list(reversed(keys)), "attrVals": ["(1,2),(3,4)", "180;"]}
        with patch.object(snapops.attrops, "_post", return_value=(200, response, "")):
            self.assertEqual(snapops._get("http://test/mvp/", keys),
                             {keys[0]: "180;", keys[1]: "(1,2),(3,4)"})

    def test_unnamed_missing_metric_values_stay_explicitly_unknown(self):
        with patch.object(snapops.attrops, "_post", return_value=(200, {"attrVals": []}, "")):
            self.assertEqual(snapops._get("http://test/mvp/", ["工具-1.实际均值"]),
                             {"工具-1.实际均值": None})

    def test_malformed_or_ambiguous_metric_response_is_runtime_failure(self):
        for response in (None, [], {}, {"attrVals": "180;"}, {"attrVals": [1, 2]},
                         {"attrNames": None, "attrVals": [1]},
                         {"attrNames": [], "attrVals": [1]},
                         {"attrNames": ["其他工具.实际均值"], "attrVals": [1]},
                         {"attrNames": ["工具-1.实际均值"] * 2, "attrVals": [1, 2]}):
            with self.subTest(response=response), \
                    patch.object(snapops.attrops, "_post", return_value=(200, response, "")), \
                    self.assertRaises(errors.RuntimeFailure):
                snapops._get("http://test/mvp/", ["工具-1.实际均值"])

    def test_malformed_image_transport_is_one_runtime_json_and_does_not_write(self):
        response = {"attrNames": ["工具-1.输出图像"], "imgData": ["aW1hZ2U=!"],
                    "imgWidth": [12], "imgHeight": [8]}
        output = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "invalid.jpg"
            with patch.object(snapops.attrops, "_need_url", return_value="http://test/mvp/"), \
                    patch.object(snapops, "_info", return_value={"attrNames": ["输出图像"]}), \
                    patch.object(snapops.attrops, "_post", return_value=(200, response, "")), \
                    redirect_stdout(output):
                rc = snapops.snap("工具-1", attrs=[], out=str(path), as_json=True,
                                  url="http://test/mvp/")
            self.assertFalse(path.exists())
        self.assertEqual(rc, 5)
        payload = json.loads(output.getvalue())
        self.assertEqual(payload["phase"], "runtime")
        self.assertFalse(payload["ok"])
        self.assertIn("Base64", payload["error"])

    def test_invalid_component_schema_is_runtime_json_before_capture(self):
        for response in (["malformed"], True, {}, {"attrNames": "输出图像"}, {"attrNames": [[]]}):
            with self.subTest(response=response):
                output = io.StringIO()
                with patch.object(snapops.attrops, "_need_url", return_value="http://test/mvp/"), \
                        patch.object(snapops.attrops, "_post", return_value=(200, response, "")) as post, \
                        redirect_stdout(output):
                    rc = snapops.snap("工具-1", attrs=[], as_json=True, url="http://test/mvp/")
                payload = json.loads(output.getvalue())
                self.assertEqual(rc, 5)
                self.assertEqual(post.call_count, 1)
                self.assertEqual(payload["phase"], "runtime")
                self.assertIn("get-component-info", payload["error"])

    def test_bad_empty_image_diagnostics_are_runtime_json_not_uncaught_exceptions(self):
        for stage in ("image_value", "counter_value"):
            for response in ({"attrVals": 1}, ["malformed"]):
                with self.subTest(stage=stage, response=response):
                    counter_reads = 0

                    def post(_url, payload, _timeout):
                        nonlocal counter_reads
                        if payload["attrNames"] == ["工具-1.实际均值"]:
                            return 200, {"attrVals": ["180;"]}, ""
                        if payload["attrNames"] == ["工具-1.输出图像"]:
                            return 200, response if stage == "image_value" else {"attrVals": ["初始图像"]}, ""
                        counter_reads += 1
                        return 200, response if counter_reads == 2 else {"attrVals": ["1"]}, ""

                    available = ["实际均值", "输出图像"]
                    if stage == "counter_value":
                        available.append("发送帧数")
                    output = io.StringIO()
                    with patch.object(snapops.attrops, "_need_url", return_value="http://test/mvp/"), \
                            patch.object(snapops, "_info", return_value={"attrNames": available}), \
                            patch.object(snapops.attrops, "_post", side_effect=post), \
                            patch.object(snapops.attrops, "fetch_images", return_value=[]), \
                            patch.object(snapops.attrops, "log_size", return_value=0), \
                            patch.object(snapops.attrops, "image_log_reasons", return_value=[]), \
                            redirect_stdout(output):
                        rc = snapops.snap("工具-1", attrs=["实际均值"], image_attr="输出图像",
                                          as_json=True, url="http://test/mvp/")
                    payload = json.loads(output.getvalue())
                    self.assertEqual(rc, 5)
                    self.assertEqual(payload["phase"], "runtime")
                    self.assertFalse(payload["ok"])
                    self.assertIn("get-attributes", payload["error"])

    def test_empty_image_name_or_output_path_is_rejected_before_webapi(self):
        for options in ({"image_attr": ""}, {"image_attr": " "}, {"out": ""}, {"out": " \t"}):
            with self.subTest(options=options):
                output = io.StringIO()
                with patch.object(snapops, "_info") as info, redirect_stdout(output):
                    rc = snapops.snap("工具-1", as_json=True, **options)
                info.assert_not_called()
                self.assertEqual(rc, 2)
                self.assertEqual(json.loads(output.getvalue())["phase"], "parse")

    def test_undiscoverable_webapi_is_runtime_failure_not_capture_failure(self):
        output = io.StringIO()
        with patch.object(snapops.attrops, "_need_url", side_effect=errors.RuntimeFailure("未发现端口")), \
                patch.object(snapops.attrops, "discover", side_effect=SystemExit("未发现端口")), \
                redirect_stdout(output):
            rc = snapops.snap("工具-1", as_json=True)
        self.assertEqual(rc, 5)
        self.assertEqual(json.loads(output.getvalue())["phase"], "runtime")

    def test_image_evidence_rejects_invalid_dimensions(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(SystemExit, "尺寸非法"):
                snapops._write_image_evidence(
                    str(Path(tmp) / "bad.jpg"), b"x", 0, 8,
                    "输出图像", "jpg", False, False)


if __name__ == "__main__":
    unittest.main()
