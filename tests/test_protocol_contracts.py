import contextlib
import copy
import io
import json
import socket
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

from mvpcli import attrops, cfgio, errors, flashops, monitorops, paths, pcpops


class ConfigTests(unittest.TestCase):
    def test_encoding_detection(self):
        for encoding, detected in (("utf-8-sig", "utf-8-sig"), ("gbk", "gbk"),
                                   ("utf-16", "utf-16"), ("utf-16-le", "utf-16-le"),
                                   ("utf-16-be", "utf-16-be")):
            with self.subTest(encoding=encoding):
                raw = '<Config><Name>中文</Name></Config>\r\n'.encode(encoding)
                self.assertEqual(cfgio.detect_encoding(raw), detected)

    def test_set_tag_preserves_unrelated_text(self):
        original = '<!-- keep -->\r\n<AutoRun>false</AutoRun>\n<Name>原值</Name>'
        updated = cfgio.set_tag(original, "AutoRun", "true")
        self.assertEqual(updated, original.replace("false", "true"))

    def test_missing_tag_refused(self):
        with self.assertRaises(SystemExit):
            cfgio.set_tag('<AutoRun>false</AutoRun>', "Missing", "x")

    def test_self_closing_tag_attribute(self):
        self.assertEqual(cfgio.get_tag('<Port value="COM8"/>', "Port"), "COM8")
        self.assertEqual(cfgio.set_tag('<Port value="COM8"/>', "Port", "COM9"),
                         '<Port value="COM9"/>')

    def test_apply_preserves_encoding_and_backup(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for encoding in ("gbk", "utf-8-sig", "utf-16-le"):
                with self.subTest(encoding=encoding):
                    cfg = root / (encoding + ".cfg")
                    original = '<!-- 中文 -->\r\n<AutoRun>false</AutoRun>\r\n'.encode(encoding)
                    cfg.write_bytes(original)
                    with patch.dict(paths.APPS, {"fixture": {"cfg": cfg, "label": "fixture"}}), \
                         patch.object(cfgio.procs, "running", return_value=[]), \
                         patch.object(paths, "BACKUP_DIR", root / "backups"), \
                         contextlib.redirect_stdout(io.StringIO()):
                        self.assertEqual(cfgio.set_values("fixture", ["AutoRun=true"], True), 0)
                    expected = original.decode(encoding).replace("false", "true").encode(encoding)
                    self.assertEqual(cfg.read_bytes(), expected)
                    self.assertEqual(next((root / "backups").rglob(cfg.name)).read_bytes(), original)

    def test_preview_allowed_when_holder_running(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "fixture.cfg"
            original = b"<AutoRun>false</AutoRun>"
            cfg.write_bytes(original)
            with patch.dict(paths.APPS, {"fixture": {"cfg": cfg, "label": "fixture"}}), \
                 patch.object(cfgio.procs, "running", return_value=[type("Proc", (), {"pid": 123})()]), \
                 contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(cfgio.set_values("fixture", ["AutoRun=true"], False), 0)
            self.assertEqual(cfg.read_bytes(), original)

    def test_nested_val_wrapper_preserved(self):
        original = '<AutoRun type="5"><Val>false</Val><UILevel>0</UILevel></AutoRun>'
        self.assertEqual(cfgio.set_tag(original, "AutoRun", "true"),
                         original.replace("false", "true"))


class ImageResponseContracts(unittest.TestCase):
    def _response(self):
        return {"attrNames": ["工具-1.输出图像"], "imgData": ["aW1hZ2U="],
                "imgWidth": [12], "imgHeight": [8]}

    def _fetch(self, data, attrs=None):
        with patch.object(attrops, "_post", return_value=(200, data, "")):
            return attrops.fetch_images("http://127.0.0.1:1/mvp/",
                                        attrs or ["工具-1.输出图像"])

    def test_valid_response_preserves_attribute_and_decodes_payload(self):
        data = self._response()
        data["imgWidth"], data["imgHeight"] = ["12"], ["8"]
        self.assertEqual(self._fetch(data), [{"attribute": "工具-1.输出图像",
                         "data": b"image", "width": 12, "height": 8}])

    def test_reordered_requested_images_keep_their_own_metadata(self):
        data = {"attrNames": ["工具-2.输出图像", "工具-1.输出图像"],
                "imgData": ["Yg==", "YQ=="], "imgWidth": [20, 12], "imgHeight": [10, 8]}
        frames = self._fetch(data, ["工具-1.输出图像", "工具-2.输出图像"])
        self.assertEqual([(f["attribute"], f["data"], f["width"], f["height"]) for f in frames],
                         [("工具-2.输出图像", b"b", 20, 10), ("工具-1.输出图像", b"a", 12, 8)])

    def test_all_empty_arrays_mean_no_image(self):
        self.assertEqual(self._fetch({key: [] for key in self._response()}), [])

    def test_empty_payload_remains_unavailable_not_a_valid_image(self):
        data = self._response()
        data.update(imgData=[""], imgWidth=[0], imgHeight=[0])
        self.assertEqual(self._fetch(data)[0]["data"], b"")

    def test_non_object_image_response_is_runtime_failure(self):
        for value in (None, [], "response", 1):
            with self.subTest(value=value), self.assertRaises(errors.RuntimeFailure):
                self._fetch(value)

    def test_every_image_response_column_must_be_an_array(self):
        for key in self._response():
            for value in (None, "", {}, 0):
                with self.subTest(key=key, value=value):
                    data = self._response()
                    data[key] = value
                    with self.assertRaises(errors.RuntimeFailure):
                        self._fetch(data)
            data = self._response()
            del data[key]
            with self.subTest(missing=key), self.assertRaises(errors.RuntimeFailure):
                self._fetch(data)

    def test_image_response_column_lengths_must_match(self):
        for key in self._response():
            for value in ([], self._response()[key] * 2):
                with self.subTest(key=key, value=value):
                    data = self._response()
                    data[key] = value
                    with self.assertRaises(errors.RuntimeFailure):
                        self._fetch(data)

    def test_unrequested_or_repeated_image_names_are_rejected(self):
        for names in (["其他工具.输出图像"], ["工具-1.输出图像"] * 2, [None], [[]]):
            with self.subTest(names=names):
                data = {key: values * len(names) for key, values in self._response().items()}
                data["attrNames"] = names
                with self.assertRaises(errors.RuntimeFailure):
                    self._fetch(data)

    def test_malformed_base64_does_not_silently_discard_characters(self):
        for value in ("aW1hZ2U=!", "aW1hZ2U", "aW1 hZ2U=", "非ASCII", None, 7, [], {}):
            with self.subTest(value=value):
                data = self._response()
                data["imgData"] = [value]
                with self.assertRaises(errors.RuntimeFailure):
                    self._fetch(data)

    def test_nonempty_payload_requires_positive_integer_dimensions(self):
        for key in ("imgWidth", "imgHeight"):
            for value in (True, False, 1.5, "1.5", -1, 0, None, [], {}, "NaN"):
                with self.subTest(key=key, value=value):
                    data = self._response()
                    data[key] = [value]
                    with self.assertRaises(errors.RuntimeFailure):
                        self._fetch(data)


class WebApiTests(unittest.TestCase):
    def response(self, body, expect_json=True):
        with patch.object(attrops.urllib.request, "urlopen") as opened:
            response = opened.return_value.__enter__.return_value
            response.status = 200
            response.read.return_value = body
            result = attrops._post("http://127.0.0.1:1/mvp/test", {"名字": "值"}, 0.5,
                                   expect_json=expect_json)
            req = opened.call_args.args[0]
            self.assertEqual(json.loads(req.data.decode("utf-8")), {"名字": "值"})
            self.assertEqual(req.get_header("Content-type"), "application/json")
            return result

    def test_json_response(self):
        self.assertEqual(self.response(b'{"attrVals":["12"]}')[1], {"attrVals": ["12"]})

    def test_plain_ok_response(self):
        self.assertEqual(self.response(b" OK\r\n", False)[1], "OK")

    def test_invalid_json_refused(self):
        with self.assertRaises(errors.RuntimeFailure):
            self.response(b"not json")

    def test_timeout_is_not_success(self):
        with patch.object(attrops.urllib.request, "urlopen", side_effect=socket.timeout("timeout")):
            with self.assertRaises(errors.RuntimeFailure):
                attrops._post("http://127.0.0.1:1/mvp/test", {}, 0.01)

    def test_discovery_skips_non_webapi_ports(self):
        with patch.object(attrops, "_post", side_effect=[(200, {}, ""),
                                                         (200, {"compNames": ["组件管理器"]}, "")]):
            self.assertEqual(attrops.discover(ports=[12, 11], verbose=False), attrops.base_of(12))

    def test_discovery_refuses_no_candidate(self):
        with patch.object(attrops, "listening_ports_of_mvp", return_value=[]):
            with self.assertRaises(SystemExit):
                attrops.discover(verbose=False)

    def test_get_attrs_marks_missing_values_unknown(self):
        output = io.StringIO()
        with patch.object(attrops, "_post", return_value=(200, {"attrVals": ["1"]}, "")), \
             contextlib.redirect_stdout(output):
            self.assertEqual(attrops.get_attrs("http://127.0.0.1:1/mvp/", ["a.x", "b.y"], True), 0)
        self.assertEqual(json.loads(output.getvalue())["values"], {"a.x": "1", "b.y": None})

    def test_execute_decodes_nested_json(self):
        output = io.StringIO()
        with patch.object(attrops, "_post", return_value=(200, '{"result": true}', "")), \
             contextlib.redirect_stdout(output):
            self.assertEqual(attrops.cmd_exec("http://127.0.0.1:1/mvp/", '{"cmd":"test"}'), 0)
        self.assertEqual(json.loads(output.getvalue()), {"result": True})

    def test_write_sends_pairs_and_accepts_documented_ok_response(self):
        calls = [(200, "OK", ""), (200, {"attrVals": ["a=b"]}, "")]
        with patch.object(attrops, "_post", side_effect=calls) as post, \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(attrops.set_attrs("http://127.0.0.1:1/mvp/", ["camera.name=a=b"]), 0)
        first = post.call_args_list[0]
        self.assertEqual(first.args[1],
                         {"attrNames": ["camera.name"], "attrVals": ["a=b"]})
        self.assertFalse(first.kwargs["expect_json"])
    def test_write_json_includes_readback_evidence(self):
        output = io.StringIO()
        calls = [(200, "OK", ""), (200, {"attrVals": ["a=b"]}, "")]
        with patch.object(attrops, "_post", side_effect=calls), \
                contextlib.redirect_stdout(output):
            self.assertEqual(attrops.set_attrs(
                "http://127.0.0.1:1/mvp/", ["camera.name=a=b"], as_json=True), 0)
        payload = json.loads(output.getvalue())
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["returncode"], 0)
        self.assertEqual(payload["writes"][0]["requested"], "a=b")
        self.assertEqual(payload["writes"][0]["readback"], "a=b")
        self.assertTrue(payload["writes"][0]["consistent"])
        self.assertEqual(payload["server"]["text"], "OK")

    def test_strict_write_uses_runtime_type_and_range_before_set(self):
        output = io.StringIO()
        with patch.object(attrops, "component_info_data", return_value={
                    "是否启用": {"value": "false", "type": 5, "range": ""},
                    "模式": {"value": "A", "type": 4, "range": "A;B;"},
                }), \
                patch.object(attrops, "_post", side_effect=[
                    (200, "OK", ""), (200, {"attrVals": ["true", "B"]}, "")]), \
                contextlib.redirect_stdout(output):
            self.assertEqual(attrops.set_attrs(
                "http://127.0.0.1:1/mvp/",
                ["组件.是否启用=true", "组件.模式=B"],
                strict=True, as_json=True), 0)
        payload = json.loads(output.getvalue())
        self.assertTrue(payload["validation"]["strict"])
        self.assertTrue(all(x["valid"] for x in payload["validation"]["attributes"]))

    def test_json_readback_mismatch_is_machine_readable(self):
        output = io.StringIO()
        with patch.object(attrops, "_post", side_effect=[
                    (200, "OK", ""), (200, {"attrVals": ["different"]}, "")]), \
                contextlib.redirect_stdout(output):
            self.assertEqual(attrops.set_attrs(
                "http://127.0.0.1:1/mvp/", ["组件.属性=expected"],
                as_json=True), 4)
        payload = json.loads(output.getvalue())
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["phase"], "readback")
        self.assertFalse(payload["writes"][0]["consistent"])

    def test_json_runtime_failure_is_machine_readable(self):
        output = io.StringIO()
        with patch.object(attrops, "_post",
                          side_effect=errors.RuntimeFailure("断开")), \
                contextlib.redirect_stdout(output):
            self.assertEqual(attrops.set_attrs(
                "http://127.0.0.1:1/mvp/", ["组件.属性=value"],
                as_json=True), 5)
        payload = json.loads(output.getvalue())
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["returncode"], 5)
        self.assertEqual(payload["phase"], "set")

    def test_wait_json_success_has_contract(self):
        output = io.StringIO()
        with patch.object(attrops, "_need_url", return_value="http://127.0.0.1:1/mvp/"), \
                patch.object(attrops, "_post", side_effect=[
                    (200, {"attrVals": ["1"]}, ""),
                    (200, {"attrVals": ["2"]}, "")]), \
                contextlib.redirect_stdout(output):
            self.assertEqual(attrops.wait_attribute(
                None, "组件.计数", timeout=1, as_json=True), 0)
        payload = json.loads(output.getvalue())
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["returncode"], 0)
        self.assertTrue(payload["changed"])

    def test_wait_json_timeout_has_failure_contract(self):
        output = io.StringIO()
        with patch.object(attrops, "_need_url", return_value="http://127.0.0.1:1/mvp/"), \
                patch.object(attrops, "_post",
                             return_value=(200, {"attrVals": ["1"]}, "")), \
                contextlib.redirect_stdout(output):
            self.assertEqual(attrops.wait_attribute(
                None, "组件.计数", timeout=0.01, interval=0.001,
                as_json=True), 4)
        payload = json.loads(output.getvalue())
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["phase"], "timeout")
        self.assertEqual(payload["returncode"], 4)

        output = io.StringIO()
        with patch.object(attrops, "component_info_data", return_value={
                    "模式": {"value": "A", "type": 4, "range": "A;B;"},
                }), \
                patch.object(attrops, "_post") as post, \
                contextlib.redirect_stdout(output):
            self.assertEqual(attrops.set_attrs(
                "http://127.0.0.1:1/mvp/", ["组件.模式=C"],
                strict=True, as_json=True), 4)
        payload = json.loads(output.getvalue())
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["returncode"], 4)
        post.assert_not_called()

        with patch.object(attrops, "component_info_data", return_value={
                    "模式": {"value": "A", "type": 4, "range": "A;B;"},
                }), \
                patch.object(attrops, "_post") as post:
            with self.assertRaisesRegex(SystemExit, "严格属性预检失败"):
                attrops.set_attrs("http://127.0.0.1:1/mvp/",
                                  ["组件.模式=C"], strict=True)
        post.assert_not_called()


