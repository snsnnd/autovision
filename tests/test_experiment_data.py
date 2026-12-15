"""Experiment dataset manifest/split/validation tests (Pillow-only, no host)."""

from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from vision_cli.errors import UsageError, ValidationError
from vision_cli.experiment_data import (
    SPLITS,
    build_manifest,
    compute_fingerprint,
    coverage_report,
    detect_leakage,
    load_sidecar,
    split_manifest,
    split_paths,
    validate_manifest,
    write_manifest,
    write_split_files,
)


def _write_image(path: Path, *, size: tuple[int, int] = (8, 6), color: int = 90) -> Path:
    try:
        from PIL import Image
    except ImportError:  # pragma: no cover - Pillow is a test dependency
        raise unittest.SkipTest("Pillow is required for image dataset tests")
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("L", size, color=color).save(path)
    return path


class ExperimentDataTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.images = self.root / "images"
        self.state = self.root / "state"
        self.images.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _manifest_with_images(self, count: int, *, labels: dict[str, str] | None = None):
        paths = [
            _write_image(self.images / f"img_{index:02d}.bmp", color=index + 10)
            for index in range(count)
        ]
        labels = {
            str(path): ("OK" if index % 2 == 0 else "NG")
            for index, path in enumerate(paths)
        } | dict(labels or {})
        metadata = {
            str(path): {
                "station": f"S{index % 2}",
                "lighting": "bright" if index % 2 else "dim",
                "batch": f"B{index // 5}",
            }
            for index, path in enumerate(paths)
        }
        return build_manifest(
            paths,
            labels=labels or None,
            metadata=metadata,
            root=self.images,
        )

    # -- split path resolution ------------------------------------------

    def test_split_paths_resolves_relative_entries(self) -> None:
        paths = [
            _write_image(self.images / f"s_{index}.bmp", color=index + 1)
            for index in range(4)
        ]
        manifest = build_manifest(paths, root=self.images)
        manifest = split_manifest(manifest, ratios={"train": 0.5, "validation": 0.25, "test": 0.25}, seed=2)
        for split in ("train", "validation", "test"):
            resolved = split_paths(manifest, split)
            self.assertTrue(resolved)
            self.assertTrue(all(Path(path).is_file() for path in resolved))
            self.assertTrue(all(Path(path).is_absolute() for path in resolved))
        self.assertEqual(
            len(split_paths(manifest, "train"))
            + len(split_paths(manifest, "validation"))
            + len(split_paths(manifest, "test")),
            4,
        )
        with self.assertRaises(ValidationError):
            split_paths(manifest, "missing")

    # -- build ----------------------------------------------------------

    def test_build_manifest_hashes_and_metadata(self) -> None:
        first = _write_image(self.images / "a.bmp", color=10)
        second = _write_image(self.images / "b.bmp", color=20)
        labels = {str(first): "OK", str(second): "NG"}
        metadata = {
            str(first): {
                "station": "S1",
                "lighting": "bright",
                "captured_at": "2026-01-01T00:00:00Z",
            },
            str(second): {"station": "S2", "lighting": "dim", "batch": "B9"},
        }
        manifest = build_manifest(
            [first, second],
            labels=labels,
            metadata=metadata,
            root=self.images,
            created_at="2026-01-01T00:00:00Z",
        )

        self.assertEqual(manifest["schema_version"], 1)
        self.assertEqual(manifest["kind"], "vision_experiment_dataset")
        self.assertEqual(manifest["created_at"], "2026-01-01T00:00:00Z")
        self.assertTrue(manifest["dataset_id"].startswith("ds-"))
        self.assertTrue(manifest["dataset_id_derived"])
        self.assertEqual(len(manifest["fingerprint"]), 64)
        self.assertIsNone(manifest["split_strategy"])
        self.assertIsNone(manifest["seed"])

        entries = manifest["entries"]
        self.assertEqual([entry["path"] for entry in entries], ["a.bmp", "b.bmp"])
        self.assertEqual(entries[0]["sha256"], hashlib.sha256(first.read_bytes()).hexdigest())
        self.assertEqual(entries[0]["size"], first.stat().st_size)
        self.assertEqual(entries[0]["label"], "OK")
        self.assertTrue(entries[0]["ok"])
        self.assertIsNone(entries[0]["split"])
        self.assertEqual(entries[0]["metadata"]["station"], "S1")

        self.assertEqual(manifest["counts"]["total"], 2)
        self.assertEqual(manifest["counts"]["by_label"], {"NG": 1, "OK": 1})
        self.assertEqual(manifest["counts"]["by_split"]["unassigned"], 2)
        self.assertEqual(
            manifest["metadata_fields"],
            ["batch", "captured_at", "lighting", "station"],
        )
        self.assertEqual(manifest["warnings"], [])

        # Fingerprint only depends on semantic content, not timestamps/ids.
        clone = json.loads(json.dumps(manifest))
        clone["created_at"] = "1999-01-01T00:00:00Z"
        clone["dataset_id"] = "other"
        self.assertEqual(compute_fingerprint(clone), manifest["fingerprint"])

    def test_build_missing_file_warns_and_strict_raises(self) -> None:
        missing = self.images / "missing.bmp"
        manifest = build_manifest([missing], root=self.images)
        entry = manifest["entries"][0]
        self.assertFalse(entry["ok"])
        self.assertEqual(entry["error"], "not_found")
        self.assertIsNone(entry["sha256"])
        self.assertTrue(any(w["code"] == "MISSING_FILE" for w in manifest["warnings"]))
        self.assertEqual(manifest["counts"]["invalid"], 1)

        with self.assertRaises(ValidationError) as raised:
            build_manifest([missing], root=self.images, strict=True)
        self.assertEqual(raised.exception.code, "MISSING_FILE")

    def test_sidecar_json_and_csv(self) -> None:
        first = _write_image(self.images / "a.bmp", color=10)
        second = _write_image(self.images / "b.bmp", color=20)

        json_sidecar = self.root / "labels.json"
        json_sidecar.write_text(
            json.dumps(
                {
                    "labels": {str(first): "OK", str(second): "NG"},
                    "metadata": {str(first): {"station": "S1"}},
                }
            ),
            encoding="utf-8",
        )
        loaded = load_sidecar(json_sidecar)
        self.assertEqual(loaded["labels"][str(first)], "OK")
        self.assertEqual(loaded["metadata"][str(first)]["station"], "S1")

        manifest = build_manifest([first, second], sidecar=json_sidecar, root=self.images)
        self.assertEqual([e["label"] for e in manifest["entries"]], ["OK", "NG"])

        # Explicit labels/metadata override sidecar values.
        overridden = build_manifest(
            [first, second],
            sidecar=json_sidecar,
            labels={str(first): "OVERRIDE"},
            metadata={str(first): {"station": "S9"}},
            root=self.images,
        )
        self.assertEqual(overridden["entries"][0]["label"], "OVERRIDE")
        self.assertEqual(overridden["entries"][0]["metadata"]["station"], "S9")
        self.assertEqual(overridden["entries"][1]["label"], "NG")

        csv_sidecar = self.root / "labels.csv"
        csv_sidecar.write_text(
            "path,label,station,lighting\n"
            f"{first},OK,S1,bright\n"
            f"{second},NG,S2,dim\n",
            encoding="utf-8",
        )
        loaded_csv = load_sidecar(csv_sidecar)
        self.assertEqual(loaded_csv["labels"][str(first)], "OK")
        self.assertEqual(loaded_csv["metadata"][str(first)]["station"], "S1")
        self.assertEqual(loaded_csv["metadata"][str(second)]["lighting"], "dim")

    # -- split ----------------------------------------------------------

    def test_deterministic_stratified_split(self) -> None:
        labels = {}
        paths = []
        for index in range(20):
            path = _write_image(self.images / f"img_{index:02d}.bmp", color=index + 1)
            paths.append(path)
            labels[str(path)] = "OK" if index % 2 == 0 else "NG"
        manifest = build_manifest(paths, labels=labels, root=self.images)

        first = split_manifest(
            manifest,
            ratios={"train": 0.6, "validation": 0.2, "test": 0.2},
            seed=7,
            stratify_by=("label", "lighting"),
        )
        second = split_manifest(
            manifest,
            ratios={"train": 0.6, "validation": 0.2, "test": 0.2},
            seed=7,
            stratify_by=("label", "lighting"),
        )

        first_assignments = {e["path"]: e["split"] for e in first["entries"]}
        second_assignments = {e["path"]: e["split"] for e in second["entries"]}
        self.assertEqual(first_assignments, second_assignments)
        self.assertTrue(all(split in SPLITS for split in first_assignments.values()))
        self.assertEqual(sum(first["counts"]["by_split"][s] for s in SPLITS), 20)
        self.assertGreater(first["counts"]["by_split"]["train"], 0)
        self.assertGreater(first["counts"]["by_split"]["validation"], 0)
        self.assertGreater(first["counts"]["by_split"]["test"], 0)
        self.assertEqual(first["seed"], 7)
        self.assertEqual(first["split_strategy"]["seed"], 7)
        self.assertEqual(first["split_strategy"]["stratify_by"], ["label", "lighting"])
        self.assertEqual(first["split_strategy"]["ratios"]["train"], 0.6)

        # Stratification keeps both labels in every non-empty split.
        for split in SPLITS:
            if first["counts"]["by_split"][split]:
                strata = first["counts"]["by_label"]
                self.assertEqual(sum(strata.values()), 20)

    def test_split_preserves_explicit_splits(self) -> None:
        paths = [
            _write_image(self.images / f"img_{index:02d}.bmp", color=index + 1)
            for index in range(9)
        ]
        labels = {str(path): ("OK" if index % 2 == 0 else "NG") for index, path in enumerate(paths)}
        splits = {str(paths[0]): "test", str(paths[1]): "train"}
        manifest = build_manifest(
            paths, labels=labels, splits=splits, root=self.images
        )
        self.assertEqual(manifest["entries"][0]["split"], "test")

        result = split_manifest(manifest, seed=3)
        assignments = {e["path"]: e["split"] for e in result["entries"]}
        self.assertEqual(assignments[paths[0].name], "test")
        self.assertEqual(assignments[paths[1].name], "train")
        self.assertTrue(all(split in SPLITS for split in assignments.values()))
        self.assertEqual(result["split_strategy"]["preserved"], 2)

    def test_split_rejects_bad_ratios(self) -> None:
        manifest = self._manifest_with_images(3)
        with self.assertRaises(UsageError) as raised:
            split_manifest(manifest, ratios={"train": 0.5, "bogus": 0.5})
        self.assertEqual(raised.exception.code, "INVALID_RATIOS")
        with self.assertRaises(UsageError):
            split_manifest(manifest, ratios={"train": 0.0, "validation": 0.0, "test": 0.0})

    # -- leakage --------------------------------------------------------

    def test_duplicate_hash_and_cross_split_leakage(self) -> None:
        first = _write_image(self.images / "a.bmp", color=42)
        second = _write_image(self.images / "b.bmp", color=42)
        manifest = build_manifest(
            [first, second],
            labels={str(first): "OK", str(second): "OK"},
            splits={str(first): "train", str(second): "test"},
            root=self.images,
        )

        report = detect_leakage(manifest)
        self.assertFalse(report["ok"])
        self.assertEqual(report["duplicate_hash_count"], 1)
        self.assertEqual(report["leakage_count"], 1)
        duplicate = report["duplicates"][0]
        self.assertTrue(duplicate["cross_split"])
        self.assertEqual(duplicate["splits"], ["test", "train"])
        self.assertEqual(set(duplicate["paths"]), {"a.bmp", "b.bmp"})

        validation = validate_manifest(manifest)
        self.assertFalse(validation["ok"])
        self.assertIn("DUPLICATE_HASH", {error["code"] for error in validation["errors"]})

    def test_duplicate_path_alias_is_reported(self) -> None:
        first = _write_image(self.images / "a.bmp", color=1)
        manifest = build_manifest([first], root=self.images)
        manifest["entries"].append(dict(manifest["entries"][0]))
        report = detect_leakage(manifest)
        self.assertEqual(report["duplicate_entry_count"], 1)
        self.assertEqual(report["path_aliases"][0]["path"], "a.bmp")

    # -- coverage -------------------------------------------------------

    def test_coverage_report(self) -> None:
        manifest = self._manifest_with_images(10)
        split = split_manifest(manifest, seed=1)
        report = coverage_report(split)

        self.assertTrue(report["ok"])
        self.assertEqual(report["total"], 10)
        self.assertEqual(sum(report["by_label"].values()), 10)
        self.assertEqual(
            sum(report["by_split"][s] for s in SPLITS),
            10,
        )
        self.assertEqual(report["empty_splits"], [])
        self.assertEqual(report["missing_labels"], 0)
        self.assertIn("station", report["metadata"])
        self.assertEqual(report["metadata"]["station"]["missing"], 0)
        self.assertTrue(report["strata"])
        self.assertEqual(report["imbalance_ratio"], 1.0)

    def test_coverage_warns_on_empty_splits_missing_metadata_and_imbalance(self) -> None:
        paths = [
            _write_image(self.images / f"img_{index}.bmp", color=index + 1)
            for index in range(6)
        ]
        labels = {str(path): "OK" for path in paths}
        metadata = {str(paths[0]): {"station": "S1"}}
        manifest = build_manifest(
            paths, labels=labels, metadata=metadata, root=self.images
        )
        report = coverage_report(manifest)

        self.assertFalse(report["ok"])
        self.assertEqual(sorted(report["empty_splits"]), sorted(SPLITS))
        codes = {warning["code"] for warning in report["warnings"]}
        self.assertIn("EMPTY_SPLIT", codes)
        self.assertIn("MISSING_METADATA", codes)
        self.assertIn("SINGLE_LABEL", codes)
        self.assertEqual(report["metadata"]["station"]["missing"], 5)

    # -- validation -----------------------------------------------------

    def test_validation_detects_missing_file_and_mismatches(self) -> None:
        first = _write_image(self.images / "a.bmp", color=10)
        second = _write_image(self.images / "b.bmp", color=20)
        manifest = build_manifest([first, second], root=self.images)

        healthy = validate_manifest(manifest, root=self.images)
        self.assertTrue(healthy["ok"], healthy)
        self.assertEqual(healthy["checked_files"], 2)

        first.unlink()
        missing = validate_manifest(manifest, root=self.images)
        self.assertIn("MISSING_FILE", {error["code"] for error in missing["errors"]})
        with self.assertRaises(ValidationError) as raised:
            validate_manifest(manifest, root=self.images, raise_on_error=True)
        self.assertEqual(raised.exception.code, "MISSING_FILE")

        tampered = build_manifest([second], root=self.images)
        second.write_bytes(second.read_bytes() + b"extra")
        report = validate_manifest(tampered, root=self.images)
        codes = {error["code"] for error in report["errors"]}
        self.assertIn("SIZE_MISMATCH", codes)
        self.assertIn("HASH_MISMATCH", codes)

    def test_validation_rejects_invalid_manifest_structures(self) -> None:
        unsupported = validate_manifest({"schema_version": 99, "entries": []})
        self.assertEqual(unsupported["errors"][0]["code"], "MANIFEST_VERSION_UNSUPPORTED")

        missing_entries = validate_manifest({"schema_version": 1})
        self.assertEqual(missing_entries["errors"][0]["code"], "MANIFEST_INVALID")

        duplicate = validate_manifest(
            {
                "schema_version": 1,
                "kind": "vision_experiment_dataset",
                "entries": [
                    {"path": "a.bmp", "split": "train", "sha256": None},
                    {"path": "a.bmp", "split": "test", "sha256": None},
                ],
            },
            check_files=False,
        )
        self.assertIn("DUPLICATE_ENTRY", {error["code"] for error in duplicate["errors"]})

        unknown_split = validate_manifest(
            {
                "schema_version": 1,
                "entries": [{"path": "a.bmp", "split": "holdout"}],
            },
            check_files=False,
        )
        self.assertIn("UNKNOWN_SPLIT", {error["code"] for error in unknown_split["errors"]})

        unsafe = validate_manifest(
            {
                "schema_version": 1,
                "entries": [{"path": "../escape.bmp", "split": "train"}],
            },
            root=self.images,
            check_files=False,
        )
        self.assertIn("UNSAFE_PATH", {error["code"] for error in unsafe["errors"]})

        outside_root = validate_manifest(
            {
                "schema_version": 1,
                "entries": [{"path": str(self.root / "elsewhere.bmp"), "split": "train"}],
            },
            root=self.images,
            check_files=False,
        )
        self.assertIn("UNSAFE_PATH", {error["code"] for error in outside_root["errors"]})

    def test_validation_handles_unreadable_and_malformed_manifest(self) -> None:
        missing = validate_manifest(self.root / "nope.json")
        self.assertEqual(missing["errors"][0]["code"], "MANIFEST_INVALID")

        broken = self.root / "broken.json"
        broken.write_text("{not json", encoding="utf-8")
        malformed = validate_manifest(broken)
        self.assertEqual(malformed["errors"][0]["code"], "MANIFEST_INVALID")

    # -- atomic writes --------------------------------------------------

    def test_atomic_manifest_write_and_source_guard(self) -> None:
        manifest = self._manifest_with_images(4)
        result = write_manifest(
            manifest,
            self.state,
            target_dir=self.state,
            name="manifest.json",
        )
        written = Path(result["path"])
        self.assertTrue(written.is_file())
        self.assertEqual(written.name, "manifest.json")
        self.assertEqual(written.read_bytes(), (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
        self.assertEqual(
            result["sha256"], hashlib.sha256(written.read_bytes()).hexdigest()
        )
        json.loads(written.read_text(encoding="utf-8"))
        self.assertEqual(
            sorted(path.name for path in self.state.iterdir()), ["manifest.json"]
        )

        with self.assertRaises(UsageError) as raised:
            write_manifest(manifest, self.images / "manifest.json")
        self.assertEqual(raised.exception.code, "UNSAFE_WRITE")

        with self.assertRaises(UsageError) as raised:
            write_manifest(manifest, self.state / "manifest.json", target_dir=self.root / "other")
        self.assertEqual(raised.exception.code, "UNSAFE_WRITE")

    def test_atomic_split_file_write(self) -> None:
        manifest = self._manifest_with_images(12)
        split = split_manifest(manifest, seed=5)
        result = write_split_files(split, self.state)

        expected = {split_name for split_name in SPLITS}
        self.assertEqual(set(result["files"]), expected)
        for split_name, info in result["files"].items():
            path = Path(info["path"])
            self.assertTrue(path.is_file())
            lines = path.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), info["count"])
            self.assertEqual(lines, sorted(lines))
        self.assertEqual(result["total"], 12)
        self.assertEqual(
            sorted(path.name for path in self.state.iterdir()),
            sorted(f"{name}.txt" for name in SPLITS),
        )

        with self.assertRaises(UsageError) as raised:
            write_split_files(split, self.images)
        self.assertEqual(raised.exception.code, "UNSAFE_WRITE")


if __name__ == "__main__":
    unittest.main()
