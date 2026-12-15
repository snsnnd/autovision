"""Run-store tests for algo auto-tune/bench records."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from PIL import Image

from vision_cli import __version__, tune_run_store


def _write_image(path: Path) -> Path:
    Image.new("L", (8, 6), color=120).save(path)
    return path


class TuneRunStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.state_dir = self.root / "state"
        self.image = _write_image(self.root / "img.png")
        self.dataset = {
            "ok": True,
            "total": 1,
            "valid": 1,
            "invalid": 0,
            "duplicates": 0,
            "summary": "1/1 valid, 0 invalid, 0 duplicate",
            "images": [
                {
                    "path": str(self.image),
                    "ok": True,
                    "width": 8,
                    "height": 6,
                    "format": "PNG",
                    "sha256": "a" * 64,
                    "error": None,
                    "duplicate_of": None,
                }
            ],
        }

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_writes_immutable_directory_with_manifest_report_and_command(self) -> None:
        result = tune_run_store.write_run_record(
            state_dir=self.state_dir,
            kind=tune_run_store.KIND_AUTO_TUNE,
            algo="斑点分析工具",
            args={"strategy": "grid"},
            dataset=self.dataset,
            duration_ms=12.345,
            status="ok",
            metrics={"candidates": 2, "valid": 1, "mean_candidate_ms": 6.17},
            seed=7,
            cli_argv=["vcli", "algo", "auto-tune", "斑点分析工具"],
            results=[{"candidate_id": "c001", "status": "ok"}],
        )

        run_id = result["run_id"]
        run_dir = Path(result["run_dir"])
        self.assertEqual(run_dir.parent, self.state_dir / tune_run_store.RUNS_DIRNAME)
        self.assertEqual(run_dir.name, run_id)
        self.assertIn("_auto-tune_", run_id)
        self.assertEqual(
            sorted(p.name for p in run_dir.iterdir()),
            ["command.txt", "manifest.json", "report.json"],
        )

        manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["schema_version"], tune_run_store.SCHEMA_VERSION)
        self.assertEqual(manifest["run_id"], run_id)
        self.assertEqual(manifest["kind"], "auto-tune")
        self.assertEqual(manifest["status"], "ok")
        self.assertEqual(manifest["cli_version"], __version__)
        self.assertEqual(manifest["algo"], "斑点分析工具")
        self.assertEqual(manifest["seed"], 7)
        self.assertEqual(manifest["duration_ms"], 12.35)
        self.assertEqual(manifest["argv"], ["vcli", "algo", "auto-tune", "斑点分析工具"])
        self.assertIn("vcli algo auto-tune", manifest["command"])
        self.assertTrue(manifest["created_at"])
        self.assertEqual(
            manifest["images"],
            [{"path": str(self.image), "sha256": "a" * 64, "ok": True}],
        )
        self.assertEqual(manifest["dataset"]["valid"], 1)
        self.assertNotIn("images", manifest["dataset"])
        self.assertEqual(manifest["metrics"]["mean_candidate_ms"], 6.17)

        report = json.loads((run_dir / "report.json").read_text(encoding="utf-8"))
        self.assertEqual(report["run_id"], run_id)
        self.assertEqual(report["metrics"], manifest["metrics"])
        self.assertEqual(report["results"], [{"candidate_id": "c001", "status": "ok"}])

        command = (run_dir / "command.txt").read_text(encoding="utf-8")
        self.assertIn("algo auto-tune", command)

        leftovers = list(run_dir.glob("*.tmp"))
        self.assertEqual(leftovers, [])

    def test_second_record_never_reuses_a_directory(self) -> None:
        first = tune_run_store.write_run_record(
            state_dir=self.state_dir, kind=tune_run_store.KIND_BENCH, algo="x"
        )
        second = tune_run_store.write_run_record(
            state_dir=self.state_dir, kind=tune_run_store.KIND_BENCH, algo="x"
        )
        self.assertNotEqual(first["run_id"], second["run_id"])
        self.assertTrue(Path(first["run_dir"]).is_dir())
        self.assertTrue(Path(second["run_dir"]).is_dir())

    def test_rendered_images_are_copied_into_run_directory(self) -> None:
        rendered = self.root / "rendered"
        rendered.mkdir()
        _write_image(rendered / "candidate_01.png")
        (rendered / "notes.txt").write_text("ignore", encoding="utf-8")

        result = tune_run_store.write_run_record(
            state_dir=self.state_dir,
            kind=tune_run_store.KIND_BENCH,
            algo="斑点分析工具",
            dataset=self.dataset,
            rendered_dir=str(rendered),
        )
        run_dir = Path(result["run_dir"])
        self.assertTrue((run_dir / "images" / "candidate_01.png").is_file())
        self.assertFalse((run_dir / "images" / "notes.txt").exists())
        manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["files"]["images"], ["candidate_01.png"])

    def test_missing_dataset_and_metrics_are_tolerated(self) -> None:
        result = tune_run_store.write_run_record(
            state_dir=self.state_dir, kind=tune_run_store.KIND_BENCH, algo=None
        )
        manifest = json.loads(
            (Path(result["run_dir"]) / "manifest.json").read_text(encoding="utf-8")
        )
        self.assertEqual(manifest["images"], [])
        self.assertIsNone(manifest["dataset"])
        self.assertEqual(manifest["metrics"], {})
        self.assertIsNone(manifest["duration_ms"])


if __name__ == "__main__":
    unittest.main()
