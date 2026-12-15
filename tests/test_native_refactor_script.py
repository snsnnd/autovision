"""Contract tests for the offline ``script bench`` batch (Phase 8).

These tests never require MVPScriptTest.exe: the per-case compile step is
replaced by a stub so that batch-level semantics (validation, partial results,
error isolation and the explicit offline execution mode) are always exercised.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from vision_cli.buffer_store import RingBufferStore
from vision_cli.config import RuntimeConfig
from vision_cli.domains import script as script_dom
from vision_cli.envelope import CommandResult
from vision_cli.errors import RuntimeFailure, UsageError, ValidationError


def _make_cfg(root: Path) -> RuntimeConfig:
    project_dir = root / "projects"
    state_dir = root / "state"
    bin_dir = root / "bin"
    for path in (project_dir, state_dir, bin_dir):
        path.mkdir(parents=True, exist_ok=True)
    return RuntimeConfig.load(bin_dir=bin_dir, project_dir=project_dir, state_dir=state_dir)


def _ok_case(*_args, **_kwargs) -> CommandResult:
    return CommandResult(data={"compile_ok": True, "relocate_ok": True}, text="ok")


class ScriptBenchContractTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.cfg = _make_cfg(self.root)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_limit_must_be_positive(self) -> None:
        for bad in (0, -1):
            with self.subTest(limit=bad):
                with self.assertRaises(UsageError):
                    script_dom.script_bench(self.cfg, "demo.c", sweep="阈值=1,2", limit=bad)

    def test_empty_cases_are_structured_failure(self) -> None:
        cases = self.root / "empty.json"
        cases.write_text("[]", encoding="utf-8")
        with self.assertRaises(ValidationError) as ctx:
            script_dom.script_bench(self.cfg, "demo.c", cases_file=str(cases))
        self.assertEqual(ctx.exception.returncode, 4)
        self.assertEqual(ctx.exception.details["execution_mode"], "offline_compile")

    def test_invalid_cases_json_is_usage_error(self) -> None:
        bad_json = self.root / "bad.json"
        bad_json.write_text("{not json", encoding="utf-8")
        with self.assertRaises(UsageError):
            script_dom.script_bench(self.cfg, "demo.c", cases_file=str(bad_json))

        not_array = self.root / "object.json"
        not_array.write_text(json.dumps({"a": 1}), encoding="utf-8")
        with self.assertRaises(UsageError):
            script_dom.script_bench(self.cfg, "demo.c", cases_file=str(not_array))

    def test_missing_cases_file_and_no_source_are_usage_errors(self) -> None:
        with self.assertRaises(UsageError):
            script_dom.script_bench(self.cfg, "demo.c", cases_file=str(self.root / "nope.json"))
        with self.assertRaises(UsageError):
            script_dom.script_bench(self.cfg, "demo.c")

    def test_failed_case_is_preserved_and_batch_continues(self) -> None:
        cases = self.root / "cases.json"
        cases.write_text(json.dumps([{"阈值": 100}, {"阈值": 180}, {"阈值": 220}]), encoding="utf-8")

        def fake_test(_cfg, _script, *, project=None, attrs=None, timeout=15.0, compact=True):
            pair = (attrs or [""])[0]
            if pair.endswith("=180"):
                return CommandResult(data={}, returncode=1, phase="runtime", error="compile failed")
            return CommandResult(data={"metrics": {"pair": pair}}, text="ok")

        with mock.patch.object(script_dom, "script_test", side_effect=fake_test):
            res = script_dom.script_bench(self.cfg, "demo.c", project="p", cases_file=str(cases))

        self.assertEqual(res.returncode, 1)
        self.assertEqual(res.phase, "check")
        self.assertEqual(res.data["execution_mode"], "offline_compile")
        self.assertEqual(res.data["total_cases"], 3)
        self.assertEqual(res.data["passed_count"], 2)
        self.assertEqual(res.data["failed_count"], 1)
        results = res.data["results"]
        self.assertEqual([r["ok"] for r in results], [True, False, True])
        self.assertEqual(results[1]["error"], "compile failed")
        self.assertEqual(results[1]["input_attrs"], {"阈值": "180"})
        # Earlier and later results survive a mid-batch failure.
        self.assertEqual(results[0]["metrics"], {"pair": "阈值=100"})
        self.assertEqual(results[2]["metrics"], {"pair": "阈值=220"})

    def test_exception_in_one_case_does_not_abort_batch(self) -> None:
        cases = self.root / "cases.json"
        cases.write_text(json.dumps([{"a": 1}, {"a": 2}]), encoding="utf-8")

        def fake_test(*_args, **_kwargs):
            if fake_test.calls == 0:
                fake_test.calls += 1
                raise RuntimeFailure("bridge crashed")
            return CommandResult(data={}, text="ok")

        fake_test.calls = 0
        with mock.patch.object(script_dom, "script_test", side_effect=fake_test):
            res = script_dom.script_bench(self.cfg, "demo.c", cases_file=str(cases))

        self.assertEqual(res.data["total_cases"], 2)
        self.assertEqual(res.data["passed_count"], 1)
        first = res.data["results"][0]
        self.assertFalse(first["ok"])
        self.assertEqual(first["returncode"], 5)
        self.assertIn("bridge crashed", first["error"])

    def test_non_dict_case_is_rejected_per_case(self) -> None:
        cases = self.root / "cases.json"
        cases.write_text(json.dumps([42, {"a": 1}]), encoding="utf-8")
        with mock.patch.object(script_dom, "script_test", side_effect=_ok_case):
            res = script_dom.script_bench(self.cfg, "demo.c", cases_file=str(cases))
        self.assertEqual(res.data["total_cases"], 2)
        self.assertEqual(res.data["passed_count"], 1)
        self.assertFalse(res.data["results"][0]["ok"])

    def test_limit_caps_generated_sweep_cases(self) -> None:
        with mock.patch.object(script_dom, "script_test", side_effect=_ok_case):
            res = script_dom.script_bench(self.cfg, "demo.c", sweep="阈值=1,2,3,4", limit=2)
        self.assertEqual(res.data["total_cases"], 2)
        self.assertEqual(res.returncode, 0)

    def test_buffer_project_is_path_attribute_simulation_only(self) -> None:
        store = RingBufferStore(self.cfg, "buf_proj")
        ingested = store.ingest(image_bytes_data=b"\xff\xd8\xff\xd9", image_ext=".jpg", status="ok")
        image_path = ingested["record"]["image_path"]

        with mock.patch.object(script_dom, "script_test", side_effect=_ok_case) as stub:
            res = script_dom.script_bench(
                self.cfg,
                "demo.c",
                buffer_project="buf_proj",
                buffer_image_attr="输入图像路径",
            )

        self.assertEqual(res.returncode, 0)
        self.assertEqual(res.data["execution_mode"], "offline_compile")
        self.assertIn("仅将缓存图像路径作为脚本属性传入", res.data["execution_note"])
        self.assertIn("不加载图像进行逐图处理", res.data["execution_note"])
        kwargs = stub.call_args.kwargs
        self.assertEqual(kwargs["attrs"], [f"输入图像路径={image_path}"])

    def test_buffer_project_without_image_attr_is_usage_error(self) -> None:
        with self.assertRaises(UsageError):
            script_dom.script_bench(self.cfg, "demo.c", buffer_project="buf_proj")


class LiveScriptWriteTests(unittest.TestCase):
    """Phase 8 live write: explicit guards, reload trigger and rollback."""

    def setUp(self) -> None:
        from vision_cli import xml_store as xs

        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.cfg = _make_cfg(self.root)
        self.project = "live_proj"
        doc = xs.ProjectDocument.blank(self.cfg.resolve_project_file(self.project))
        doc.commit(apply=True, backup_root=self.root / "bak")
        (self.cfg.project_dir / self.project).mkdir(parents=True, exist_ok=True)
        (self.cfg.bin_dir / "MVPScriptTest.exe").write_bytes(b"MZ")
        self.parsed = {
            "compile_ok": True,
            "relocate_ok": True,
            "on_image_proc_passed": True,
            "warnings": [],
            "errors": [],
        }

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _patch_compile(self):
        return mock.patch.object(
            script_dom, "_run_mvpscripttest", return_value=(0, [], self.parsed)
        )

    def test_live_requires_apply_and_component(self) -> None:
        with self.assertRaises(UsageError):
            script_dom.script_write(self.cfg, self.project, "demo.c", content="int x;", live=True, verify=False)
        with self.assertRaises(UsageError):
            script_dom.script_write(
                self.cfg, self.project, "demo.c", content="int x;",
                live=True, apply=True, verify=False,
            )

    def test_live_requires_native_host_and_matching_project(self) -> None:
        with self._patch_compile(), mock.patch(
            "vision_cli.host_client.discover_base", return_value="http://127.0.0.1:8090/mvp/"
        ):
            with self.assertRaises(RuntimeFailure):
                script_dom.script_write(
                    self.cfg, self.project, "demo.c", content="int x;",
                    live=True, apply=True, live_comp="检测器-1",
                )
        from vision_cli.errors import ConflictError

        with (
            self._patch_compile(),
            mock.patch("vision_cli.host_client.discover_base", return_value="native://127.0.0.1:18066"),
            mock.patch(
                "vision_cli.native_client.get_attr_values",
                return_value={"values": {"组件管理器.当前工程名称": "other_proj"}, "missing": []},
            ),
        ):
            with self.assertRaises(ConflictError):
                script_dom.script_write(
                    self.cfg, self.project, "demo.c", content="int x;",
                    live=True, apply=True, live_comp="检测器-1",
                )

    def test_live_write_reload_uses_kernel_and_does_not_claim_frame_effect(self) -> None:
        with (
            self._patch_compile(),
            mock.patch("vision_cli.host_client.discover_base", return_value="native://127.0.0.1:18066"),
            mock.patch(
                "vision_cli.native_client.get_attr_values",
                return_value={"values": {"组件管理器.当前工程名称": self.project}, "missing": []},
            ),
            mock.patch(
                "vision_cli.native_client.script_read",
                return_value={"text": "int old;", "hash": "oldhash"},
            ) as read,
            mock.patch(
                "vision_cli.native_client.script_write",
                return_value={"verified": True, "new": {"hash": "newhash"}},
            ) as write,
            mock.patch(
                "vision_cli.native_client.reload_script",
                return_value={"reload_requested": True, "frames_verified": False},
            ) as reload,
        ):
            res = script_dom.script_write(
                self.cfg, self.project, "demo.c", content="int new;",
                live=True, apply=True, live_comp="检测器-1",
            )
        self.assertEqual(res.returncode, 0)
        self.assertEqual(res.data["effect_tier"], "applied_to_host_runtime_reload_requested")
        self.assertFalse(res.data["runtime_effect_verified"])
        self.assertFalse(res.data["reload"]["frames_verified"])
        write.assert_called_once()
        reload.assert_called_once_with(
            self.cfg, "检测器-1", "demo.c", host="127.0.0.1", timeout=15.0
        )
        read.assert_called_once()

    def test_live_expect_success_marks_runtime_verified(self) -> None:
        with (
            self._patch_compile(),
            mock.patch("vision_cli.host_client.discover_base", return_value="native://127.0.0.1:18066"),
            mock.patch(
                "vision_cli.native_client.get_attr_values",
                side_effect=[
                    {"values": {"组件管理器.当前工程名称": self.project}},
                    {"values": {"脚本工具-1.结果": "OK"}},
                ],
            ),
            mock.patch("vision_cli.native_client.script_read", return_value={"text": "int old;"}),
            mock.patch("vision_cli.native_client.script_write", return_value={"verified": True}),
            mock.patch("vision_cli.native_client.reload_script", return_value={"reload_requested": True}),
        ):
            res = script_dom.script_write(
                self.cfg, self.project, "demo.c", content="int new;",
                live=True, apply=True, live_comp="脚本工具-1",
                live_expect=["脚本工具-1.结果=OK"], live_timeout=1.0,
            )
        self.assertTrue(res.data["runtime_effect_verified"])
        self.assertEqual(res.data["effect_tier"], "applied_to_host_runtime_verified")

    def test_live_expect_failure_rolls_back(self) -> None:
        def fake_values(_cfg, keys, **_kwargs):
            if list(keys) == ["组件管理器.当前工程名称"]:
                return {"values": {"组件管理器.当前工程名称": self.project}}
            return {"values": {"脚本工具-1.结果": "NG"}}

        with (
            self._patch_compile(),
            mock.patch("vision_cli.host_client.discover_base", return_value="native://127.0.0.1:18066"),
            mock.patch("vision_cli.native_client.get_attr_values", side_effect=fake_values),
            mock.patch("vision_cli.native_client.script_read", return_value={"text": "int old;"}),
            mock.patch("vision_cli.native_client.script_write", return_value={"verified": True}),
            mock.patch("vision_cli.native_client.reload_script", return_value={"reload_requested": True}),
        ):
            with self.assertRaises(RuntimeFailure) as ctx:
                script_dom.script_write(
                    self.cfg, self.project, "demo.c", content="int new;",
                    live=True, apply=True, live_comp="脚本工具-1",
                    live_expect=["脚本工具-1.结果=OK"], live_timeout=0.4,
                )
        self.assertEqual(ctx.exception.details["code"], "MVP_SCRIPT_RUNTIME_VERIFY_FAILED")
        self.assertEqual(ctx.exception.details["rollback"], "restored_previous_source")

    def test_reload_failure_rolls_back_previous_source(self) -> None:
        writes: list[str] = []

        def fake_write(_cfg, _root, _name, *, content=None, **_kwargs):
            writes.append(str(content))
            return {"verified": True}

        with (
            self._patch_compile(),
            mock.patch("vision_cli.host_client.discover_base", return_value="native://127.0.0.1:18066"),
            mock.patch(
                "vision_cli.native_client.get_attr_values",
                return_value={"values": {"组件管理器.当前工程名称": self.project}, "missing": []},
            ),
            mock.patch(
                "vision_cli.native_client.script_read",
                return_value={"text": "int old;", "hash": "oldhash"},
            ),
            mock.patch("vision_cli.native_client.script_write", side_effect=fake_write),
            mock.patch(
                "vision_cli.native_client.reload_script",
                side_effect=[
                    RuntimeFailure("reload rejected", details={"code": "MVP_RELOAD_FAILED"}),
                    {"reload_requested": True},
                ],
            ),
        ):
            with self.assertRaises(RuntimeFailure) as ctx:
                script_dom.script_write(
                    self.cfg, self.project, "demo.c", content="int new;",
                    live=True, apply=True, live_comp="检测器-1",
                )
        self.assertEqual(ctx.exception.details["rollback"], "restored_previous_source")
        self.assertEqual(writes, ["int new;", "int old;"])

    def test_live_write_joins_attribute_event_when_session_emits_reload_event(self) -> None:
        fake_sess = mock.MagicMock()
        fake_sess.request.side_effect = [
            {"data": {"events": []}},
            {"data": {"events": [{"major": 6, "minor": 1, "component": "脚本工具-1", "received_at": "2026-12-07T10:38:00Z"}]}},
        ]
        with (
            self._patch_compile(),
            mock.patch("vision_cli.host_client.discover_base", return_value="native://127.0.0.1:18066"),
            mock.patch("vision_cli.native_client.find_native_bridge", return_value=Path("mvp_bridge.exe")),
            mock.patch("vision_cli.native_session.NativeSession", return_value=fake_sess),
            mock.patch(
                "vision_cli.native_client.get_attr_values",
                side_effect=[
                    {"values": {"组件管理器.当前工程名称": self.project}},
                    {"values": {"脚本工具-1.结果": "OK"}},
                ],
            ),
            mock.patch("vision_cli.native_client.script_read", return_value={"text": "int old;"}),
            mock.patch("vision_cli.native_client.script_write", return_value={"verified": True}),
            mock.patch("vision_cli.native_client.reload_script", return_value={"reload_requested": True}),
        ):
            res = script_dom.script_write(
                self.cfg, self.project, "demo.c", content="int new;",
                live=True, apply=True, live_comp="脚本工具-1",
                live_expect=["脚本工具-1.结果=OK"], live_timeout=1.0,
            )
        self.assertTrue(res.data["runtime_effect_verified"])
        self.assertTrue(res.data["event_join"]["supported"])
        self.assertTrue(res.data["event_join"]["matched"])
        self.assertEqual(res.data["event_join"]["attribute_events"][0]["component"], "脚本工具-1")
        fake_sess.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
