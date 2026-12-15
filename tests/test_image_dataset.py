"""Dataset preflight tests (Pillow-only, no native kernel)."""

from __future__ import annotations

import hashlib
import tempfile
import unittest
from pathlib import Path

from PIL import Image

from vision_cli.image_dataset import image_entries, inspect_images


def _write_image(path: Path, *, size: tuple[int, int] = (12, 7), color: int = 90) -> Path:
    Image.new("L", size, color=color).save(path)
    return path


class ImageDatasetTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_valid_image_reports_dimensions_format_hash_and_totals(self) -> None:
        bmp = _write_image(self.root / "a.bmp", size=(12, 7))
        summary = inspect_images([bmp])
        self.assertTrue(summary["ok"])
        self.assertEqual(summary["total"], 1)
        self.assertEqual(summary["valid"], 1)
        self.assertEqual(summary["invalid"], 0)
        self.assertEqual(summary["duplicates"], 0)
        self.assertIn("1/1 valid", summary["summary"])
        row = summary["images"][0]
        self.assertTrue(row["ok"])
        self.assertEqual(row["width"], 12)
        self.assertEqual(row["height"], 7)
        self.assertEqual(row["format"], "BMP")
        self.assertEqual(row["sha256"], hashlib.sha256(bmp.read_bytes()).hexdigest())
        self.assertIsNone(row["error"])
        self.assertIsNone(row["duplicate_of"])

    def test_corrupt_and_missing_files_are_invalid_not_fatal(self) -> None:
        broken = self.root / "broken.png"
        broken.write_bytes(b"not a png")
        missing = self.root / "missing.png"
        summary = inspect_images([broken, missing])
        self.assertFalse(summary["ok"])
        self.assertEqual(summary["valid"], 0)
        self.assertEqual(summary["invalid"], 2)
        broken_row, missing_row = summary["images"]
        self.assertFalse(broken_row["ok"])
        self.assertIsNotNone(broken_row["error"])
        self.assertEqual(missing_row["error"], "not_found")

    def test_duplicate_hash_points_at_first_valid_image(self) -> None:
        first = _write_image(self.root / "first.bmp", color=42)
        second = _write_image(self.root / "second.bmp", color=42)
        summary = inspect_images([first, second])
        self.assertEqual(summary["valid"], 2)
        self.assertEqual(summary["invalid"], 0)
        self.assertEqual(summary["duplicates"], 1)
        self.assertIsNone(summary["images"][0]["duplicate_of"])
        self.assertEqual(summary["images"][1]["duplicate_of"], str(first))
        self.assertEqual(summary["images"][0]["sha256"], summary["images"][1]["sha256"])

    def test_order_is_stable_and_matches_input(self) -> None:
        paths = [
            _write_image(self.root / "c.bmp", color=3),
            _write_image(self.root / "a.png", color=1),
            _write_image(self.root / "b.png", color=2),
        ]
        summary = inspect_images(paths)
        self.assertEqual([row["path"] for row in summary["images"]], [str(p) for p in paths])

    def test_empty_input_and_compact_projection(self) -> None:
        summary = inspect_images([])
        self.assertTrue(summary["ok"])
        self.assertEqual(summary["total"], 0)
        self.assertEqual(summary["images"], [])
        self.assertEqual(image_entries(summary), [])
        bmp = _write_image(self.root / "one.png")
        entries = image_entries(inspect_images([bmp]))
        self.assertEqual(set(entries[0]), {"path", "sha256", "ok"})
        self.assertTrue(entries[0]["ok"])

    def test_single_path_argument_is_accepted(self) -> None:
        bmp = _write_image(self.root / "single.png")
        summary = inspect_images(bmp)
        self.assertEqual(summary["total"], 1)
        self.assertEqual(summary["valid"], 1)


if __name__ == "__main__":
    unittest.main()
