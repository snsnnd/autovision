import json
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import MagicMock, patch

from vision_cli import edge_monitor as em
from vision_cli import host_client as hc
from vision_cli.config import RuntimeConfig


class EdgeMonitorTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cfg = RuntimeConfig.load(state_dir=tmp.name, bin_dir=tmp.name, project_dir=tmp.name)
        self.source = {"id": "A", "name": "Camera", "mode": "buffer", "target": "one",
                       "interval": 50, "metrics": [{"id": k, "key": "Tool." + k, "unit": "mm"} for k in "XY"]}
        self.config = {"sources": [self.source], "groups": [
            {"name": "尺寸", "id": "g1", "overlay": True, "refs": ["X", "Y"]},
            {"name": "定位", "id": "g2", "overlay": False, "refs": ["X"]}]}

    def test_daemon_resume_reads_new_frames_once_across_groups(self):
        em.save_config(self.cfg, "Demo", self.config)
        buffer = em.RingBufferStore(self.cfg, "Demo")
        buffer.ingest(camera_id="other", metrics={"Tool.X": 999})
        for i in [1, 3]:
            buffer.ingest(camera_id="one", source_sequence=i, metrics={"Tool.X": str(i), "Tool.Y": "NaN"})
        def wait(count):
            for _ in range(100):
                rows = em.read_rows(self.cfg, "Demo")["rows"]
                if len(rows) >= count:
                    return rows
                time.sleep(.03)
            self.fail("sampling timed out")
        service = em.MonitorService(self.cfg)
        self.addCleanup(service.shutdown)
        service.control("start", "Demo")
        with self.assertRaises(ValueError):
            service.control("start", "Demo")
        rows = wait(2)
        self.assertEqual(rows[1]["gap"], 1)
        self.assertEqual(rows[1]["values"], {"X": 3, "Y": None})
        service.shutdown()
        buffer.ingest(camera_id="one", source_sequence=4, metrics={"Tool.X": 4})
        service.restore()
        wait(3)
        service.control("stop", "Demo")
        self.assertEqual([r["counter"] for r in em.read_rows(self.cfg, "Demo", after=1)["rows"]], ["3", "4"])
        self.assertEqual(len(em.read_rows(self.cfg, "Demo", before=2)["rows"]), 1)
        self.assertFalse(em.read_rows(self.cfg, "Other")["rows"])
        service.restore()
        self.assertFalse(service.status()["running"])

    def test_counter_sampling_never_falls_back_to_unrelated_project(self):
        self.source.update(mode="counter", target="Cam.Count")
        sampler = em.Sampler(self.cfg, "Demo", self.source)
        values = {em.PROJECT: "Demo", em.STATE: "正在运行", "Cam.Count": "2", "Tool.X": "0"}
        with patch.object(em, "monitor_base", return_value="test"), \
                patch.object(em.hc, "get_attributes_partial", return_value={"values": values}):
            self.assertEqual(sampler.poll()[0]["values"]["X"], 0)
            self.assertEqual(sampler.poll(), [])
            values["Cam.Count"] = "1"
            self.assertTrue(sampler.poll()[0]["reset"])
            values[em.PROJECT] = "Other"
            with self.assertRaisesRegex(ValueError, "不匹配"):
                sampler.poll()

    def test_overlay_rejects_mixed_units(self):
        self.source["metrics"][1]["unit"] = "ms"
        with self.assertRaisesRegex(ValueError, "单位"):
            em.save_config(self.cfg, "Demo", self.config)
        self.assertFalse(em.load_config(self.cfg, "Demo")["sources"])

    def test_interval_allows_1ms_and_rejects_below_range(self):
        self.source["interval"] = 1
        em.save_config(self.cfg, "Demo", self.config)
        self.assertEqual(em.load_config(self.cfg, "Demo")["sources"][0]["interval"], 1)
        for bad in (0, 0.5, -1, True, 60001):
            self.source["interval"] = bad
            with self.subTest(interval=bad), self.assertRaisesRegex(ValueError, "1–60000"):
                em.save_config(self.cfg, "Demo", self.config)

    def test_native_poll_reuses_one_resident_session_and_closes(self):
        self.source.update(mode="poll", target="")
        fake = type("FakeSession", (), {
            "opened": 0,
            "calls": [],
            "closed": False,
            "open": lambda self: setattr(self, "opened", self.opened + 1) or {},
            "close": lambda self: setattr(self, "closed", True),
        })()
        values = {
            em.PROJECT: "Demo",
            em.STATE: "正在运行",
            "Tool.X": "1",
            "Tool.Y": "2",
        }

        def request(op, **kwargs):
            fake.calls.append((op, kwargs))
            return {"data": {"values": {k: values.get(k) for k in kwargs.get("keys", [])}}}

        fake.request = request
        with patch.object(em, "monitor_base", return_value="native://127.0.0.1:18066"), \
                patch("vision_cli.native_session.NativeSession", return_value=fake) as factory:
            sampler = em.Sampler(self.cfg, "Demo", self.source)
            self.assertEqual(sampler.poll()[0]["values"], {"X": 1.0, "Y": 2.0})
            self.assertEqual(sampler.poll()[0]["values"], {"X": 1.0, "Y": 2.0})
            self.assertEqual(factory.call_count, 1)
            self.assertEqual(fake.opened, 1)
            self.assertEqual(len(fake.calls), 2)
            sampler.close()
            self.assertTrue(fake.closed)

    def test_fast_poll_validates_batch_and_releases_all_connections(self):
        self.source.update(mode="poll", interval=1)
        self.source["metrics"].append({"id": "Z", "key": "Tool.Z", "unit": "mm"})
        values = {em.PROJECT: "Demo", em.STATE: "2", "Tool.X": "1", "Tool.Y": "2", "Tool.Z": "3"}
        barrier = threading.Barrier(3, timeout=2)
        sessions = []

        class Session:
            def __init__(self, *args, **kwargs):
                sessions.append(self)
                self.closed = False

            def open(self):
                return {}

            def request(self, op, keys, timeout):
                if em.PROJECT not in keys:
                    barrier.wait()
                return {"data": {"values": {k: values[k] for k in keys}}}

            def close(self):
                self.closed = True

        sampler = em.Sampler(self.cfg, "Demo", self.source)
        sampler.parallel_reads = True
        sampler.base = "native://127.0.0.1:18066"
        try:
            with patch("vision_cli.native_session.NativeSession", Session):
                self.assertEqual(sampler.poll()[0]["values"], {"X": 1.0, "Y": 2.0, "Z": 3.0})
                values[em.PROJECT] = "Other"
                with self.assertRaisesRegex(ValueError, "不匹配"):
                    sampler.poll()
                values.update({em.PROJECT: "Demo", em.STATE: "1"})
                with self.assertRaisesRegex(ValueError, "等待宿主运行"):
                    sampler.poll()
        finally:
            sampler.close()
        self.assertEqual(len(sessions), 3)
        self.assertTrue(all(s.closed for s in sessions))

    def test_connection_limit_falls_back_once_without_mixing_results(self):
        self.source.update(mode="poll", interval=1)
        self.source["metrics"].append({"id": "Z", "key": "Tool.Z", "unit": "mm"})
        sampler = em.Sampler(self.cfg, "Demo", self.source)
        self.addCleanup(sampler.close)
        sampler.parallel_reads = True
        sampler.base = "native://127.0.0.1:18066"
        values = {em.PROJECT: "Demo", em.STATE: "2", "Tool.X": "3", "Tool.Y": "4", "Tool.Z": "5"}
        with patch("vision_cli.native_session.NativeSession") as factory:
            first, extra, rejected, serial = [MagicMock() for _ in range(4)]
            rejected.open.side_effect = OSError("connection limit")
            first.request.return_value = {"data": {"values": values}}
            serial.request.return_value = {"data": {"values": values}}
            factory.side_effect = [first, extra, rejected, serial]
            with self.assertRaisesRegex(OSError, "connection limit"):
                sampler.poll()
            for _ in range(2):
                self.assertEqual(sampler.poll()[0]["values"], {"X": 3, "Y": 4, "Z": 5})
            self.assertEqual(factory.call_count, 4)
            first.close.assert_called_once()
            extra.close.assert_called_once()

    def test_batch_rechecks_after_samples_and_discards_on_switch_or_disconnect(self):
        self.source.update(mode="poll", interval=1)
        sampler = em.Sampler(self.cfg, "Demo", self.source)
        sampler.base = "native://127.0.0.1:18066"
        guard = {em.PROJECT: "Demo", em.STATE: "2"}
        other = {em.PROJECT: "Other", em.STATE: "2"}
        stopped = {em.PROJECT: "Demo", em.STATE: "1"}
        sample = {"Tool.X": "7", "Tool.Y": "8"}
        for failure in (other, stopped, OSError("disconnected")):
            with self.subTest(failure=failure), patch.object(em, "POLL_BATCH_ROWS", 3), \
                    patch.object(em, "POLL_BATCH_SECONDS", 1), \
                    patch.object(sampler, "_native_values", side_effect=[
                        guard, sample, sample, sample, failure, other,
                    ]) as read:
                with self.assertRaises((ValueError, OSError)):
                    sampler.poll()
                self.assertEqual([c.args[0] for c in read.call_args_list],
                                 [[em.PROJECT, em.STATE], *[sampler.keys] * 3, [em.PROJECT, em.STATE]])
                with self.assertRaisesRegex(ValueError, "不匹配"):
                    sampler.poll()
                self.assertEqual(read.call_args.args[0], [em.PROJECT, em.STATE])

    def test_batch_flushes_verified_tail_when_stop_requested(self):
        self.source.update(mode="poll", interval=1)
        sampler = em.Sampler(self.cfg, "Demo", self.source)
        sampler.base = "native://127.0.0.1:18066"
        stop = threading.Event()
        def read(keys):
            if em.PROJECT in keys:
                return {em.PROJECT: "Demo", em.STATE: "2"}
            stop.set()
            return {"Tool.X": "0", "Tool.Y": "3"}
        with patch.object(sampler, "_native_values", side_effect=read) as calls:
            rows = sampler.poll(stop)
            self.assertEqual(calls.call_count, 3)
            self.assertEqual([r["values"] for r in rows], [{"X": 0, "Y": 3}])

    def test_webapi_first_and_foreign_native_listener(self):
        with patch.object(em, "running_host_exe", return_value=self.cfg.exe_path), \
                patch.object(em.hc, "listening_ports_for_exe", return_value=[18066, 8091]), \
                patch.object(em.hc, "get_attributes", return_value={em.PROJECT:"Demo", em.STATE:"2"}), \
                patch.object(em.hc, "discover_base", return_value="http://127.0.0.1:8091/mvp/") as discover:
            self.assertIn("8091", em.monitor_base(self.cfg))
            self.assertEqual(discover.call_args.kwargs["route"].transport.value, "http")
            discover.return_value = "native://127.0.0.1:18066"
            with patch.object(em.hc, "listening_ports_for_exe", return_value=[8091]):
                with self.assertRaisesRegex(em.RuntimeFailure, "18066"):
                    em.monitor_base(self.cfg, "native")

    def test_native_burst_preserves_capture_time_and_rechecks_identity(self):
        self.source.update(mode="poll", interval=1, metrics=self.source["metrics"][:1])
        sampler = em.Sampler(self.cfg, "Demo", self.source)
        self.addCleanup(sampler.close)
        sampler.base = "native://127.0.0.1:18066"
        valid = {"data": {"values": {em.PROJECT: "Demo", em.STATE: "2"}}}
        batch = {"data": {"samples": [[1000000, "7"], [1001050, "8"]]}}
        with patch("vision_cli.native_session.NativeSession") as factory:
            worker = factory.return_value
            worker.open.return_value = {"data": {"capabilities": {"sample_burst": True}}}
            worker.request.side_effect = [valid, batch, valid]
            rows = sampler.poll()
            self.assertEqual([(r["ts"], r["values"]["X"]) for r in rows], [(1., 7.), (1.00105, 8.)])
            sampler._verified_at = None
            worker.request.side_effect = [valid, batch, {"data": {"values": {em.PROJECT: "Other"}}}]
            with self.assertRaisesRegex(ValueError, "不匹配"):
                sampler.poll()

    def test_http_keepalive_reuses_connection_for_repeated_reads(self):
        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            connections = 0

            def setup(self) -> None:
                super().setup()
                Handler.connections += 1

            def log_message(self, *args) -> None:
                return

            def do_POST(self) -> None:
                size = int(self.headers.get("Content-Length", "0"))
                payload = json.loads(self.rfile.read(size))
                names = payload.get("attrNames", [])
                raw = json.dumps({"attrNames": names, "attrVals": ["1" for _ in names]}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            base = f"http://127.0.0.1:{server.server_address[1]}/mvp/"
            self.assertEqual(hc.get_attributes(base, ["A.x"], keepalive=True), {"A.x": "1"})
            self.assertEqual(hc.get_attributes(base, ["A.x"], keepalive=True), {"A.x": "1"})
            self.assertEqual(Handler.connections, 1)
        finally:
            hc._close_keepalive()
            server.shutdown()
            server.server_close()