class MonitorTests(unittest.TestCase):
    def setUp(self):
        self.profile = copy.deepcopy(monitorops.DEFAULT_PROFILE)
        self.profile["expect"].update(ng_values=["NG"], webapi=False)
        self.snap = {"ts": "2026-11-26T00:00:00", "proc": [
            {"name": "MVP_QApp", "pid": 123, "rss_mb": 100}],
            "data": {"ok": True, "gap_s": 0, "recent": 20, "last": "00:00:00",
                     "results": ["OK"] * 20, "samples": ["OK"]},
            "log": {"ok": True, "hits": []}, "web": {"ok": True, "skipped": True}}

    def rules(self):
        return {f["rule"] for f in monitorops.evaluate(self.profile, self.snap)}

    def test_healthy_snapshot(self):
        self.assertEqual(self.rules(), set())

    def test_process_missing(self):
        self.snap["proc"] = []
        self.assertIn("process_missing", self.rules())

    def test_silence_and_memory_detected(self):
        self.snap["data"]["gap_s"] = 61
        self.snap["proc"][0]["rss_mb"] = 3001
        self.assertEqual(self.rules(), {"data_silence", "memory"})

    def test_ng_ratio_above_threshold(self):
        self.snap["data"]["results"] = ["ng"] * 7 + ["OK"] * 13
        self.assertIn("ng_rate", self.rules())

    def test_ng_ratio_at_threshold_not_above(self):
        self.snap["data"]["results"] = ["NG"] * 6 + ["OK"] * 14
        self.assertNotIn("ng_rate", self.rules())

    def test_undefined_ng_rule_is_not_guessed(self):
        self.profile["expect"]["ng_values"] = []
        self.snap["data"]["results"] = ["NG"] * 20
        self.assertNotIn("ng_rate", self.rules())

    def test_metric_above_limit(self):
        self.profile["expect"]["metrics"] = [{"key": "detector.time", "max": 200}]
        self.snap["web"] = {"ok": True, "values": {"detector.time": "201"}}
        self.assertIn("metric", self.rules())

    def test_zero_ng_threshold_means_zero_tolerance(self):
        self.profile["expect"]["ng_rate_max"] = 0
        self.snap["data"]["results"] = ["NG"] + ["OK"] * 19
        self.assertIn("ng_rate", self.rules())

    def test_each_required_process_must_be_present(self):
        self.profile["expect"]["process"] = ["MVP_QApp", "MVPlatform"]
        self.assertIn("process_missing", self.rules())


