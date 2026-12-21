from __future__ import annotations

import datetime as dt
import os
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from vision_cli import edge_monitor as em
from vision_cli import host_client as hc
from vision_cli import native_client as nc
from vision_cli import retention
from vision_cli import win_ui
from vision_cli.config import RuntimeConfig
from vision_cli.domains import host as host_dom
from vision_cli.errors import RuntimeFailure


def _cfg(root: Path) -> RuntimeConfig:
    return RuntimeConfig.load(bin_dir=root / "bin", project_dir=root / "bin" / "Project", state_dir=root / "state")


class WebApiPortTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.cfg = _cfg(self.root)
        self.cfg.bin_dir.mkdir(parents=True, exist_ok=True)
        self.exe = self.cfg.bin_dir / "MVPlatform.exe"
        self.exe.write_bytes(b"MZ")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_port_80_webapi_is_discovered_and_used(self) -> None:
        calls = []

        def post(url, payload, **kwargs):
            calls.append(url)
            if "get-components-list" in url:
                return 200, {"compNames": ["组件管理器"]}
            return 200, {
                "attrNames": [em.PROJECT, em.STATE],
                "attrVals": ["Demo", "正在运行"],
            }

        with (
            mock.patch.object(hc, "listening_ports_for_exe", return_value=[80]),
            mock.patch.object(nc, "native_bridge_compatibility", return_value={"compatible": False}),
            mock.patch.object(hc, "post_json", side_effect=post),
        ):
            base = hc.edge_base(self.exe, self.cfg)
        self.assertEqual(base, "http://127.0.0.1:80/mvp/")
        self.assertTrue(any(":80/mvp/" in url for url in calls))

    def test_edge_base_error_reports_ports_and_last_http_error(self) -> None:
        with (
            mock.patch.object(hc, "listening_ports_for_exe", return_value=[80]),
            mock.patch.object(nc, "native_bridge_compatibility", return_value={"compatible": False}),
            mock.patch.object(hc, "post_json", side_effect=RuntimeFailure("连接超时")),
        ):
            with self.assertRaises(RuntimeFailure) as ctx:
                hc.edge_base(self.exe, self.cfg)
        self.assertIn("ports=[80]", str(ctx.exception))
        self.assertIn("连接超时", str(ctx.exception))


class HostLogFilterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.cfg = _cfg(self.root)
        self.cfg.log_dir.mkdir(parents=True, exist_ok=True)
        self.today = dt.datetime.now().strftime("%Y%m%d")
        self.log = self.cfg.log_dir / f"{self.today}.log"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_routine_webapi_requests_filtered_by_default(self) -> None:
        self.log.write_bytes(
            (
                "* 00-10-00-001   成功加载动态链接库文件:PowerCV.dll\n"
                "* 00-10-01-100   mvp/get-attributes\n"
                "* 00-10-01-101   mvp/get-attributes\n"
                "* 00-10-01-102   mvp/get-components-list\n"
                "! 00-10-02-200   有客户端退出!当前客户数:0\n"
                "! 00-10-03-000   WebApi_GetAttrVal:不能找到属性\n"
            ).encode("gbk")
        )
        raw = win_ui.read_logs(self.cfg, tail=50)
        self.assertEqual(len(raw["lines"]), 6)
        quiet = win_ui.read_logs(self.cfg, tail=50, exclude_noise=True)
        self.assertEqual(quiet["filtered_request_noise_count"], 3)
        self.assertEqual(quiet["filtered_error_noise_count"], 1)
        self.assertEqual(quiet["filtered_noise_count"], 4)
        self.assertFalse(any("mvp/get-" in ln for ln in quiet["lines"]))
        self.assertTrue(any("WebApi_GetAttrVal" in ln for ln in quiet["lines"]))
        via_domain = host_dom.host_logs(self.cfg, tail=50)
        self.assertEqual(via_domain.data["filtered_noise_count"], 4)
        self.assertFalse(any("mvp/get-" in ln for ln in via_domain.data["lines"]))
        with_noise = host_dom.host_logs(self.cfg, tail=50, include_noise=True)
        self.assertTrue(any("mvp/get-attributes" in ln for ln in with_noise.data["lines"]))

    def test_read_logs_reads_only_bounded_tail_bytes(self) -> None:
        old = "* 00-00-00-000   OLD_MARKER\n"
        recent = "".join(f"* 00-00-01-{i:03d}   recent line {i}\n" for i in range(200))
        self.log.write_bytes((old + recent).encode("gbk"))
        with mock.patch.object(win_ui, "MAX_LOG_TAIL_BYTES", 300):
            data = win_ui.read_logs(self.cfg, tail=50)
        self.assertTrue(data["truncated_tail"])
        self.assertFalse(any("OLD_MARKER" in ln for ln in data["lines"]))
        self.assertTrue(data["lines"] and "recent line" in data["lines"][-1])
        self.assertLess(data["total_lines"], 201)


class RetentionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.cfg = _cfg(self.root)
        self.cfg.log_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_prune_logs_by_age_and_size_keeps_today(self) -> None:
        now = dt.datetime(2026, 12, 21, 12, 0, 0)
        for name, size in [("20261101.log", 50), ("20261219.log", 50), ("20261220.log", 50), ("20261221.log", 50)]:
            (self.cfg.log_dir / name).write_bytes(b"x" * size)
        preview = retention.prune_logs(self.cfg.log_dir, keep_days=2, max_bytes=1024, apply=False, now=now)
        self.assertEqual(sorted(preview["removed"]), ["20261101.log"])
        (self.cfg.log_dir / "20261101.log").write_bytes(b"x" * 50)
        size_pruned = retention.prune_logs(self.cfg.log_dir, keep_days=30, max_bytes=70, apply=True, now=now)
        self.assertEqual(sorted(size_pruned["removed"]), ["20261101.log", "20261219.log", "20261220.log"])
        self.assertTrue((self.cfg.log_dir / "20261221.log").exists())

    def test_run_retention_cleans_releases_logs_and_samples(self) -> None:
        edge_root = self.root
        (edge_root / "current.txt").write_text("v2", encoding="utf-8")
        releases = edge_root / "releases"
        for name, mtime in [("v1", 100), ("v3", 300), ("v2", 200)]:
            path = releases / name
            path.mkdir(parents=True)
            (path / "file.bin").write_bytes(b"x")
            os.utime(path, (mtime, mtime))
        old_log = self.cfg.log_dir / "20200101.log"
        old_log.write_text("old", encoding="gbk")
        db_dir = self.cfg.state_dir / "edge_monitor" / "projecthash"
        db_dir.mkdir(parents=True)
        db = sqlite3.connect(db_dir / "samples.db")
        db.execute("CREATE TABLE samples(id INTEGER PRIMARY KEY AUTOINCREMENT, body TEXT NOT NULL)")
        db.executemany("INSERT INTO samples(body) VALUES(?)", [(str(i),) for i in range(10)])
        db.commit()
        db.close()

        result = retention.run_retention(
            self.cfg,
            apply=True,
            edge_root=edge_root,
            options={"log_keep_days": 1, "log_max_bytes": 1024 * 1024, "releases_keep": 2, "samples_max_rows": 4},
        )
        self.assertFalse(old_log.exists())
        self.assertEqual(sorted(result["releases"]["removed"]), ["v1"])
        self.assertTrue((releases / "v2").exists() and (releases / "v3").exists())
        self.assertEqual(result["samples"]["rows_pruned"], 6)
        conn = sqlite3.connect(db_dir / "samples.db")
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM samples").fetchone()[0], 4)
        finally:
            conn.close()


