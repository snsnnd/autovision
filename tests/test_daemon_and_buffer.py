"""Tests for RingBufferStore, ConnectOnlyCollector, buffer replay, and resident daemon."""

from __future__ import annotations

import base64
import io
import json
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from vision_cli import cli
from vision_cli.buffer_store import CollectorConfig, ConnectOnlyCollector, RingBufferStore
from vision_cli.config import RuntimeConfig
from vision_cli.daemon import (
    CollectorManager,
    VcliDaemonServer,
    acquire_daemon_lock,
    connect_running_daemon,
    daemon_lock_path,
    release_daemon_lock,
    start_daemon_background,
    stop_daemon_background,
)
from vision_cli.domains import buffer as buf_dom
from vision_cli.domains import comp as comp_dom
from vision_cli.domains import daemon as daemon_dom
from vision_cli.domains import project as proj_dom
from vision_cli.errors import ConflictError, RuntimeFailure, UsageError


# Minimal valid 1x1 JPEG bytes
_TINY_JPEG = bytes.fromhex(
    "ffd8ffe000104a46494600010101004800480000ffdb00430003020202020203"
    "0202020303030304060404040404080606050609080a0a090809090a0c0f0c0a"
    "0b0e0b09090d110d0e0f101011100a0c12131210130f101010ffc0000b080001"
    "000101011100ffc40014000100000000000000000000000000000009ffc40014"
    "100100000000000000000000000000000000ffda0008010100003f00d2cf20ffd9"
)


def _make_cfg(tmp: Path) -> RuntimeConfig:
    proj_dir = tmp / "projects"
    state_dir = tmp / "state"
    proj_dir.mkdir(parents=True, exist_ok=True)
    state_dir.mkdir(parents=True, exist_ok=True)
    return RuntimeConfig.load(project_dir=proj_dir, state_dir=state_dir)


class _StubWebApi:
    """Minimal MVPlatform WebApi stub for deterministic Connect-Only collector tests."""

    def __init__(self, *, project_name: str, work_state: str = "正在运行", ok_value: str = "true") -> None:
        self.project_name = project_name
        self.work_state = work_state
        self.ok_value = ok_value
        self.frame_counter = 10
        self.bump_after_counter_reads: int | None = None
        self._counter_reads = 0
        self.server: ThreadingHTTPServer | None = None
        self.base_url: str = ""

    def __enter__(self) -> "_StubWebApi":
        stub = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: object) -> None:
                return

            def _reply_json(self, obj: dict[str, object]) -> None:
                raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or "0")
                req = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
                if self.path == "/mvp/get-components-list":
                    self._reply_json({"compNames": ["组件管理器", "检测器-3"]})
                    return
                if self.path == "/mvp/get-attributes":
                    names = list(req.get("attrNames") or [])
                    vals: list[object] = []
                    for n in names:
                        if n == "组件管理器.当前工程名称":
                            vals.append(stub.project_name)
                        elif n == "组件管理器.工作状态":
                            vals.append(stub.work_state)
                        elif n == "检测器-3.处理帧数":
                            stub._counter_reads += 1
                            if stub.bump_after_counter_reads is not None and stub._counter_reads == stub.bump_after_counter_reads:
                                stub.frame_counter += 1
                            vals.append(str(stub.frame_counter))
                        elif n == "检测器-3.是否合格":
                            vals.append(stub.ok_value)
                        elif n == "检测器-3.得分":
                            vals.append("98.5")
                        else:
                            vals.append("0")
                    self._reply_json({"attrNames": names, "attrVals": vals})
                    return
                if self.path == "/mvp/get-component-info":
                    self._reply_json({
                        "attrNames": ["输出图像", "处理帧数", "是否合格", "得分"],
                        "attrVals": ["", str(stub.frame_counter), stub.ok_value, "98.5"],
                        "attrTypes": [10, 1, 5, 3],
                        "attrRanges": ["", "", "", ""],
                    })
                    return
                if self.path == "/mvp/get-component-image":
                    b64 = base64.b64encode(_TINY_JPEG).decode("ascii")
                    names = list(req.get("attrNames") or ["检测器-3.输出图像"])
                    self._reply_json({
                        "attrNames": names,
                        "imgWidth": [1 for _ in names],
                        "imgHeight": [1 for _ in names],
                        "imgData": [b64 for _ in names],
                        "imgType": ["jpg" for _ in names],
                    })
                    return
                self.send_response(404)
                self.end_headers()

        srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        srv.daemon_threads = True
        self.server = srv
        self.base_url = f"http://127.0.0.1:{srv.server_address[1]}/mvp/"
        threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True).start()
        return self

    def __exit__(self, *args: object) -> None:
        if self.server:
            self.server.shutdown()
            self.server.server_close()


