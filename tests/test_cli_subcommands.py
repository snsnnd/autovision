"""End-to-end subprocess tests covering every offline and stubbed CLI subcommand."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from PIL import Image

HARNESS_ROOT = Path(__file__).resolve().parents[1]
if str(HARNESS_ROOT) not in sys.path:
    sys.path.insert(0, str(HARNESS_ROOT))

from vision_cli import xml_store as xs  # noqa: E402
from vision_cli.config import RuntimeConfig  # noqa: E402

from test_cli_contracts import _StubState, _start_stub_server  # noqa: E402


def _run_cli(*args: str, bin_dir: Path, project_dir: Path, state_dir: Path) -> tuple[int, dict]:
    cmd = [
        sys.executable,
        "-m",
        "vision_cli",
        *args,
        "--bin-dir",
        str(bin_dir),
        "--project-dir",
        str(project_dir),
        "--state-dir",
        str(state_dir),
        "--json",
    ]
    proc = subprocess.run(cmd, cwd=str(HARNESS_ROOT), capture_output=True, text=True)
    payload = json.loads(proc.stdout)
    return proc.returncode, payload


class AllCliSubcommandsTests(unittest.TestCase):
    def test_offline_cli_subcommands_end_to_end(self) -> None:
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

            kw = {"bin_dir": real_cfg.bin_dir, "project_dir": proj_dir, "state_dir": state_dir}

            # 1. doctor & catalog
            rc, data = _run_cli("doctor", **kw)
            self.assertEqual(rc, 0)
            self.assertTrue(data["data"]["ok"])

            rc, data = _run_cli("catalog", "list", **kw)
            self.assertEqual(rc, 0)
            self.assertGreater(data["data"]["count"], 0)

            rc, data = _run_cli("catalog", "show", "图像检测器", **kw)
            self.assertEqual(rc, 0)
            self.assertEqual(data["data"]["name"], "图像检测器")

            # 2. project new / list / info / validate / resources
            rc, data = _run_cli("project", "new", "demo", "--apply", **kw)
            self.assertEqual(rc, 0, data)

            rc, data = _run_cli("project", "list", **kw)
            self.assertEqual(rc, 0)
            names = [p["name"] for p in data["data"]["projects"]]
            self.assertIn("demo", names)

            rc, data = _run_cli("project", "info", "demo", **kw)
            self.assertEqual(rc, 0)

            # 3. comp add / list / info / move / get / set / link / del
            rc, data = _run_cli("comp", "add", "demo", "虚拟相机设备", "--from-project", "donor", "--apply", **kw)
            self.assertEqual(rc, 0, data)
            cam = data["data"]["added"]

            rc, data = _run_cli("comp", "add", "demo", "图像检测器", "--from-project", "donor", "--apply", **kw)
            self.assertEqual(rc, 0, data)
            det = data["data"]["added"]

            rc, data = _run_cli("comp", "list", "demo", **kw)
            self.assertEqual(rc, 0)
            self.assertIn(cam, [c["name"] for c in data["data"]["components"]])

            rc, data = _run_cli("comp", "info", "demo", cam, **kw)
            self.assertEqual(rc, 0)

            rc, data = _run_cli("comp", "move", "demo", cam, "--x", "20", "--y", "160", "--w", "130", "--h", "300", "--apply", **kw)
            self.assertEqual(rc, 0, data)

            rc, data = _run_cli("comp", "set", "demo", f"{cam}.图像文件夹路径={img_dir}", "--apply", **kw)
            self.assertEqual(rc, 0, data)

            rc, data = _run_cli("comp", "get", "demo", f"{cam}.图像文件夹路径", **kw)
            self.assertEqual(rc, 0)
            self.assertEqual(data["data"]["value"], str(img_dir))

            rc, data = _run_cli("comp", "link", "demo", f"{det}.用户注释", f"{cam}.用户注释", "--apply", **kw)
            self.assertEqual(rc, 0, data)
            rc, data = _run_cli("comp", "link", "demo", f"{det}.用户注释", "--clear", "--apply", **kw)
            self.assertEqual(rc, 0, data)

            # 4. tool add / list / info / set (--select/--all) / move / del
            rc, data = _run_cli("tool", "add", "demo", det, "颜色统计工具", "--from-project", "donor", "--apply", **kw)
            self.assertEqual(rc, 0, data)
            t1 = data["data"]["added"]

            rc, data = _run_cli("tool", "add", "demo", det, "颜色统计工具", "--from-project", "donor", "--apply", **kw)
            self.assertEqual(rc, 0, data)
            t2 = data["data"]["added"]

            rc, data = _run_cli("tool", "list", "demo", det, **kw)
            self.assertEqual(rc, 0)
            self.assertEqual(data["data"]["detectors"][0]["tools"], [t1, t2])

            rc, data = _run_cli("tool", "info", "demo", t1, **kw)
            self.assertEqual(rc, 0)

            rc, data = _run_cli("tool", "move", "demo", det, t2, "first", "--apply", **kw)
            self.assertEqual(rc, 0, data)
            self.assertEqual(data["data"]["position"], 1)

            rc, data = _run_cli("tool", "set", "demo", "区域位置=(5,5),(25,25)", "--all", "--apply", **kw)
            self.assertEqual(rc, 0, data)

            rc, data = _run_cli("tool", "del", "demo", det, t2, "--purge", "--apply", **kw)
            self.assertEqual(rc, 0, data)

            # 5. route set / list / check / clear
            rc, data = _run_cli(
                "route", "set", "demo", f"{cam}:图像发送槽", f"{det}:图像接收槽",
                "--line", "--type", "1", "--points", "2,(124,220),(200,220),",
                "--from-project", "donor", "--apply", **kw
            )
            self.assertEqual(rc, 0, data)

            rc, data = _run_cli("route", "list", "demo", **kw)
            self.assertEqual(rc, 0)
            self.assertEqual(len(data["data"]["routes"]), 1)

            rc, data = _run_cli("route", "check", "demo", **kw)
            self.assertEqual(rc, 0, data)

            rc, data = _run_cli("project", "resources", "demo", **kw)
            self.assertEqual(rc, 0, data)

            rc, data = _run_cli("project", "diff", "demo", "demo", **kw)
            self.assertEqual(rc, 0)
            self.assertTrue(data["data"]["equal"])

            rc, data = _run_cli("route", "clear", "demo", f"{cam}:图像发送槽", "--apply", **kw)
            self.assertEqual(rc, 0, data)

            rc, data = _run_cli("comp", "del", "demo", det, "--apply", **kw)
            self.assertEqual(rc, 0, data)

            # 6. host status / logs / cfg get & set (preview)
            rc, data = _run_cli("host", "status", **kw)
            self.assertEqual(rc, 0)

            rc, data = _run_cli("host", "logs", "--tail", "10", **kw)
            self.assertEqual(rc, 0)

            rc, data = _run_cli("host", "cfg", "get", **kw)
            self.assertEqual(rc, 0)

            rc, data = _run_cli("host", "cfg", "set", "StartProject=", **kw)  # preview only
            self.assertEqual(rc, 0)
            self.assertFalse(data["data"]["applied"])

    def test_online_cli_subcommands_via_stub(self) -> None:
        real_cfg = RuntimeConfig.load()
        state = _StubState()
        server = _start_stub_server(state)
        try:
            url = f"http://127.0.0.1:{server.server_port}/mvp/"
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                kw = {"bin_dir": real_cfg.bin_dir, "project_dir": root / "p", "state_dir": root / "s"}

                rc, data = _run_cli("attr", "list", "--url", url, **kw)
                self.assertEqual(rc, 0)
                self.assertEqual(data["data"]["count"], 3)

                rc, data = _run_cli("attr", "info", "颜色统计工具-5", "--url", url, **kw)
                self.assertEqual(rc, 0)

                rc, data = _run_cli("attr", "get", "颜色统计工具-5.实际均值", "--url", url, **kw)
                self.assertEqual(rc, 0)
                self.assertEqual(data["data"]["values"]["颜色统计工具-5.实际均值"], "180;")

                rc, data = _run_cli("attr", "set", "颜色统计工具-5.区域位置=(1,1),(20,20)", "--strict", "--url", url, **kw)
                self.assertEqual(rc, 0)

                out_jpg = root / "snap.jpg"
                rc, data = _run_cli("snap", "颜色统计工具-5", "--attrs", "实际均值", "--out", str(out_jpg), "--url", url, **kw)
                self.assertEqual(rc, 0, data)
                self.assertTrue(out_jpg.is_file())
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
