"""Performance instrumentation tests: image dataset cache and history stats."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image

from vision_cli import history_store as hs
from vision_cli import image_dataset
from vision_cli.config import RuntimeConfig
from vision_cli.domains import algo as algo_dom


def _write_image(path: Path, *, color: int = 90, size: tuple[int, int] = (12, 7)) -> Path:
    Image.new("L", size, color=color).save(path)
    return path


class ImageHashCacheTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.cache_dir = self.root / "cache"
        self.cache_file = self.cache_dir / "image_hash_cache.json"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _counting_sha(self, calls: list[str]):
        real = image_dataset._sha256_file

        def _count(path):
            calls.append(str(path))
            return real(path)

        return _count

    def test_first_run_populates_cache_and_second_run_reuses_it(self) -> None:
        image = _write_image(self.root / "a.bmp")
        calls: list[str] = []
        with mock.patch.object(
            image_dataset, "_sha256_file", side_effect=self._counting_sha(calls)
        ):
            first = image_dataset.inspect_images([image], cache_dir=self.cache_dir)
            first_calls = len(calls)
            second = image_dataset.inspect_images([image], cache_dir=self.cache_dir)

        self.assertEqual(first_calls, 1)
        self.assertEqual(len(calls), 1, "unchanged file must not be re-hashed")
        self.assertTrue(self.cache_file.is_file())
        self.assertEqual(first["cache"]["enabled"], True)
        self.assertEqual(first["cache"]["misses"], 1)
        self.assertEqual(second["cache"]["hits"], 1)
        self.assertEqual(second["cache"]["misses"], 0)
        self.assertEqual(first["images"], second["images"])

        payload = json.loads(self.cache_file.read_text(encoding="utf-8"))
        key = str(image.resolve())
        entry = payload["entries"][key]
        stat = image.stat()
        self.assertEqual(entry["size"], stat.st_size)
        self.assertEqual(entry["mtime_ns"], stat.st_mtime_ns)
        self.assertEqual(entry["sha256"], hashlib.sha256(image.read_bytes()).hexdigest())
        self.assertEqual(
            set(entry),
            {
                "size",
                "mtime_ns",
                "sample_sha256",
                "sha256",
                "width",
                "height",
                "format",
                "ok",
                "error",
            },
        )

    def test_same_size_same_mtime_content_change_is_detected(self) -> None:
        image = self.root / "same_size.bmp"
        image.write_bytes(b"A" * 128)
        first = image_dataset.inspect_images([image], cache_dir=self.cache_dir)
        old_sha = first["images"][0]["sha256"]
        stat = image.stat()

        image.write_bytes(b"B" * 128)
        os.utime(image, ns=(stat.st_atime_ns, stat.st_mtime_ns))

        calls: list[str] = []
        with mock.patch.object(
            image_dataset, "_sha256_file", side_effect=self._counting_sha(calls)
        ):
            second = image_dataset.inspect_images([image], cache_dir=self.cache_dir)

        self.assertEqual(len(calls), 1, "sample mismatch must force a full re-hash")
        self.assertEqual(second["cache"]["misses"], 1)
        self.assertEqual(second["cache"]["hits"], 0)
        self.assertNotEqual(second["images"][0]["sha256"], old_sha)

    def test_size_or_mtime_change_invalidates_entry(self) -> None:
        image = _write_image(self.root / "change.bmp", color=10)
        first = image_dataset.inspect_images([image], cache_dir=self.cache_dir)
        old_sha = first["images"][0]["sha256"]

        _write_image(image, color=200)
        newer = image.stat().st_mtime_ns + 5_000_000_000
        os.utime(image, ns=(newer, newer))

        calls: list[str] = []
        with mock.patch.object(
            image_dataset, "_sha256_file", side_effect=self._counting_sha(calls)
        ):
            second = image_dataset.inspect_images([image], cache_dir=self.cache_dir)

        self.assertEqual(len(calls), 1, "changed file must be re-hashed")
        self.assertEqual(second["cache"]["misses"], 1)
        self.assertEqual(second["cache"]["hits"], 0)
        self.assertNotEqual(second["images"][0]["sha256"], old_sha)
        self.assertEqual(
            second["images"][0]["sha256"],
            hashlib.sha256(image.read_bytes()).hexdigest(),
        )

    def test_corrupt_cache_is_tolerated_and_rebuilt(self) -> None:
        image = _write_image(self.root / "corrupt.bmp")
        self.cache_dir.mkdir(parents=True)
        self.cache_file.write_text("{ not valid json", encoding="utf-8")

        summary = image_dataset.inspect_images([image], cache_dir=self.cache_dir)

        self.assertTrue(summary["ok"])
        self.assertEqual(summary["valid"], 1)
        payload = json.loads(self.cache_file.read_text(encoding="utf-8"))
        entry = payload["entries"][str(image.resolve())]
        self.assertEqual(entry["sha256"], summary["images"][0]["sha256"])
        self.assertTrue(entry["ok"])

    def test_cache_can_be_disabled_for_cold_measurement(self) -> None:
        image = _write_image(self.root / "cold.bmp")
        with mock.patch.dict(os.environ, {"VCLI_DISABLE_IMAGE_CACHE": "1"}):
            summary = image_dataset.inspect_images([image], cache_dir=self.cache_dir)

        self.assertFalse(summary["cache"]["enabled"])
        self.assertIsNone(summary["cache"]["file"])
        self.assertFalse(self.cache_file.exists())

    def test_auto_tune_preflight_uses_state_cache(self) -> None:
        image = _write_image(self.root / "auto.bmp")
        for name in ("bin", "proj", "state"):
            (self.root / name).mkdir()
        cfg = RuntimeConfig.load(
            bin_dir=self.root / "bin",
            project_dir=self.root / "proj",
            state_dir=self.root / "state",
        )

        result = algo_dom.algo_auto_tune(
            cfg,
            "斑点分析工具",
            image=str(image),
            space={"阈值": ["1"]},
            objective={"metric": "斑点个数", "goal": "minimize"},
            plan_only=True,
            no_run_record=True,
        )

        self.assertEqual(result.returncode, 0, result.text)
        self.assertTrue((cfg.state_dir / "cache" / "image_hash_cache.json").is_file())
        self.assertTrue(result.data["dataset"]["cache"]["enabled"])
        self.assertEqual(result.data["dataset"]["cache"]["misses"], 1)


class HistoryStatsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        projects = self.root / "projects"
        state = self.root / "state"
        projects.mkdir(parents=True, exist_ok=True)
        state.mkdir(parents=True, exist_ok=True)
        self.cfg = RuntimeConfig.load(project_dir=projects, state_dir=state)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _seed(self) -> None:
        hs.record_event(
            self.cfg,
            op="algo.bench",
            dispatch="local",
            returncode=0,
            duration_ms=10.0,
            output_bytes=100,
        )
        hs.record_event(
            self.cfg,
            op="algo.bench",
            dispatch="local",
            returncode=1,
            error="boom",
            duration_ms=30.0,
            output_bytes=300,
        )
        hs.record_event(
            self.cfg,
            op="attr.set",
            dispatch="local",
            returncode=0,
            duration_ms=20.0,
            output_bytes=200,
            data={"applied": True},
        )

    def test_per_operation_duration_and_byte_metrics(self) -> None:
        with mock.patch.dict(os.environ, {"VCLI_DISABLE_HISTORY": "0"}):
            self._seed()
            stats = hs.compute_stats(self.cfg)
            top_one = hs.compute_stats(self.cfg, top_n=1)

        # Existing aggregate fields remain unchanged.
        self.assertEqual(stats["total_events"], 3)
        self.assertEqual(stats["ok_count"], 2)
        self.assertEqual(stats["error_count"], 1)
        self.assertEqual(stats["mutating_count"], 1)
        self.assertEqual(stats["total_duration_ms"], 60.0)
        self.assertEqual(stats["total_output_bytes"], 600)

        self.assertEqual(len(stats["operations"]), 2)
        by_op = {row["op"]: row for row in stats["operations"]}
        bench = by_op["algo.bench"]
        self.assertEqual(bench["count"], 2)
        self.assertEqual(bench["errors"], 1)
        self.assertEqual(bench["mutating"], 0)
        self.assertEqual(bench["total_ms"], 40.0)
        self.assertEqual(bench["mean_ms"], 20.0)
        self.assertEqual(bench["p50_ms"], 20.0)
        self.assertAlmostEqual(bench["p95_ms"], 29.0)
        self.assertEqual(bench["total_bytes"], 400)
        self.assertAlmostEqual(bench["mean_bytes"], 200.0)
        self.assertAlmostEqual(bench["p95_bytes"], 290.0)

        attr = by_op["attr.set"]
        self.assertEqual(attr["count"], 1)
        self.assertEqual(attr["errors"], 0)
        self.assertEqual(attr["mutating"], 1)
        self.assertEqual(attr["total_ms"], 20.0)
        self.assertEqual(attr["p50_ms"], 20.0)
        self.assertEqual(attr["p95_ms"], 20.0)
        self.assertEqual(attr["total_bytes"], 200)
        self.assertEqual(attr["p95_bytes"], 200.0)

        # top_ops keeps its historical keys and gains the additive ones.
        self.assertEqual(len(top_one["top_ops"]), 1)
        self.assertEqual(len(top_one["operations"]), 2)
        top = stats["top_ops"][0]
        self.assertEqual(top["op"], "algo.bench")
        for key in ("op", "count", "errors", "avg_ms", "total_bytes"):
            self.assertIn(key, top)
        self.assertEqual(top["avg_ms"], 20.0)
        self.assertEqual(top["total_bytes"], 400)
        for key in ("mutating", "total_ms", "mean_ms", "p50_ms", "p95_ms", "mean_bytes", "p95_bytes"):
            self.assertIn(key, top)

    def test_empty_history_is_graceful(self) -> None:
        stats = hs.compute_stats(self.cfg)

        self.assertEqual(stats["total_events"], 0)
        self.assertEqual(stats["ok_count"], 0)
        self.assertEqual(stats["error_count"], 0)
        self.assertEqual(stats["mutating_count"], 0)
        self.assertEqual(stats["total_duration_ms"], 0.0)
        self.assertEqual(stats["total_output_bytes"], 0)
        self.assertEqual(stats["recent_projects"], [])
        self.assertEqual(stats["top_ops"], [])
        self.assertEqual(stats["operations"], [])


if __name__ == "__main__":
    unittest.main()
