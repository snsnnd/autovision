"""Tests for Win32 SPSC Shared Memory Ring, seq-lock safety, atomic-shm script compilation/execution, collector ingestion, and snap."""

from __future__ import annotations

import io
import json
import struct
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock

from PIL import Image

from vision_cli import cli
from vision_cli.buffer_store import RingBufferStore
from vision_cli.config import DEFAULT_BIN_DIR, RuntimeConfig
from vision_cli.domains import daemon as daemon_dom
from vision_cli.domains import host as host_dom
from vision_cli.domains import runtime as rt_dom
from vision_cli.domains import script as script_dom
from vision_cli.errors import ValidationError
from vision_cli.shm_bundle import (
    RING_HDR_SIZE,
    SLOT_HDR_SIZE,
    ShmRingReader,
    ShmRingWriter,
    discover_project_shm_names,
    normalize_shm_name,
)


def _cfg_for(root: Path) -> RuntimeConfig:
    proj_dir = root / "projects"
    state_dir = root / "state"
    proj_dir.mkdir(parents=True, exist_ok=True)
    state_dir.mkdir(parents=True, exist_ok=True)
    return RuntimeConfig.load(
        bin_dir=DEFAULT_BIN_DIR if DEFAULT_BIN_DIR.is_dir() else root,
        project_dir=proj_dir,
        state_dir=state_dir,
    )


