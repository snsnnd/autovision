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
    proc = subprocess.run(cmd, cwd=str(HARNESS_ROOT), capture_output=True, text=True, encoding="utf-8", errors="replace")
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

            before = (proj_dir / "demo.xml").read_bytes()
            rc, data = _run_cli("comp", "link", "demo", f"{det}.用户注释", f"{cam}.用户注释", "--apply", **kw)
            self.assertEqual(rc, 4, data)
            self.assertIn("LinkAttr", data["error"])
            self.assertEqual((proj_dir / "demo.xml").read_bytes(), before)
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

            # 7. host state & project backup / rename / restore / delete (including companion script dir) + global flags before subcommand
            rc_pre, pre_list = _run_cli("host", "status", **kw)  # sanity helper check
            self.assertEqual(rc_pre, 0)
            pre_cmd = [
                sys.executable, "-m", "vision_cli",
                "--json", "--bin-dir", str(kw["bin_dir"]), "--project-dir", str(kw["project_dir"]), "--state-dir", str(kw["state_dir"]),
                "project", "list",
            ]
            pre_proc = subprocess.run(pre_cmd, cwd=str(HARNESS_ROOT), capture_output=True, text=True, encoding="utf-8", errors="replace")
            self.assertEqual(pre_proc.returncode, 0, pre_proc.stdout + pre_proc.stderr)
            pre_payload = json.loads(pre_proc.stdout)
            self.assertTrue(pre_payload["ok"])
            self.assertEqual(Path(pre_payload["data"]["project_dir"]).resolve(), proj_dir.resolve())

            demo_scripts = proj_dir / "demo"
            demo_scripts.mkdir()
            (demo_scripts / "pin_extract.c").write_text("void main(){}\n", encoding="utf-8")

            rc, data = _run_cli("host", "state", **kw)
            self.assertEqual(rc, 0)
            self.assertIn("pending_persist", data["data"])

            rc, bak = _run_cli("project", "backup", "demo", "--apply", **kw)
            self.assertEqual(rc, 0, bak)
            self.assertEqual(bak["data"]["effect_tier"], "backed_up")
            self.assertTrue(bak["data"]["script_dir_backed_up"])
            bak_dir = bak["data"]["backup_dir"]
            self.assertTrue((Path(bak_dir) / "demo" / "pin_extract.c").is_file())

            rc, ren = _run_cli("project", "rename", "demo", "demo_ren", "--apply", **kw)
            self.assertEqual(rc, 0, ren)
            self.assertEqual(ren["data"]["effect_tier"], "applied_to_disk")
            self.assertTrue(ren["data"]["moved_script_dir"])
            self.assertTrue((proj_dir / "demo_ren.xml").is_file())
            self.assertTrue((proj_dir / "demo_ren" / "pin_extract.c").is_file())
            self.assertFalse((proj_dir / "demo.xml").exists())
            self.assertFalse((proj_dir / "demo").exists())

            rc, rst = _run_cli("project", "restore", "demo", "--from-backup", bak_dir, "--apply", **kw)
            self.assertEqual(rc, 0, rst)
            self.assertTrue((proj_dir / "demo.xml").is_file())
            self.assertTrue((proj_dir / "demo" / "pin_extract.c").is_file())

            rc, dlt = _run_cli("project", "delete", "demo_ren", "--apply", **kw)
            self.assertEqual(rc, 0, dlt)
            self.assertTrue(dlt["data"]["deleted_script_dir"])
            self.assertFalse((proj_dir / "demo_ren.xml").exists())
            self.assertFalse((proj_dir / "demo_ren").exists())
            self.assertTrue(Path(dlt["data"]["backup_dir"]).is_dir())
            self.assertTrue((Path(dlt["data"]["backup_dir"]) / "demo_ren" / "pin_extract.c").is_file())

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

                state.attrs["颜色统计工具-5.均值数字"] = "22.8"
                state.bump_schedule = [0, 1, 0, 1, 1]
                report_json = root / "runtime_sample.json"
                report_csv = root / "runtime_sample.csv"
                rc, sample = _run_cli(
                    "attr", "sample", "颜色统计工具-5.均值数字", "组件管理器.工作状态",
                    "--frames", "2", "--warmup-frames", "1",
                    "--sync-counter", "检测结果综合-4.检测总数",
                    "--save-report", str(report_json), "--save-csv", str(report_csv),
                    "--url", url, **kw,
                )
                self.assertEqual(rc, 0, sample)
                self.assertIn("p95", sample["data"]["summary"]["numeric"]["颜色统计工具-5.均值数字"])
                self.assertTrue(report_json.is_file())
                self.assertTrue(report_csv.is_file())

                rc, data = _run_cli("attr", "set", "颜色统计工具-5.区域位置=(1,1),(20,20)", "--strict", "--url", url, **kw)
                self.assertEqual(rc, 0)
                self.assertFalse(data["data"]["persisted_to_xml"])

                # attr set --persist queues update & host stop auto-applies to XML
                p_dir = root / "p"
                p_dir.mkdir(exist_ok=True)
                doc = xs.ProjectDocument.blank(p_dir / "stub_proj.xml")
                comp_tpl_dir = real_cfg.project_dir / "cli_gray_round2_20261127.xml"
                if comp_tpl_dir.is_file():
                    doc.add_component("图像检测器", from_text=xs.read_text(comp_tpl_dir))
                    doc.commit(apply=True, backup_root=root / "s" / "backups", strict=True)
                else:
                    doc.commit(apply=True, backup_root=root / "s" / "backups", strict=True)
                rc, pset = _run_cli(
                    "attr", "set", "组件管理器.用户注释=persist_ok", "--persist", "--project", "stub_proj", "--url", url, **kw
                )
                self.assertEqual(rc, 0, pset)
                self.assertTrue(pset["data"]["persist_queued"])

                rc, hstop = _run_cli("host", "stop", "--discard", "--project", "stub_proj", **kw)
                self.assertEqual(rc, 0, hstop)
                self.assertTrue(hstop["data"]["persisted_plan"]["applied"])
                self.assertFalse(Path(pset["data"]["persist_plan"]).exists())
                self.assertEqual(xs.get_prop(xs.read_text(p_dir / "stub_proj.xml"), "用户注释"), "persist_ok")

                rc, cmd_res = _run_cli("attr", "cmd", '{"cmd":"test"}', "--url", url, **kw)
                self.assertEqual(rc, 0, cmd_res)
                self.assertEqual(cmd_res["data"]["result"]["status"], "ok")

                out_jpg = root / "snap.jpg"
                rc, data = _run_cli("snap", "颜色统计工具-5", "--attrs", "实际均值", "--out", str(out_jpg), "--url", url, **kw)
                self.assertEqual(rc, 0, data)
                self.assertTrue(out_jpg.is_file())
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
