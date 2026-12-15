"""CLI contracts for the L5 ``experiment`` domain."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from vision_cli import command_registry
from vision_cli.cli import build_parser
from vision_cli.config import RuntimeConfig
from vision_cli.domains import experiment


def _subparser(parser, path: tuple[str, ...]):
    node = parser
    for token in path:
        sub = next(
            action for action in node._actions if action.__class__.__name__ == "_SubParsersAction"
        )
        node = sub.choices[token]
    return node


def _write_image(path: Path, color: int) -> Path:
    try:
        from PIL import Image
    except ImportError:  # pragma: no cover
        raise unittest.SkipTest("Pillow is required")
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("L", (8, 6), color=color).save(path)
    return path


class ExperimentCliTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.images = self.root / "images"
        self.state = self.root / "state"
        self.cfg = RuntimeConfig.load(
            bin_dir=self.root / "bin",
            project_dir=self.root / "projects",
            state_dir=self.state,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_parser_and_registry_exactness(self) -> None:
        parser = build_parser()
        command_registry.validate_parser_registry(parser)
        expected = {
            ("experiment", "dataset", "build"): "experiment.dataset_build",
            ("experiment", "dataset", "validate"): "experiment.dataset_validate",
            ("experiment", "dataset", "split"): "experiment.dataset_split",
            ("experiment", "dataset", "coverage"): "experiment.dataset_coverage",
            ("experiment", "dataset", "leakage"): "experiment.dataset_leakage",
            ("experiment", "study", "create"): "experiment.study_create",
            ("experiment", "study", "list"): "experiment.study_list",
            ("experiment", "study", "show"): "experiment.study_show",
            ("experiment", "study", "update"): "experiment.study_update",
            ("experiment", "trial", "add"): "experiment.trial_add",
            ("experiment", "trial", "link"): "experiment.trial_link",
            ("experiment", "trial", "list"): "experiment.trial_list",
            ("experiment", "lineage"): "experiment.lineage",
            ("experiment", "decision"): "experiment.decision",
            ("experiment", "drift"): "experiment.drift",
            ("experiment", "transfer"): "experiment.transfer",
            ("experiment", "trigger", "evaluate"): "experiment.trigger_evaluate",
            ("experiment", "trigger", "list"): "experiment.trigger_list",
        }
        for path, operation in expected.items():
            with self.subTest(operation=operation):
                node = _subparser(parser, path)
                self.assertEqual(node.get_default("op"), operation)
                spec = command_registry.get_command_spec(operation)
                self.assertEqual(spec.command, path)
                self.assertFalse(spec.capability.requires_host)
                self.assertFalse(spec.capability.requires_native)
                self.assertTrue(spec.capability.supports_direct)
                self.assertTrue(spec.capability.supports_daemon)
                json.dumps(spec.to_dict(), ensure_ascii=False)
        self.assertFalse(command_registry.get_command_spec("experiment.dataset_build").supports_apply)
        self.assertTrue(command_registry.get_command_spec("experiment.dataset_build").mutating)
        self.assertEqual(
            command_registry.get_command_spec("experiment.dataset_build").effect_tier,
            "applied_to_disk",
        )
        trigger_eval = _subparser(parser, ("experiment", "trigger", "evaluate"))
        self.assertTrue({"records", "from_buffer", "project"} <= {a.dest for a in trigger_eval._actions})

    def test_dataset_build_validate_coverage_and_leakage(self) -> None:
        paths = [
            _write_image(self.images / f"img_{index}.bmp", 20 + index * 10)
            for index in range(6)
        ]
        sidecar = self.root / "labels.json"
        sidecar.write_text(
            json.dumps(
                {
                    "labels": {str(path): ("OK" if index % 2 == 0 else "NG") for index, path in enumerate(paths)},
                    "metadata": {str(path): {"station": f"S{index % 2}"} for index, path in enumerate(paths)},
                }
            ),
            encoding="utf-8",
        )
        out = self.root / "manifest.json"
        built = experiment.dataset_build(
            self.cfg,
            images=[str(path) for path in paths],
            sidecar=str(sidecar),
            root=str(self.images),
            split="train=0.6,validation=0.2,test=0.2",
            seed=3,
            stratify=["label"],
            out=str(out),
        )
        self.assertTrue(out.is_file())
        self.assertIn("counts", built.data)
        self.assertIn("write", built.data)
        self.assertEqual(built.data["split_strategy"]["seed"], 3)

        validated = experiment.dataset_validate(self.cfg, str(out), root=str(self.images))
        self.assertEqual(validated.returncode, 0, validated.data)
        self.assertTrue(validated.data["ok"])

        coverage = experiment.dataset_coverage(self.cfg, str(out))
        self.assertEqual(coverage.data["total"], 6)
        self.assertIn("by_split", coverage.data)

        leakage = experiment.dataset_leakage(self.cfg, str(out))
        self.assertTrue(leakage.data["ok"])
        self.assertEqual(leakage.data["leakage_count"], 0)

    def test_study_trial_and_lineage(self) -> None:
        study = experiment.study_create(
            self.cfg,
            name="smoke",
            project="Demo",
            algorithm="Blob",
            tags=["unit"],
        )
        study_id = study.data["id"]
        listed = experiment.study_list(self.cfg)
        self.assertEqual(listed.data["count"], 1)
        shown = experiment.study_show(self.cfg, study_id)
        self.assertEqual(shown.data["name"], "smoke")

        first = experiment.trial_add(
            self.cfg, study_id, run_id="run-a", status="succeeded",
            params={"threshold": 10},
        )
        second = experiment.trial_add(
            self.cfg, study_id, run_id="run-b", status="succeeded",
            parent_id=first.data["id"],
        )
        trials = experiment.trial_list(self.cfg, study_id)
        self.assertEqual(trials.data["count"], 2)
        linked = experiment.trial_link(
            self.cfg, study_id, "run-c", trial_id=second.data["id"]
        )
        self.assertEqual(linked.data["run_id"], "run-c")
        lineage = experiment.lineage(self.cfg, study_id)
        self.assertEqual(lineage.data["trial_count"], 2)
        self.assertEqual(lineage.data["children"][first.data["id"]], [second.data["id"]])

    def test_drift_and_trigger_record_only(self) -> None:
        baseline = [
            {"capture_id": f"b-{i}", "status": "ok" if i % 10 else "ng",
             "captured_at": 1000.0 + i, "metrics": {"score": float(i % 5)}}
            for i in range(60)
        ]
        recent = [
            {"capture_id": f"r-{i}", "status": "ok",
             "captured_at": 2000.0 + i, "metrics": {"score": float(i % 5)}}
            for i in range(30)
        ]
        base_path = self.root / "baseline.json"
        recent_path = self.root / "recent.json"
        base_path.write_text(json.dumps(baseline), encoding="utf-8")
        recent_path.write_text(json.dumps(recent), encoding="utf-8")
        report = experiment.drift_check(
            self.cfg,
            baseline=str(base_path),
            recent=str(recent_path),
            min_baseline_samples=20,
            min_recent_samples=20,
        )
        self.assertIn(report.data["verdict"], {"stable", "watch", "drift", "insufficient_data"})
        self.assertIsInstance(report.data["retune_suggested"], bool)

        records = [
            {"capture_id": f"n-{i}", "status": "ng" if i < 5 else "ok",
             "captured_at": 3000.0 + i, "metrics": {"score": 1.0}}
            for i in range(10)
        ]
        records_path = self.root / "records.json"
        records_path.write_text(json.dumps(records), encoding="utf-8")
        triggered = experiment.trigger_evaluate(
            self.cfg, project="Demo", records=str(records_path),
            min_samples=5, ng_rate_threshold=0.05,
        )
        self.assertTrue(triggered.data["triggered"])
        self.assertEqual(triggered.data["triggers"][0]["kind"], "retune_trigger")
        listed = experiment.trigger_list(self.cfg, project="Demo")
        self.assertEqual(listed.data["count"], 1)

        from vision_cli.buffer_store import RingBufferStore

        store = RingBufferStore(self.cfg, "BufferDemo")
        for index in range(5):
            store.ingest(
                image_bytes_data=b"\xff\xd8\xff\xd9",
                image_ext=".jpg",
                status="ng",
                captured_at=4000.0 + index,
                metrics={"score": 1.0},
            )
        from_buffer = experiment.trigger_evaluate(
            self.cfg, project="BufferDemo", from_buffer="BufferDemo",
            min_samples=5, ng_rate_threshold=0.5,
        )
        self.assertTrue(from_buffer.data["triggered"])
        self.assertEqual(from_buffer.data["triggers"][0]["project"], "BufferDemo")


if __name__ == "__main__":
    unittest.main()