class MonitorAlarmTests(unittest.TestCase):
    def test_sampler_marks_values_outside_low_high(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = RuntimeConfig.load(state_dir=tmp, bin_dir=tmp, project_dir=tmp)
            source = {
                "id": "A", "name": "Camera", "mode": "poll", "target": "", "interval": 10,
                "metrics": [
                    {"id": "X", "key": "Tool.X", "unit": "ms", "low": 1, "high": 5},
                    {"id": "Y", "key": "Tool.Y", "unit": "mm", "low": None, "high": 10},
                ],
            }
            sampler = em.Sampler(cfg, "Demo", source)
            good = sampler.row({"Tool.X": "3", "Tool.Y": "10"})
            self.assertNotIn("alarm", good)
            bad = sampler.row({"Tool.X": "0.5", "Tool.Y": "12"})
            self.assertTrue(bad["alarm"])
            self.assertEqual(bad["alarms"], {"X": "low", "Y": "high"})

    def test_alarm_capture_config_validates_key_and_cooldown(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = RuntimeConfig.load(state_dir=tmp, bin_dir=tmp, project_dir=tmp)
            source = {
                "id": "A", "name": "Camera", "mode": "poll", "target": "", "interval": 10,
                "alarm_capture_key": "Tool.输出图像", "alarm_capture_cooldown_ms": 500,
                "metrics": [{"id": "X", "key": "Tool.X", "unit": "ms", "low": 1, "high": 5}],
            }
            config = {"sources": [source], "groups": [{"id": "g", "name": "g", "overlay": False, "refs": ["X"]}]}
            em.save_config(cfg, "Demo", config)
            bad = {**source, "alarm_capture_key": "badkey"}
            with self.assertRaisesRegex(ValueError, "组件.属性"):
                em.save_config(cfg, "Demo", {**config, "sources": [bad]})
            bad2 = {**source, "alarm_capture_cooldown_ms": 10}
            with self.assertRaisesRegex(ValueError, "冷却"):
                em.save_config(cfg, "Demo", {**config, "sources": [bad2]})

    def test_poll_alarm_async_capture_attaches_image_to_row(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = RuntimeConfig.load(state_dir=tmp, bin_dir=tmp, project_dir=tmp)
            source = {
                "id": "A", "name": "Camera", "mode": "poll", "target": "", "interval": 10,
                "alarm_capture_key": "Tool.输出图像", "alarm_capture_cooldown_ms": 100,
                "metrics": [{"id": "X", "key": "Tool.X", "unit": "ms", "low": 1, "high": 5}],
            }
            config = {"sources": [source], "groups": [{"id": "g", "name": "g", "overlay": False, "refs": ["X"]}]}
            em.save_config(cfg, "Demo", config)

            def fake_poll(sampler, stop):
                time.sleep(0.02)
                return [sampler.row({"Tool.X": "9"})]

            service = em.MonitorService(cfg)
            self.addCleanup(service.shutdown)
            with (
                mock.patch.object(em.Sampler, "poll", fake_poll),
                mock.patch.object(em, "monitor_base", return_value="http://127.0.0.1:80/mvp/"),
                mock.patch.object(em.hc, "get_image", return_value=SimpleNamespace(raw_bytes=b"jpgdata")),
            ):
                service.control("start", "Demo")
                rows = []
                for _ in range(100):
                    rows = em.read_rows(cfg, "Demo")["rows"]
                    if rows and rows[0].get("image"):
                        path = Path(rows[0]["image"])
                        if path.is_file():
                            break
                    time.sleep(0.03)
                service.control("stop", "Demo")
            self.assertTrue(rows)
            row = rows[0]
            self.assertTrue(row["alarm"])
            self.assertTrue(row["capture"])
            image_path = Path(row["image"])
            self.assertTrue(image_path.is_file())
            self.assertEqual(image_path.read_bytes(), b"jpgdata")
            self.assertIn("captures", image_path.parts)


if __name__ == "__main__":
    unittest.main()
