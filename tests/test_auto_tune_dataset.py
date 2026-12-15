"""auto-tune dataset manifest split tests (read-only, no host, no kernel)."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image

from vision_cli.config import RuntimeConfig
from vision_cli.domains import algo as algo_dom
from vision_cli.errors import UsageError, ValidationError
from vision_cli.experiment_data import build_manifest, split_paths


class DummySession:
    instances = 0

    def __init__(self, *_args, **_kwargs):
        type(self).instances += 1

    @classmethod
    def reset(cls):
        cls.instances = 0

    def open(self):
        return {"session": "dummy"}

    def prepare(self, *_args, **_kwargs):
        return {"prepared": True}

    def close_eval(self):
        return {"deleted": []}

    def close(self):
        return None


class AutoTuneDatasetTests(unittest.TestCase):
    def setUp(self) -> None:
        DummySession.reset()
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / "p").mkdir()
        (self.root / "s").mkdir()
        (self.root / "b" / "Com_dll").mkdir(parents=True)
        self.cfg = RuntimeConfig.load(
            bin_dir=self.root / "b",
            project_dir=self.root / "p",
            state_dir=self.root / "s",
        )
        self.train = self._make_images("train", "train", 2)
        self.validation = self._make_images("validation", "val", 2)
        self.test = self._make_images("test", "test", 2)
        self.manifest = build_manifest(
            [*self.train, *self.validation, *self.test],
            splits={
                **{path: "train" for path in self.train},
                **{path: "validation" for path in self.validation},
                **{path: "test" for path in self.test},
            },
            root=self.root / "data",
        )
        self.manifest_path = self.root / "manifest.json"
        self.manifest_path.write_text(
            json.dumps(self.manifest, ensure_ascii=False), encoding="utf-8"
        )
        self.calls: list[tuple[str, list[str]]] = []

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _make_images(self, folder: str, prefix: str, count: int) -> list[str]:
        directory = self.root / "data" / folder
        directory.mkdir(parents=True)
        paths: list[str] = []
        for index in range(count):
            path = directory / f"{prefix}{index}.bmp"
            Image.new("L", (8, 6), color=60 + index).save(path)
            paths.append(str(path))
        return paths

    def _evaluator(self, *, candidate_id, params, images, **_kwargs):
        image_list = [str(item) for item in images]
        self.calls.append((candidate_id, image_list))
        return (
            {
                "candidate_id": candidate_id,
                "params": dict(params),
                "status": "ok",
                "score": float(len(image_list)) + float(params.get("x", 0)),
                "outputs": {},
                "failure_reason": None,
                "images_evaluated": len(image_list),
                "failed_images": [],
                "per_image": [],
                "aggregate_stats": {},
                "duration_ms": 1.0,
                "term_scores": None,
                "script_terms": None,
            },
            True,
        )

    def _run(self, **kwargs):
        with mock.patch(
            "vision_cli.native_session.NativeSession", DummySession
        ), mock.patch.object(
            algo_dom, "_evaluate_candidate", side_effect=self._evaluator
        ):
            return algo_dom.algo_auto_tune(
                self.cfg,
                "斑点分析工具",
                objective={"metric": "x", "goal": "minimize"},
                wait_ms=10,
                **kwargs,
            )

    def _under(self, paths: list[str], folder: str) -> bool:
        return all(Path(path).parent.name == folder for path in paths)

    def test_manifest_search_validation_and_optional_test(self) -> None:
        res = self._run(
            image=None,
            space={"x": ["1", "2"]},
            dataset_manifest=str(self.manifest_path),
            dataset_test_split="test",
            max_evals=2,
            no_run_record=True,
        )
        self.assertEqual(res.returncode, 0)
        search_calls = [
            images for candidate_id, images in self.calls if candidate_id.startswith("c")
        ]
        self.assertEqual(len(search_calls), 2)
        self.assertTrue(all(self._under(images, "train") for images in search_calls))
        self.assertTrue(
            all(self._under(images, "validation") for cid, images in self.calls if cid == "validation")
        )
        self.assertTrue(
            all(self._under(images, "test") for cid, images in self.calls if cid == "test")
        )
        self.assertEqual(res.data["validation"]["status"], "ok")
        self.assertEqual(res.data["validation"]["images_evaluated"], 2)
        self.assertEqual(res.data["test"]["status"], "ok")
        self.assertEqual(res.data["test"]["images_evaluated"], 2)

        info = res.data["dataset_manifest"]
        self.assertEqual(info["fingerprint"], self.manifest["fingerprint"])
        self.assertEqual(info["dataset_id"], self.manifest["dataset_id"])
        self.assertEqual(info["split_counts"]["train"], 2)
        self.assertEqual(info["split_counts"]["validation"], 2)
        self.assertEqual(info["split_counts"]["test"], 2)
        self.assertEqual(info["search"], {"split": "train", "images": 2, "declared": 2})
        self.assertEqual(info["validation"], {"split": "validation", "images": 2, "declared": 2})
        self.assertEqual(info["test"], {"split": "test", "images": 2, "declared": 2})
        self.assertIsNotNone(res.data["space_fingerprint"])
        # Validation/test preflight summaries are recorded alongside the manifest.
        for name in ("validation_dataset", "test_dataset"):
            summary = res.data[name]
            self.assertEqual(summary["total"], 2)
            self.assertEqual(summary["invalid"], 0)
            self.assertTrue(summary["fingerprint"])
            self.assertEqual(info[name], summary)

    def test_invalid_validation_split_fails_before_session(self) -> None:
        Path(self.validation[0]).unlink()
        with self.assertRaises(ValidationError):
            self._run(
                image=None,
                space={"x": ["1"]},
                dataset_manifest=str(self.manifest_path),
                max_evals=1,
                no_run_record=True,
            )
        self.assertEqual(DummySession.instances, 0)

    def test_invalid_test_split_fails_before_session(self) -> None:
        Path(self.test[0]).unlink()
        with self.assertRaises(ValidationError):
            self._run(
                image=None,
                space={"x": ["1"]},
                dataset_manifest=str(self.manifest_path),
                dataset_test_split="test",
                max_evals=1,
                no_run_record=True,
            )
        self.assertEqual(DummySession.instances, 0)

    def test_allow_invalid_images_keeps_broken_validation_split_visible(self) -> None:
        Path(self.validation[0]).unlink()
        res = self._run(
            image=None,
            space={"x": ["1"]},
            dataset_manifest=str(self.manifest_path),
            max_evals=1,
            allow_invalid_images=True,
            no_run_record=True,
        )
        self.assertEqual(res.returncode, 0)
        summary = res.data["validation_dataset"]
        self.assertEqual(summary["invalid"], 1)
        self.assertEqual(summary["total"], 2)
        self.assertTrue(summary["fingerprint"])
        self.assertEqual(
            res.data["dataset_manifest"]["validation_dataset"], summary
        )

    def test_plan_only_shows_manifest_and_does_not_start_session(self) -> None:
        res = self._run(
            image=None,
            space={"x": ["1", "2"]},
            dataset_manifest=str(self.manifest_path),
            plan_only=True,
            max_evals=2,
            no_run_record=True,
        )
        self.assertEqual(res.returncode, 0)
        self.assertEqual(DummySession.instances, 0)
        self.assertTrue(res.data["plan_only"])
        plan = res.data["plan"]
        self.assertEqual(len(plan["images"]), 2)
        self.assertTrue(self._under(plan["images"], "train"))
        info = plan["dataset_manifest"]
        self.assertEqual(info["fingerprint"], self.manifest["fingerprint"])
        self.assertEqual(info["search"]["split"], "train")
        self.assertEqual(info["validation"]["images"], 2)
        self.assertIsNone(info["test"])
        self.assertIsNone(res.data["test"])

    def test_missing_requested_split_fails_before_session(self) -> None:
        with self.assertRaises(ValidationError):
            self._run(
                image=None,
                space={"x": ["1"]},
                dataset_manifest=str(self.manifest_path),
                dataset_validation_split="missing",
                max_evals=1,
                no_run_record=True,
            )
        with self.assertRaises(ValidationError):
            self._run(
                image=None,
                space={"x": ["1"]},
                dataset_manifest=str(self.manifest_path),
                dataset_search_split="missing",
                max_evals=1,
                no_run_record=True,
            )
        self.assertEqual(DummySession.instances, 0)

    def test_run_record_contains_manifest_fingerprint(self) -> None:
        res = self._run(
            image=None,
            space={"x": ["1", "2"]},
            dataset_manifest=str(self.manifest_path),
            max_evals=2,
            no_run_record=False,
        )
        self.assertEqual(res.returncode, 0)
        run_dir = Path(res.data["run_dir"])
        manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
        args = manifest["args"]
        self.assertEqual(args["space_fingerprint"], res.data["space_fingerprint"])
        self.assertEqual(
            args["dataset_manifest"]["fingerprint"], self.manifest["fingerprint"]
        )
        self.assertEqual(
            args["dataset_manifest"]["dataset_id"], self.manifest["dataset_id"]
        )
        self.assertEqual(args["dataset_manifest"]["split_counts"]["train"], 2)
        self.assertEqual(args["dataset_search_split"], "train")
        self.assertEqual(args["dataset_validation_split"], "validation")
        self.assertIsNone(args["dataset_test_split"])
        self.assertIsNone(res.data["test"])
        self.assertEqual(res.data["validation"]["status"], "ok")

    def test_dataset_files_are_not_modified(self) -> None:
        before = {
            path: Path(path).read_bytes()
            for path in [*self.train, *self.validation, *self.test]
        }
        res = self._run(
            image=None,
            space={"x": ["1"]},
            dataset_manifest=str(self.manifest_path),
            max_evals=1,
            no_run_record=True,
        )
        self.assertEqual(res.returncode, 0)
        for path, content in before.items():
            self.assertEqual(Path(path).read_bytes(), content, path)

    def test_image_or_manifest_required_and_mutually_exclusive(self) -> None:
        with self.assertRaises(UsageError):
            self._run(
                image=None,
                space={"x": ["1"]},
                max_evals=1,
                no_run_record=True,
            )
        with self.assertRaises(UsageError):
            self._run(
                image=self.train[0],
                space={"x": ["1"]},
                dataset_manifest=str(self.manifest_path),
                max_evals=1,
                no_run_record=True,
            )
        with self.assertRaises(UsageError):
            self._run(
                image=None,
                space={"x": ["1"]},
                dataset_manifest=str(self.manifest_path),
                validation_image=self.validation[0],
                max_evals=1,
                no_run_record=True,
            )
        self.assertEqual(DummySession.instances, 0)

    def test_validation_image_compatibility_without_dataset(self) -> None:
        res = self._run(
            image=self.train[0],
            space={"x": ["1"]},
            validation_image=str(self.root / "data" / "validation"),
            max_evals=1,
            no_run_record=True,
        )
        self.assertEqual(res.returncode, 0)
        self.assertEqual(res.data["validation"]["status"], "ok")
        self.assertEqual(res.data["validation"]["images_evaluated"], 2)
        self.assertIsNone(res.data["dataset_manifest"])
        self.assertTrue(
            any(cid == "validation" for cid, _images in self.calls)
        )

    def test_split_paths_are_resolved_from_manifest_root(self) -> None:
        paths = split_paths(self.manifest, "train", require_exists=True)
        self.assertEqual(sorted(Path(path).resolve() for path in paths), sorted(
            Path(path).resolve() for path in self.train
        ))


if __name__ == "__main__":
    unittest.main()