class PcpReadOnlyTests(unittest.TestCase):
    def test_object_names_exclude_factory_nodes(self):
        text = '<root><工厂 type="1"/><输出端子-8 type="2"></输出端子-8></root>'
        self.assertEqual(flashops.object_names(text), ["输出端子-8"])

    def test_exact_object_block_and_missing_object(self):
        text = '<root><输出端子-8 type="2"><输入信号><Val>false</Val></输入信号></输出端子-8></root>'
        self.assertEqual(flashops.obj_block(text, "输出端子-8"),
                         text[len("<root>"):-len("</root>")])
        self.assertIsNone(flashops.obj_block(text, "输出端子-2"))

    def test_board_section_ports_and_descriptions(self):
        board = ('<OutPutList><item port="Relay" text="剔除输出"/></OutPutList>'
                 '<InputPutList><item port="INA1" text="触发输入"/></InputPutList>')
        ports = pcpops._board_ports(board)
        self.assertEqual(ports["Relay"], {"section": "OutPutList", "desc": "剔除输出"})
        self.assertEqual(ports["INA1"]["section"], "InputPutList")

    def validate_bytes(self, raw):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "flash0.pcp"
            path.write_bytes(raw)
            with patch.object(paths, "VIRPCP_DIR", Path(tmp)), \
                 contextlib.redirect_stdout(io.StringIO()):
                rc = flashops.validate_flash("0")
            self.assertEqual(path.read_bytes(), raw)
            return rc

    def test_terminal_nul_is_preserved_by_validation(self):
        raw = '<root><输出端子-8 type="2"></输出端子-8></root>'.encode("gbk") + b"\x00"
        self.assertEqual(self.validate_bytes(raw), 0)

    def test_invalid_tail_is_not_success_or_rewritten(self):
        self.assertEqual(self.validate_bytes(b"<root></root>trailing_garbage"), 4)

    def test_second_root_is_reported_for_manual_review_without_rewriting(self):
        raw = b"<root></root>\x00<root></root>\x00"
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "flash0.pcp"
            path.write_bytes(raw)
            output = io.StringIO()
            with patch.object(paths, "VIRPCP_DIR", Path(tmp)), contextlib.redirect_stdout(output):
                flashops.validate_flash("0")
            self.assertIn("需人工核对", output.getvalue())
            self.assertEqual(path.read_bytes(), raw)


if __name__ == "__main__":
    unittest.main()