class ShmBundleUnitTests(unittest.TestCase):
    def test_roundtrip_and_wraparound(self) -> None:
        shm_name = f"ut_round_{uuid.uuid4().hex[:10]}"
        w, h = 16, 12
        with ShmRingWriter(shm_name, slot_count=3, slot_bytes=16384) as writer:
            for idx in range(1, 6):
                pixels = bytes([(idx * 17 + i) % 256 for i in range(w * h)])
                writer.write_frame(
                    width=w,
                    height=h,
                    bpp=1,
                    pixels=pixels,
                    metrics={"是否合格": idx % 2 == 0, "序号": idx, "宽度mm": round(idx * 1.25, 2)},
                    timestamp_us=1000 + idx,
                )

            with ShmRingReader(shm_name) as reader:
                frames = reader.drain_new()
                self.assertEqual([f.inspection_id for f in frames], [3, 4, 5])
                self.assertEqual(frames[-1].width, w)
                self.assertEqual(frames[-1].height, h)
                self.assertEqual(frames[-1].bpp, 1)
                self.assertEqual(frames[-1].timestamp_us, 1005)
                self.assertEqual(frames[-1].metrics, {"是否合格": False, "序号": 5, "宽度mm": 6.25})
                self.assertEqual(frames[-1].pixels, bytes([(5 * 17 + i) % 256 for i in range(w * h)]))
                self.assertEqual(reader.drain_new(), [])

                # Write frame 6 -> read_latest(only_new=True) fetches only frame 6.
                pixels6 = bytes([42] * (w * h))
                writer.write_frame(width=w, height=h, bpp=1, pixels=pixels6, metrics={"是否合格": True})
                f6 = reader.read_latest(only_new=True)
                self.assertIsNotNone(f6)
                assert f6 is not None
                self.assertEqual(f6.inspection_id, 6)
                self.assertEqual(f6.pixels, pixels6)
                self.assertIsNone(reader.read_latest(only_new=True))

    def test_seqlock_rejects_odd_and_corrupted_slots(self) -> None:
        shm_name = f"ut_seqlock_{uuid.uuid4().hex[:10]}"
        w, h = 8, 8
        with ShmRingWriter(shm_name, slot_count=3, slot_bytes=16384) as writer:
            writer.write_frame(width=w, height=h, bpp=1, pixels=bytes([10] * (w * h)), metrics={"id": 1})
            writer.write_frame(width=w, height=h, bpp=1, pixels=bytes([20] * (w * h)), metrics={"id": 2})

            # Mark slot 1 as mid-write (odd seq) -> reader must fall back cleanly to slot 0 (id=1).
            slot1_off = RING_HDR_SIZE + 1 * writer.slot_bytes
            cur_seq = struct.unpack_from("<Q", writer._mmap, slot1_off)[0]
            struct.pack_into("<Q", writer._mmap, slot1_off, cur_seq | 1)

            with ShmRingReader(shm_name) as reader:
                latest = reader.read_latest()
                self.assertIsNotNone(latest)
                assert latest is not None
                self.assertEqual(latest.inspection_id, 1)
                self.assertEqual(latest.metrics, {"id": 1})

                # Also corrupt slot 0 magic -> both slots unusable -> returns None without crash.
                slot0_off = RING_HDR_SIZE
                struct.pack_into("<I", writer._mmap, slot0_off + 24, 0xDEADBEEF)
                self.assertIsNone(reader.read_latest())
                self.assertEqual(SLOT_HDR_SIZE, 56)

    def test_missing_shm_raises_file_not_found(self) -> None:
        shm_name = f"ut_missing_{uuid.uuid4().hex[:12]}"
        with ShmRingReader(shm_name) as reader:
            with self.assertRaises(FileNotFoundError):
                reader.read_latest()

    def test_collect_once_and_snap_shm(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _cfg_for(Path(tmp))
            (cfg.project_dir / "demo.xml").write_text("<MVP></MVP>", encoding="utf-8")
            shm_name = f"ut_collect_{uuid.uuid4().hex[:10]}"
            w, h = 16, 12

            with ShmRingWriter(shm_name, slot_count=4, slot_bytes=32768) as writer:
                writer.write_frame(
                    width=w,
                    height=h,
                    bpp=1,
                    pixels=bytes([120] * (w * h)),
                    metrics={"是否合格": "true", "测量面积": 45.2},
                    timestamp_us=1001,
                )
                writer.write_frame(
                    width=w,
                    height=h,
                    bpp=3,
                    pixels=bytes([10, 20, 200] * (w * h)),
                    metrics={"是否合格": "false", "测量面积": 99.5},
                    timestamp_us=2002,
                )

                # CLI / domain collect once with --shm (host disconnected -> still ingests SHM!)
                col_res = daemon_dom.collect_once(cfg, project="demo", shm_names=[shm_name])
                self.assertEqual(col_res.data["ingested_count"], 2)
                self.assertEqual(col_res.data["host_state"]["reason"], "shm_only")
                self.assertEqual(col_res.data["errors"], [])

                store = RingBufferStore(cfg, "demo")
                listing = store.list_records(limit=10)
                self.assertEqual(listing["total_records"], 2)
                records = listing["records"]  # newest first
                newest, oldest = records[0], records[1]

                self.assertEqual(oldest["status"], "ok")
                self.assertEqual(newest["status"], "ng")
                self.assertEqual(newest["source_mode"], "shm_ring")
                self.assertEqual(newest["sync_status"], "exact")
                self.assertEqual(newest["inspection_id"], f"{writer.shm_name}:2")
                self.assertEqual(newest["metrics"], {"是否合格": "false", "测量面积": 99.5})
                self.assertTrue(newest["extra"]["atomic"])
                img_path = Path(newest["image_path"])
                self.assertTrue(img_path.is_file())
                with Image.open(img_path) as im:
                    self.assertEqual(im.size, (w, h))

                # Second collect_once with no new SHM frames -> deduplicated cleanly (0 new).
                col_res2 = daemon_dom.collect_once(cfg, project="demo", shm_names=[shm_name])
                self.assertEqual(col_res2.data["ingested_count"], 0)

                # snap --shm with crop + scale + attrs filter + compact
                out_png = Path(tmp) / "snap_crop.png"
                snap_res = rt_dom.snap(
                    cfg,
                    attrs=["测量面积"],
                    out=str(out_png),
                    crop="2,2,10,10",
                    scale=2.0,
                    shm=shm_name,
                )
                fid = snap_res.data["frame_identity"]
                self.assertEqual(fid["kind"], "native")
                self.assertEqual(fid["tier"], "native_atomic")
                self.assertTrue(fid["atomic"])
                self.assertEqual(fid["sync_status"], "exact")
                self.assertEqual(fid["inspection_id"], 2)
                self.assertEqual(snap_res.data["attrs"], {"测量面积": 99.5})
                self.assertTrue(out_png.is_file())
                with Image.open(out_png) as sim:
                    self.assertEqual(sim.size, (16, 16))  # 8x8 cropped -> 2x scaled = 16x16

                # shape_only + compact works without saving image
                compact_res = rt_dom.snap(cfg, shm=shm_name, shape_only=True, compact=True)
                self.assertIsNone(compact_res.data["image"])
                self.assertTrue(compact_res.data["frame_identity"]["atomic"])

                # Missing requested attr raises ValidationError cleanly
                with self.assertRaises(ValidationError):
                    rt_dom.snap(cfg, shm=shm_name, attrs=["不存在的属性"], shape_only=True)

    def test_multi_camera_sources_shm_and_cli_parsing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _cfg_for(Path(tmp))
            (cfg.project_dir / "multi.xml").write_text("<MVP></MVP>", encoding="utf-8")
            shm_a = f"ut_camA_{uuid.uuid4().hex[:8]}"
            shm_b = f"ut_camB_{uuid.uuid4().hex[:8]}"
            with ShmRingWriter(shm_a, slot_count=2, slot_bytes=16384) as wa, ShmRingWriter(
                shm_b, slot_count=2, slot_bytes=16384
            ) as wb:
                wa.write_frame(width=8, height=8, bpp=1, pixels=b"\x11" * 64, metrics={"cam": "A"})
                wb.write_frame(width=8, height=8, bpp=1, pixels=b"\x22" * 64, metrics={"cam": "B"})

                res = daemon_dom.collect_once(
                    cfg,
                    project="multi",
                    sources=[
                        {"camera_id": "CamTop", "shm_name": shm_a},
                        {"camera_id": "CamSide", "shm_name": shm_b},
                    ],
                )
                self.assertEqual(res.data["ingested_count"], 2)
                cams = {r["camera_id"] for r in RingBufferStore(cfg, "multi").list_records()["records"]}
                self.assertEqual(cams, {"CamTop", "CamSide"})

            # CLI parser smoke for script scaffold --mode atomic-shm, snap --shm, collect once --shm
            parser = cli.build_parser()
            a_sc = parser.parse_args(["script", "scaffold", "multi", "bundle.c", "--mode", "atomic-shm", "--shm", "cam1", "--link-attr", "A,B"])
            self.assertEqual(a_sc.mode, "atomic-shm")
            self.assertEqual(a_sc.shm, "cam1")
            a_sn = parser.parse_args(["snap", "--shm", shm_a, "--shape-only"])
            self.assertEqual(a_sn.shm, shm_a)
            a_co = parser.parse_args(["collect", "once", "--project", "multi", "--shm", shm_a, "--shm", shm_b])
            self.assertEqual(a_co.shm_names, [shm_a, shm_b])

    @unittest.skipUnless((DEFAULT_BIN_DIR / "MVPScriptTest.exe").is_file(), "requires MVPScriptTest.exe")
    def test_mvpscripttest_atomic_shm_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _cfg_for(Path(tmp))
            (cfg.project_dir / "e2e.xml").write_text("<MVP></MVP>", encoding="utf-8")
            shm_name = f"ut_tcc_{uuid.uuid4().hex[:10]}"

            # 1. Scaffold + compile atomic-shm C script with MVPScriptTest.exe
            sc_res = script_dom.script_scaffold(
                cfg,
                "e2e",
                "atomic_bundle.c",
                mode="atomic-shm",
                shm=shm_name,
                link_attrs=["是否合格", "测量面积"],
                apply=True,
            )
            self.assertEqual(sc_res.returncode, 0)
            self.assertTrue(sc_res.data["compile_check"]["compile_ok"])
            self.assertTrue(sc_res.data["compile_check"]["relocate_ok"])
            self.assertTrue(sc_res.data["compile_check"]["on_image_proc_passed"])
            c_path = Path(sc_res.data["path"])
            self.assertTrue(c_path.is_file())

            # 2. Keep the Win32 named section resident while MVPScriptTest.exe executes OnImageProc,
            # then verify real TCC-produced atomic pixels + Chinese GBK metrics in Python!
            norm = normalize_shm_name(shm_name)
            with ShmRingWriter(norm, slot_count=4, slot_bytes=4 * 1024 * 1024):
                t_res = script_dom.script_test(
                    cfg,
                    str(c_path),
                    attrs=["是否合格=false", "测量面积=123.45"],
                )
                self.assertEqual(t_res.returncode, 0)

                snap_res = rt_dom.snap(cfg, shm=norm, shape_only=True)
                fid = snap_res.data["frame_identity"]
                self.assertEqual(fid["tier"], "native_atomic")
                self.assertTrue(fid["atomic"])
                self.assertEqual(fid["sync_status"], "exact")
                self.assertGreaterEqual(fid["inspection_id"], 1)
                self.assertEqual(snap_res.data["attrs"].get("是否合格"), "false")
                self.assertEqual(snap_res.data["attrs"].get("测量面积"), "123.45")

    def test_project_shm_auto_discovery_and_zero_flag_collect(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _cfg_for(Path(tmp))
            shm_raw = f"line_{uuid.uuid4().hex[:8]}"
            norm_shm = normalize_shm_name(shm_raw)
            proj_dir = cfg.project_dir / "proj_auto"
            proj_dir.mkdir(parents=True, exist_ok=True)
            c_file = proj_dir / "pub.c"
            c_file.write_text(
                f'#define VCLI_RING_MAGIC 0x4D565231u\nvoid main(void *h){{ SET_ATTR_VAL("SHM名称", "{norm_shm.replace(chr(92), chr(92)*2)}"); }}\n',
                encoding="gbk",
            )
            (cfg.project_dir / "proj_auto.xml").write_text(
                '<MVP><Obj Name="Script-1"><Property Name="组件源代码文件" Value="pub.c"/></Obj></MVP>',
                encoding="utf-8",
            )

            discovered = discover_project_shm_names(cfg, "proj_auto")
            self.assertEqual(discovered, [norm_shm])

            with ShmRingWriter(norm_shm, slot_count=4, slot_bytes=16384) as writer:
                writer.write_frame(width=8, height=8, bpp=1, pixels=b"\x55" * 64, metrics={"是否合格": "true", "得分": 95})
                writer.write_frame(width=8, height=8, bpp=1, pixels=b"\x66" * 64, metrics={"是否合格": "false", "得分": 40})

                # Zero-flag collect_once auto-discovers atomic-shm ring from project!
                res = daemon_dom.collect_once(cfg, project="proj_auto")
                self.assertEqual(res.data["ingested_count"], 2)
                self.assertEqual(res.data["host_state"]["reason"], "shm_only")

                # snap --project proj_auto (no comp, no --shm) auto-selects live SHM!
                s_res = rt_dom.snap(cfg, project="proj_auto", shape_only=True)
                self.assertTrue(s_res.data["frame_identity"]["atomic"])
                self.assertEqual(s_res.data["frame_identity"]["tier"], "native_atomic")
                self.assertEqual(s_res.data["attrs"]["得分"], 40)

    def test_attr_sample_shm_explicit_and_auto(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _cfg_for(Path(tmp))
            shm_raw = f"sample_{uuid.uuid4().hex[:8]}"
            norm_shm = normalize_shm_name(shm_raw)
            proj_dir = cfg.project_dir / "proj_sample"
            proj_dir.mkdir(parents=True, exist_ok=True)
            (proj_dir / "pub.c").write_text(
                f'#define VCLI_RING_MAGIC 0x4D565231u\nSET_ATTR_VAL("SHM名称", "{norm_shm.replace(chr(92), chr(92)*2)}")\n',
                encoding="gbk",
            )
            (cfg.project_dir / "proj_sample.xml").write_text("<MVP></MVP>", encoding="utf-8")

            with ShmRingWriter(norm_shm, slot_count=8, slot_bytes=16384) as writer:
                for i in range(1, 6):
                    writer.write_frame(
                        width=8,
                        height=8,
                        bpp=1,
                        pixels=bytes([i] * 64),
                        metrics={"测量面积": i * 10.0, "是否合格": i >= 3},
                        timestamp_us=1000 * i,
                    )

                csv_out = Path(tmp) / "sample.csv"
                json_out = Path(tmp) / "sample.json"
                res = rt_dom.attr_sample(
                    cfg,
                    frames=3,
                    warmup_frames=2,
                    shm=norm_shm,
                    save_csv=str(csv_out),
                    save_report=str(json_out),
                )
                self.assertEqual(res.data["frames_collected"], 3)
                self.assertEqual(len(res.data["discarded_frames"]), 2)
                self.assertEqual(res.data["synchronization"]["mode"], "shm_ring")
                self.assertTrue(res.data["synchronization"]["atomic"])
                self.assertEqual(res.data["synchronization"]["sync_status"], "exact")
                self.assertEqual(res.data["summary"]["numeric"]["测量面积"]["mean"], 40.0)
                self.assertTrue(csv_out.is_file())
                self.assertTrue(json_out.is_file())

                # Auto-route attr sample via --project without --shm when live SHM exists
                res_auto = rt_dom.attr_sample(cfg, ["检测器.测量面积"], frames=3, project="proj_sample", compact=True)
                self.assertTrue(res_auto.data["synchronization"]["atomic"])
                self.assertEqual(res_auto.data["summary"]["numeric"]["检测器.测量面积"]["mean"], 20.0)

    def test_host_eval_uses_shm_and_skips_18066_polling(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _cfg_for(Path(tmp))
            shm_raw = f"eval_{uuid.uuid4().hex[:8]}"
            norm_shm = normalize_shm_name(shm_raw)
            proj_dir = cfg.project_dir / "proj_eval"
            proj_dir.mkdir(parents=True, exist_ok=True)
            (proj_dir / "pub.c").write_text(
                f'#define VCLI_RING_MAGIC 0x4D565231u\nSET_ATTR_VAL("SHM名称", "{norm_shm.replace(chr(92), chr(92)*2)}")\n',
                encoding="gbk",
            )
            (cfg.project_dir / "proj_eval.xml").write_text("<MVP></MVP>", encoding="utf-8")

            snap_out = Path(tmp) / "eval_shm.png"
            with ShmRingWriter(norm_shm, slot_count=6, slot_bytes=16384) as writer:
                writer.write_frame(width=8, height=8, bpp=1, pixels=b"\x10" * 64, metrics={"得分": 80})
                writer.write_frame(width=8, height=8, bpp=1, pixels=b"\x20" * 64, metrics={"得分": 90})
                writer.write_frame(width=8, height=8, bpp=1, pixels=b"\x30" * 64, metrics={"得分": 100})

                with (
                    mock.patch("vision_cli.win_ui.start_host", return_value={"pid": 9999, "started": True}),
                    mock.patch("vision_cli.win_ui.stop_host", return_value={"stopped": True}),
                    mock.patch("vision_cli.win_ui._log_size", return_value=0),
                    mock.patch("vision_cli.win_ui.read_logs", return_value={"lines": []}),
                    mock.patch("vision_cli.host_client.discover_base") as mock_discover,
                ):
                    ev = host_dom.host_eval(
                        cfg,
                        "proj_eval",
                        attrs=["得分"],
                        frames=3,
                        snaps=[f"shm:{snap_out}"],
                        compact=True,
                    )
                    mock_discover.assert_not_called()
                    self.assertEqual(ev.returncode, 0)
                    self.assertEqual(ev.data["sample_transport"], "shm_ring")
                    self.assertEqual(ev.data["frames_collected"], 3)
                    self.assertEqual(ev.data["summary"]["numeric"]["得分"]["mean"], 90.0)
                    self.assertTrue(ev.data["snaps"][0]["frame_identity"]["atomic"])
                    self.assertTrue(snap_out.is_file())


if __name__ == "__main__":
    unittest.main()
