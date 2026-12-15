"""Tests for semantic experience notes (`memo`) and local/portable project sharing (`brief`, `share`, `share-import`)."""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image, ImageDraw

from vision_cli import cli, memo_store as ms, xml_store as xs
from vision_cli.config import RuntimeConfig
from vision_cli.domains import algo as algo_dom
from vision_cli.domains import memo as memo_dom
from vision_cli.domains import onboard as onboard_dom
from vision_cli.domains import project as proj_dom
from vision_cli.domains import script as script_dom
from vision_cli.errors import ValidationError


def _make_cfg(root: Path, name: str = "env") -> RuntimeConfig:
    base = root / name
    proj_dir = base / "projects"
    state_dir = base / "state"
    proj_dir.mkdir(parents=True, exist_ok=True)
    state_dir.mkdir(parents=True, exist_ok=True)
    return RuntimeConfig.load(project_dir=proj_dir, state_dir=state_dir)


class MemoAndShareTests(unittest.TestCase):
    def test_memo_upsert_filter_stdin_preview_delete_and_onboard(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td))

            # 1. Key-based upsert + stdin input + global pinned note
            r1 = memo_dom.memo_set(
                cfg,
                project="U203",
                tag="warning",
                key="thresh_cap",
                pinned=True,
                text="U203 板子二值化阈值别高于 150",
            )
            self.assertEqual(r1.data["action"], "created")
            mid1 = r1.data["memo"]["memo_id"]

            r1_upd = memo_dom.memo_set(
                cfg,
                project="U203",
                tag="param",
                key="thresh_cap",
                text="U203 板子二值化阈值别高于 160，避免白色丝印粘连",
            )
            self.assertEqual(r1_upd.data["action"], "updated")
            self.assertEqual(r1_upd.data["memo"]["memo_id"], mid1)
            self.assertTrue(r1_upd.data["memo"]["pinned"])

            with mock.patch("sys.stdin", io.StringIO("全局注意：改离线工程前先确认关闭 MVPlatform.exe\n")):
                g1 = memo_dom.memo_set(cfg, text="-", tag="hardware", pinned=True)
            self.assertIsNone(g1.data["memo"]["project"])

            # 2. List/filter/show
            u203_with_global = memo_dom.memo_list(cfg, project="U203")
            self.assertEqual(u203_with_global.data["count"], 2)
            u203_only = memo_dom.memo_list(cfg, project="U203", no_global=True, search="160")
            self.assertEqual(u203_only.data["count"], 1)
            self.assertEqual(memo_dom.memo_show(cfg, "thresh_cap", project="U203").data["memo"]["memo_id"], mid1)

            # 3. Preview vs --apply delete
            prev_del = memo_dom.memo_del(cfg, mid1, apply=False)
            self.assertFalse(prev_del.data["applied"])
            self.assertEqual(memo_dom.memo_list(cfg, project="U203", no_global=True).data["count"], 1)

            done_del = memo_dom.memo_del(cfg, mid1, apply=True)
            self.assertTrue(done_del.data["applied"])
            self.assertEqual(memo_dom.memo_list(cfg, project="U203", no_global=True).data["count"], 0)

    def test_brief_share_zip_tamper_guard_and_import_across_envs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src_cfg = _make_cfg(root, "src")
            dst_cfg = _make_cfg(root, "dst")

            # Build source project with detector + 形状匹配工具 + .mem + .c script + memos + history
            bp = {
                "project": "U203Board",
                "nodes": [
                    {"alias": "cam", "type": "虚拟相机设备"},
                    {
                        "alias": "det",
                        "type": "图像检测器",
                        "tools": [{"alias": "loc", "type": "形状匹配工具"}],
                    },
                ],
                "edges": [{"source": "cam:图像发送槽", "target": "det:图像接收槽", "slot_type": "1"}],
            }
            img = root / "chip.png"
            im = Image.new("L", (48, 48), 20)
            ImageDraw.Draw(im).rectangle([12, 12, 36, 36], fill=220)
            im.save(img)
            mem_file = root / "u203_shape.mem"

            with mock.patch("vision_cli.xml_store.assert_no_holders"):
                applied = proj_dom.project_blueprint_apply(src_cfg, spec_json=json.dumps(bp), apply=True)
                self.assertTrue(applied.data["applied"])
                loc_inst = applied.data["instance_map"]["loc"]

                algo_dom.algo_template_make(src_cfg, mode="shape", images=[str(img)], threshold=100, out=str(mem_file))
                algo_dom.algo_template_attach(src_cfg, "U203Board", loc_inst, str(mem_file), apply=True)
                script_dom.script_write(
                    src_cfg, "U203Board", "helper.c", content="int main() { return 0; }\n", verify=False, apply=True
                )

            memo_dom.memo_set(
                src_cfg,
                project="U203Board",
                tag="warning",
                key="u203_thresh",
                pinned=True,
                text="U203 板子二值化阈值别高于 160",
            )
            # Record one CLI history event on source env
            with mock.patch.dict("os.environ", {"VCLI_NO_AUTO_DAEMON": "1"}):
                with contextlib.redirect_stdout(io.StringIO()):
                    cli.main([
                        "--bin-dir", str(src_cfg.bin_dir),
                        "--project-dir", str(src_cfg.project_dir),
                        "--state-dir", str(src_cfg.state_dir),
                        "project", "validate", "U203Board", "--min-json",
                    ])

            # 1. project brief generates local handover BRIEF.md
            brief_out = root / "handover_brief.md"
            brief_res = proj_dom.project_brief(src_cfg, "U203Board", goal="U203 芯片定位交付", out=str(brief_out))
            self.assertEqual(brief_res.returncode, 0)
            self.assertTrue(brief_out.is_file())
            md = brief_res.data["markdown"]
            self.assertIn("U203 板子二值化阈值别高于 160", md)
            self.assertIn("helper.c", md)
            self.assertIn(f"{loc_inst}-Pt0-模板图像.mem", md)
            self.assertIn("flowchart LR", md)

            # 2. project share --zip produces portable bundle + valid zip
            share_res = proj_dom.project_share(src_cfg, "U203Board", zip_output=True, goal="U203 芯片定位交付")
            bundle_dir = Path(share_res.data["bundle_dir"])
            zip_path = Path(share_res.data["zip_path"])
            self.assertTrue((bundle_dir / "share_manifest.json").is_file())
            self.assertTrue((bundle_dir / "BRIEF.md").is_file())
            self.assertTrue((bundle_dir / "memos.json").is_file())
            self.assertTrue((bundle_dir / "blueprint.json").is_file())
            self.assertTrue((bundle_dir / "history_recent.json").is_file())
            self.assertTrue(zip_path.is_file())
            self.assertIn("helper.c", share_res.data["companion_files"])
            self.assertIn(f"{loc_inst}-Pt0-模板图像.mem", share_res.data["companion_files"])

            # 3. Preview & --apply import from .zip into fresh target environment with --as
            prev_imp = proj_dom.project_share_import(dst_cfg, str(zip_path), as_name="Line2_U203", apply=False)
            self.assertFalse(prev_imp.data["applied"])
            self.assertEqual(prev_imp.data["project"], "Line2_U203")
            self.assertEqual(prev_imp.data["memos_count"], 1)

            with mock.patch("vision_cli.xml_store.assert_no_holders"):
                done_imp = proj_dom.project_share_import(dst_cfg, str(zip_path), as_name="Line2_U203", apply=True)
            self.assertTrue(done_imp.data["applied"])
            self.assertEqual(done_imp.data["memo_import"]["imported"], 1)
            self.assertTrue((dst_cfg.project_dir / "Line2_U203.xml").is_file())
            self.assertTrue((dst_cfg.project_dir / "Line2_U203" / "helper.c").is_file())
            self.assertTrue((dst_cfg.project_dir / "Line2_U203" / f"{loc_inst}-Pt0-模板图像.mem").is_file())
            self.assertTrue(xs.validate_text(xs.read_text(dst_cfg.project_dir / "Line2_U203.xml"), strict=True).ok)

            # Idempotent re-import skips duplicate memo cleanly
            with mock.patch("vision_cli.xml_store.assert_no_holders"):
                re_imp = proj_dom.project_share_import(
                    dst_cfg, str(zip_path), as_name="Line2_U203", overwrite=True, apply=True
                )
            self.assertEqual(re_imp.data["memo_import"]["imported"], 0)
            self.assertEqual(re_imp.data["memo_import"]["skipped"], 1)

            # 4. Target environment onboard --lite immediately surfaces imported memo!
            lite = onboard_dom.onboard(dst_cfg, project="Line2_U203", lite=True)
            self.assertEqual(lite.data["memo_count"], 1)
            self.assertIn("160", lite.data["memos"][0]["text"])

            # 5. Tamper check rejects corrupted bundle checksum
            (bundle_dir / "BRIEF.md").write_text("tampered\n", encoding="utf-8")
            with self.assertRaises(ValidationError):
                proj_dom.project_share_import(dst_cfg, str(bundle_dir), as_name="BadPkg", apply=False)


if __name__ == "__main__":
    unittest.main()