class RingBufferTests(unittest.TestCase):
    def test_eviction_prefers_oldest_ok_and_never_drops_pinned(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td))
            store = RingBufferStore(cfg, "PinBoard", max_items=3, max_bytes=10 * 1024 * 1024)

            r1 = store.ingest(image_bytes_data=_TINY_JPEG, image_ext=".jpg", status="ok", camera_id="c1")["record"]
            r2 = store.ingest(image_bytes_data=_TINY_JPEG, image_ext=".jpg", status="ng", camera_id="c1")["record"]
            r3 = store.ingest(image_bytes_data=_TINY_JPEG, image_ext=".jpg", status="ok", camera_id="c1")["record"]
            self.assertIsNone(r1["inspection_id"])

            # Pin oldest ok record (r1), then push 2 more records to exceed max_items=3
            store.set_pin(r1["capture_id"], True, pinned_by="tester")
            r4 = store.ingest(image_bytes_data=_TINY_JPEG, image_ext=".jpg", status="ok", camera_id="c1")["record"]
            res5 = store.ingest(image_bytes_data=_TINY_JPEG, image_ext=".jpg", status="ok", camera_id="c1")

            listed = store.list_records(limit=20)
            kept_ids = {r["capture_id"] for r in listed["records"]}
            # Pinned r1 must survive; NG r2 must survive longer than unpinned OK r3/r4!
            self.assertIn(r1["capture_id"], kept_ids)
            self.assertIn(r2["capture_id"], kept_ids)
            self.assertNotIn(r3["capture_id"], kept_ids)
            self.assertIn(res5["record"]["capture_id"], kept_ids)
            self.assertEqual(len(kept_ids), 3)

            # Evicted image file for r3 must be cleaned up on disk
            self.assertFalse(Path(r3["image_path"]).exists())
            self.assertTrue(Path(r1["image_path"]).is_file())

            # Pin all remaining records -> exceeding limit sets pinned_over_budget instead of dropping pinned!
            store.set_pin(r2["capture_id"], True)
            store.set_pin(res5["record"]["capture_id"], True)
            prune_res = store.prune(max_items=2)
            self.assertTrue(prune_res["pinned_over_budget"])
            self.assertEqual(prune_res["remaining_count"], 3)

            # Explicit clear_unpinned also leaves pinned untouched
            clear_res = store.prune(clear_unpinned=True)
            self.assertEqual(clear_res["remaining_count"], 3)
            self.assertEqual(clear_res["removed_count"], 0)

    def test_buffer_replay_stages_isolated_bundle_and_blocks_execute_when_host_busy(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = _make_cfg(root)
            # Create a genuine MVPlatform project XML inside isolated temp project_dir (never touching bin_win64)
            with mock.patch("vision_cli.xml_store.assert_no_holders"):
                proj_dom.project_new(cfg, "BoardProj", apply=True)
                comp_dom.comp_add(cfg, "BoardProj", "虚拟相机设备", apply=True)
            src_xml = cfg.resolve_project_file("BoardProj")
            orig_bytes = src_xml.read_bytes()

            store = RingBufferStore(cfg, "BoardProj")
            r_ng = store.ingest(image_bytes_data=_TINY_JPEG, image_ext=".jpg", status="ng", camera_id="c1", pinned=True)["record"]
            store.ingest(image_bytes_data=_TINY_JPEG, image_ext=".jpg", status="ok", camera_id="c1")

            staged = buf_dom.buffer_replay(cfg, "BoardProj", pinned_only=True, apply=True)
            self.assertTrue(staged.data["applied"])
            self.assertEqual(staged.data["staged_count"], 1)
            self.assertEqual(staged.data["frames"][0]["capture_id"], r_ng["capture_id"])
            isolated_xml = Path(staged.data["isolated_xml"])
            self.assertTrue(isolated_xml.is_file())
            self.assertIn(staged.data["images_dir"], isolated_xml.read_text(encoding="utf-8"))
            # Original production XML stayed byte-for-byte untouched
            self.assertEqual(src_xml.read_bytes(), orig_bytes)

            with mock.patch("vision_cli.xml_store.holder_names", return_value=["MVPlatform.exe(pid=9999)"]):
                with self.assertRaises(ConflictError):
                    buf_dom.buffer_replay(cfg, "BoardProj", pinned_only=True, execute=True, apply=True)


class CollectorAndDaemonTests(unittest.TestCase):
    def test_native_events_reuse_open_session_and_preserve_shm_on_failure(self) -> None:
        with tempfile.TemporaryDirectory() as td, mock.patch("vision_cli.native_session.NativeSession") as factory:
            collector = ConnectOnlyCollector(_make_cfg(Path(td)), CollectorConfig(project="P", snap_comp="C"))
            reader = mock.Mock()
            collector._shm_readers["ring"] = ("camera", None, reader)
            session = factory.return_value
            session.request.side_effect = [{"data": {"events": [{"major": 6}]}}, RuntimeError("offline")]
            host = {"connected": True, "base": "native://127.0.0.1:18066"}
            self.assertEqual(collector._poll_native_events(host), [{"major": 6}])
            self.assertEqual(collector._poll_native_events(host), [])
            session.open.assert_called_once()
            session.close.assert_called_once()
            reader.close.assert_not_called()
            collector.close()
            reader.close.assert_called_once()

    def test_connect_only_collector_verifies_project_and_fuses_bypass_and_webapi(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = _make_cfg(root)
            watch_dir = root / "ErrorImg"
            watch_dir.mkdir(parents=True, exist_ok=True)
            img1 = watch_dir / "ng_0042.jpg"
            img1.write_bytes(_TINY_JPEG)
            img1.with_suffix(".json").write_text(
                json.dumps({"inspection_id": "INS-42", "status": "ng", "metrics": {"pin_count": 27}}),
                encoding="utf-8",
            )

            with _StubWebApi(project_name="OtherProject", work_state="正在运行") as stub:
                spec = CollectorConfig(
                    project="TargetBoard",
                    url=stub.base_url,
                    snap_comp="检测器-3",
                    attrs=["检测器-3.是否合格", "检测器-3.得分", "检测器-3.处理帧数"],
                    status_attr="检测器-3.是否合格",
                    wait=0.8,
                    sync_comp="检测器-3",
                    watch_dirs=[str(watch_dir)],
                    min_file_age_s=0.0,
                    sample_interval_s=0.0,
                )
                collector = ConnectOnlyCollector(cfg, spec)

                # Mismatched project: skips WebApi snap cleanly, still consumes bypass folder safely
                res_mismatch = collector.run_once()
                self.assertEqual(res_mismatch["host_state"]["reason"], "project_mismatch")
                self.assertEqual(res_mismatch["host_skips"], 1)
                self.assertEqual(res_mismatch["ingested_count"], 1)

                # Correct project, but stopped: skips WebApi snap when require_running=True
                stub.project_name = "D:\\some\\TargetBoard.xml"
                stub.work_state = "已停止"
                res_stopped = collector.run_once()
                self.assertEqual(res_stopped["host_state"]["reason"], "host_not_running")
                self.assertEqual(res_stopped["ingested_count"], 0)  # bypass file also deduped!
                stub.work_state = "1"
                self.assertEqual(collector._check_host()["reason"], "host_not_running")
                stub.work_state = "2"
                self.assertTrue(collector._check_host()["connected"])

                # Matching project & running: advances counter deterministically on wait poll
                stub.work_state = "正在运行"
                stub.ok_value = "true"
                stub._counter_reads = 0
                stub.bump_after_counter_reads = 2
                res_ok = collector.run_once()
                self.assertEqual(res_ok["errors"], [])
                self.assertTrue(res_ok["host_state"]["connected"])
                self.assertEqual(res_ok["ingested_count"], 1)

                records = RingBufferStore(cfg, "TargetBoard").list_records(limit=10)["records"]
                by_mode = {r["source_mode"]: r for r in records}
                self.assertEqual(by_mode["bypass_watch"]["inspection_id"], "INS-42")
                self.assertEqual(by_mode["bypass_watch"]["sync_status"], "unknown")
                self.assertEqual(by_mode["bypass_watch"]["status"], "ng")
                self.assertIsNone(by_mode["webapi_snap"]["inspection_id"])
                self.assertEqual(by_mode["webapi_snap"]["sync_status"], "capture_window_stable")
                self.assertEqual(by_mode["webapi_snap"]["status"], "ok")
                self.assertNotEqual(by_mode["webapi_snap"]["params_hash"], "unknown")

    def test_non_atomic_native_verified_snapshot_is_not_promoted_to_exact(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = _make_cfg(root)
            collector = ConnectOnlyCollector(
                cfg,
                CollectorConfig(project="TargetBoard", snap_comp="检测器-3", sample_interval_s=0.0),
            )

            def fake_snap(*_args, **kwargs):
                target = Path(kwargs["out"])
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(_TINY_JPEG)
                return mock.Mock(data={
                    "attrs": {"是否合格": "true"},
                    "image": {"path": str(target)},
                    "fresh": True,
                    "frame_identity": {
                        "tier": "native_verified",
                        "native_id": "frame-77",
                        "atomic": False,
                        "sync_status": "capture_window_stable",
                        "after_image": {"检测器-3.处理帧数": "77"},
                    },
                })

            with mock.patch("vision_cli.domains.runtime.snap", side_effect=fake_snap):
                record = collector._sample_webapi({"connected": True, "base": "native://127.0.0.1:18066"})

            self.assertIsNotNone(record)
            self.assertEqual(record["sync_status"], "capture_window_stable")
            self.assertIsNone(record["inspection_id"])
            self.assertEqual(record["source_sequence"], 77)

    def test_collector_jobs_restore_after_daemon_restart(self) -> None:
        import os

        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td))
            watch = Path(td) / "bypass"
            watch.mkdir()
            (watch / "ok_0001.jpg").write_bytes(_TINY_JPEG)
            spec = CollectorConfig(
                project="RestoreProj", watch_dirs=[str(watch)], min_file_age_s=0.0,
                poll_interval_s=0.05, sample_interval_s=0.0,
            )
            jobs_dir = Path(cfg.state_dir) / "collector_jobs"
            jobs_dir.mkdir(parents=True, exist_ok=True)
            (jobs_dir / "restore_job.json").write_text(json.dumps({
                "job_id": "restore_job",
                "state": "running",
                "spec": spec.to_dict(),
            }), encoding="utf-8")
            (jobs_dir / "stopped_job.json").write_text(json.dumps({
                "job_id": "stopped_job",
                "state": "stopped",
                "spec": spec.to_dict(),
            }), encoding="utf-8")

            manager = CollectorManager(cfg)
            restored = manager.restore_jobs()
            self.assertEqual([row["job_id"] for row in restored], ["restore_job"])
            self.assertTrue(restored[0]["restored"])
            deadline = time.monotonic() + 3.0
            total = 0
            while time.monotonic() < deadline:
                total = RingBufferStore(cfg, "RestoreProj").summary()["total_records"]
                if total >= 1:
                    break
                time.sleep(0.05)
            self.assertGreaterEqual(total, 1)
            self.assertEqual(len(manager.list_jobs()), 1)
            manager.stop_job(None)

    def test_daemon_lock_rejects_live_owner_and_reclaims_stale(self) -> None:
        import os

        from vision_cli.errors import ConflictError

        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td))
            lock = daemon_lock_path(cfg)
            lock.parent.mkdir(parents=True, exist_ok=True)
            lock.write_text(str(os.getpid()), encoding="utf-8")
            with self.assertRaises(ConflictError):
                acquire_daemon_lock(cfg)
            lock.write_text("999999", encoding="utf-8")
            path = acquire_daemon_lock(cfg)
            self.assertTrue(path.is_file())
            self.assertEqual(path.read_text(encoding="utf-8"), str(os.getpid()))
            release_daemon_lock(path)
            self.assertFalse(path.is_file())

            server = VcliDaemonServer(cfg, port=0, write_state_file=True)
            server.start()
            try:
                second = VcliDaemonServer(cfg, port=0, write_state_file=True)
                with self.assertRaises(ConflictError):
                    second.start()
            finally:
                server.shutdown()
            self.assertFalse(daemon_lock_path(cfg).is_file())

    def test_multi_source_collector_tags_camera_ids_and_isolates_failures(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td))
            sources = [
                {"camera_id": "cam-top", "snap_comp": "检测器-1"},
                {"camera_id": "cam-bottom", "snap_comp": "检测器-2"},
            ]
            collector = ConnectOnlyCollector(
                cfg,
                CollectorConfig(project="TargetBoard", sources=sources, sample_interval_s=0.0),
            )

            def fake_snap(_cfg, comp, **kwargs):
                if comp == "检测器-2":
                    raise RuntimeFailure("camera bottom offline")
                target = Path(kwargs["out"])
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(_TINY_JPEG)
                return mock.Mock(data={
                    "attrs": {"是否合格": "true"},
                    "image": {"path": str(target)},
                    "fresh": True,
                    "frame_identity": {
                        "tier": "capture_window_stable",
                        "atomic": False,
                        "after_image": {"检测器-1.处理帧数": "3"},
                    },
                })

            with (
                mock.patch.object(collector, "_check_host", return_value={
                    "connected": True, "reason": "ok", "base": "native://127.0.0.1:18066",
                }),
                mock.patch("vision_cli.domains.runtime.snap", side_effect=fake_snap),
            ):
                report = collector.run_once()

            self.assertEqual(report["ingested_count"], 1)
            self.assertTrue(any("cam-bottom" in err for err in report["errors"]))
            records = RingBufferStore(cfg, "TargetBoard").list_records(limit=10)["records"]
            self.assertEqual([r["camera_id"] for r in records], ["cam-top"])
            self.assertEqual(records[0]["source_sequence"], 3)
            self.assertEqual(records[0]["sync_status"], "capture_window_stable")
            self.assertEqual(collector.spec.to_dict()["sources"][0]["camera_id"], "cam-top")

    def test_collector_rejects_sources_without_explicit_camera_id(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td))
            with self.assertRaises(UsageError):
                ConnectOnlyCollector(
                    cfg,
                    CollectorConfig(project="P", sources=[{"snap_comp": "检测器-1"}]),
                )
            with self.assertRaises(UsageError):
                ConnectOnlyCollector(
                    cfg,
                    CollectorConfig(project="P", sources=[
                        {"camera_id": "dup", "snap_comp": "检测器-1"},
                        {"camera_id": "dup", "snap_comp": "检测器-2"},
                    ]),
                )

    def test_daemon_native_session_endpoints_plumbing(self) -> None:
        from vision_cli.daemon import daemon_http_call

        class FakeRegistry:
            def __init__(self):
                self.calls: list[tuple] = []

            def open(self, session_id, **kwargs):
                self.calls.append(("open", session_id, kwargs))
                return {"session_id": session_id, "already_open": False, "fingerprint": "fp"}

            def request(self, session_id, op, args, *, timeout=None):
                self.calls.append(("request", session_id, op, args, timeout))
                return {"id": 1, "ok": True, "operation": op, "data": {"op": op}}

            def close(self, session_id):
                return {"session_id": session_id, "closed": True}

            def status(self):
                return [{"session_id": "bench"}]

        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td))
            server = VcliDaemonServer(cfg, port=0, write_state_file=True)
            fake = FakeRegistry()
            server.native_sessions = fake
            server.start()
            try:
                opened = daemon_http_call(cfg, "/v1/native/open", method="POST",
                                          payload={"session_id": "bench", "local": True})
                self.assertTrue(opened["ok"])
                requested = daemon_http_call(cfg, "/v1/native/request", method="POST",
                                             payload={"session_id": "bench", "op": "tree", "args": {}, "timeout": 3})
                self.assertTrue(requested["response"]["ok"])
                status = daemon_http_call(cfg, "/v1/native/status")
                self.assertEqual(status["sessions"][0]["session_id"], "bench")
                closed = daemon_http_call(cfg, "/v1/native/close", method="POST",
                                          payload={"session_id": "bench"})
                self.assertTrue(closed["closed"])
                self.assertEqual(fake.calls[0][0], "open")
                self.assertEqual(fake.calls[1][2], "tree")
            finally:
                server.shutdown()

    def test_inprocess_daemon_rpc_and_background_collector(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = _make_cfg(root)
            watch_dir = root / "bypass"
            watch_dir.mkdir(parents=True, exist_ok=True)
            (watch_dir / "pass_001.jpg").write_bytes(_TINY_JPEG)

            server = VcliDaemonServer(cfg, port=0, write_state_file=True)
            info = server.start()
            try:
                self.assertGreater(info["port"], 0)
                started = daemon_dom.collect_start(
                    cfg,
                    project="LiveProj",
                    watch_dirs=[str(watch_dir)],
                    min_file_age=0.0,
                    poll_interval=0.1,
                    auto_daemon=False,
                )
                self.assertEqual(started.data["job"]["buffer"]["total_records"], 1)

                # Add another file asynchronously -> background worker picks it up
                (watch_dir / "fail_002.jpg").write_bytes(_TINY_JPEG)
                deadline = time.monotonic() + 3.0
                count = 0
                while time.monotonic() < deadline:
                    st = daemon_dom.collect_status(cfg)
                    count = st.data["jobs"][0]["buffer"]["total_records"]
                    if count >= 2:
                        break
                    time.sleep(0.08)
                self.assertEqual(count, 2)

                # Invoke CLI via --via-daemon
                buf_out = io.StringIO()
                with mock.patch("sys.stdout", buf_out):
                    rc = cli.main(["--state-dir", str(cfg.state_dir), "--via-daemon", "--json", "buffer", "list", "LiveProj"])
                self.assertEqual(rc, 0)
                payload = json.loads(buf_out.getvalue())
                self.assertTrue(payload["ok"])
                self.assertEqual(payload["operation"], "buffer.list")
                self.assertEqual(payload["data"]["total_records"], 2)
                self.assertEqual(payload["data"]["ng_count"], 1)

                st_cmd = daemon_dom.daemon_status(cfg)
                self.assertGreaterEqual(st_cmd.data["rpc_count"], 1)

                stopped = daemon_dom.collect_stop(cfg)
                self.assertEqual(stopped.data["stopped_count"], 1)
            finally:
                server.shutdown()
                self.assertIsNone(connect_running_daemon(cfg, timeout=0.3))

    def test_real_subprocess_daemon_start_exec_stop(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td))
            started = start_daemon_background(cfg, port=0, timeout=10.0)
            try:
                self.assertFalse(started["already_running"])
                self.assertGreater(started["port"], 0)
                # Idempotent start returns already_running=True
                second = start_daemon_background(cfg, timeout=5.0)
                self.assertTrue(second["already_running"])
                self.assertEqual(second["pid"], started["pid"])

                # Run command over --via-daemon against the real daemon subprocess
                buf_out = io.StringIO()
                with mock.patch("sys.stdout", buf_out):
                    rc = cli.main(["--state-dir", str(cfg.state_dir), "--via-daemon", "--json", "buffer", "projects"])
                self.assertEqual(rc, 0)
                payload = json.loads(buf_out.getvalue())
                self.assertTrue(payload["ok"])
                self.assertEqual(payload["data"]["count"], 0)
            finally:
                stop_res = stop_daemon_background(cfg, timeout=6.0)
                self.assertTrue(stop_res["was_running"])
                self.assertTrue(stop_res["stopped"])
                self.assertIsNone(connect_running_daemon(cfg, timeout=0.3))


if __name__ == "__main__":
    unittest.main()
