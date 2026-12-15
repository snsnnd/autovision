"""Auto-tune search tests using a fake warm session (no native kernel needed)."""

from __future__ import annotations

import json
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image

from vision_cli.config import RuntimeConfig
from vision_cli.domains import algo as algo_dom


def write_image(path: Path, *, color: int = 128) -> None:
    """Write a tiny decodable image; extension decides the Pillow format."""
    suffix = path.suffix.lower()
    if suffix in {".jpg", ".jpeg"}:
        Image.new("RGB", (8, 6), color=(color, color, color)).save(path)
    else:
        Image.new("L", (8, 6), color=color).save(path)


class FakeSession:
    instances = 0
    outputs_by_image: dict[str, dict[str, str]] = {}
    outputs_by_param: dict[str, dict[str, str]] = {}
    fail_images: set[str] = set()
    calls: list[dict[str, object]] = []

    def __init__(self, *_args, **_kwargs):
        FakeSession.instances += 1
        self.closed = False
        self.prepared = False

    @classmethod
    def reset(cls):
        cls.instances = 0
        cls.outputs_by_image = {}
        cls.outputs_by_param = {}
        cls.fail_images = set()
        cls.calls = []

    def open(self):
        return {"session": "fake"}

    def prepare(self, algo, **_kwargs):
        self.prepared = True
        return {"prepared": True}

    def run_case(self, *, params, image=None, links=None, **_kwargs):
        image_path = Path(str(image)) if image is not None else None
        entries = (
            sorted(p.name for p in image_path.iterdir() if p.is_file())
            if image_path is not None and image_path.is_dir()
            else []
        )
        # The bridge receives a folder: use the single contained image name when
        # available so per-image output overrides still apply.
        name = entries[0] if len(entries) == 1 else (image_path.name if image_path is not None else "")
        if image_path is not None:
            FakeSession.calls.append({
                "image": str(image_path),
                "is_dir": image_path.is_dir(),
                "entries": entries,
                "links": dict(links or {}),
                "params": dict(params or {}),
            })
        if name in FakeSession.fail_images:
            from vision_cli.errors import RuntimeFailure

            raise RuntimeFailure("fake image failure", details={"code": "BRIDGE_CRASHED"})
        lower = int(float(params.get("二值化下限值", 0)))
        count = 2 if lower == 100 else 1
        outputs = {
            "当前斑点个数": str(count),
            "检测结果": "通过",
            "处理时间(us)": "1200",
        }
        outputs.update(FakeSession.outputs_by_image.get(name, {}))
        outputs.update(
            FakeSession.outputs_by_param.get(str(params.get("二值化下限值", "")), {})
        )
        return {
            "frames_sent": 1,
            "outputs": outputs,
            "shapes": {"standard": None},
            "image": None,
        }

    def close_eval(self):
        return {"deleted": ["a"]}

    def close(self):
        self.closed = True


class AutoTuneTests(unittest.TestCase):
    def setUp(self) -> None:
        FakeSession.reset()
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / "p").mkdir()
        (self.root / "s").mkdir()
        (self.root / "b").mkdir()
        (self.root / "b" / "Com_dll").mkdir()
        self.cfg = RuntimeConfig.load(
            bin_dir=self.root / "b", project_dir=self.root / "p", state_dir=self.root / "s"
        )
        self.image = self.root / "sample.bmp"
        write_image(self.image)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _make_images(self, folder: str, names: list[str]) -> Path:
        directory = self.root / folder
        directory.mkdir()
        for index, name in enumerate(names, start=1):
            write_image(directory / name, color=60 + index)
        return directory

    def _run(self, **kwargs):
        image = kwargs.pop("image", str(self.image))
        algo_type = kwargs.pop("algo_type", "斑点分析工具")
        with mock.patch("vision_cli.native_session.NativeSession", FakeSession):
            return algo_dom.algo_auto_tune(
                self.cfg,
                algo_type,
                image=image,
                wait_ms=10,
                **kwargs,
            )

    def test_grid_search_selects_best_without_images(self) -> None:
        res = self._run(
            space={"二值化下限值": ["80", "100", "120"], "二值化上限值": ["255"]},
            objective={"metric": "当前斑点个数", "goal": "target", "target": 2, "tolerance": 0},
            strategy="grid",
            max_evals=10,
        )
        self.assertEqual(res.returncode, 0)
        self.assertEqual(res.data["candidates_evaluated"], 3)
        self.assertIsNotNone(res.data["best"])
        self.assertEqual(res.data["best"]["params"]["二值化下限值"], "100")
        self.assertEqual(res.data["recommendation"], res.data["best"]["params"])
        self.assertIsNone(res.data["out_dir"])
        self.assertTrue(all(row["image"] is None for row in res.data["results"]))
        self.assertTrue(res.data["best"]["best"])

    def test_constraint_rejection_keeps_rows_but_no_best(self) -> None:
        res = self._run(
            space={"二值化下限值": ["80", "100"]},
            objective={"metric": "当前斑点个数", "goal": "maximize"},
            constraints=[{"metric": "处理时间(us)", "max": 100}],
            strategy="grid",
            max_evals=10,
        )
        self.assertEqual(res.returncode, 1)
        self.assertIsNone(res.data["best"])
        self.assertTrue(all(row["status"] == "rejected_constraint" for row in res.data["results"]))

    def test_apply_write_failure_is_not_reported_as_success(self) -> None:
        from vision_cli.domains import runtime as rt_dom
        from vision_cli.envelope import CommandResult
        from vision_cli.errors import ValidationError

        def fail_write(*_args, **_kwargs):
            raise ValidationError("回读校验失败")

        with mock.patch.object(
            rt_dom, "attr_checkpoint", return_value=CommandResult(data={"checkpoint_id": "cp1"})
        ), mock.patch.object(rt_dom, "attr_set", side_effect=fail_write), mock.patch.object(
            rt_dom, "attr_rollback", return_value=CommandResult(data={"ok": True})
        ):
            res = self._run(
                space={"二值化下限值": ["80", "100"]},
                objective={"metric": "当前斑点个数", "goal": "maximize"},
                apply=True,
                apply_component="斑点分析工具-1",
                no_run_record=True,
            )

        self.assertFalse(res.data["apply"]["applied"])
        self.assertEqual(res.data["apply"]["checkpoint_id"], "cp1")
        self.assertEqual(res.returncode, 4)
        self.assertEqual(res.phase, "validation")
        self.assertTrue(res.partial)
        self.assertIn("写回", res.error or "")

    def test_apply_success_keeps_zero_exit(self) -> None:
        from vision_cli.domains import runtime as rt_dom
        from vision_cli.envelope import CommandResult

        with mock.patch.object(
            rt_dom, "attr_checkpoint", return_value=CommandResult(data={"checkpoint_id": "cp1"})
        ), mock.patch.object(
            rt_dom, "attr_set", return_value=CommandResult(data={"writes": []})
        ):
            res = self._run(
                space={"二值化下限值": ["80", "100"]},
                objective={"metric": "当前斑点个数", "goal": "maximize"},
                apply=True,
                apply_component="斑点分析工具-1",
                no_run_record=True,
            )

        self.assertTrue(res.data["apply"]["applied"])
        self.assertEqual(res.returncode, 0)
        self.assertEqual(res.phase, "ok")
        self.assertIsNone(res.error)

    def test_coordinate_and_random_generators_are_bounded(self) -> None:
        space = {"a": ["1", "2", "3"], "b": ["x", "y"]}
        grid = algo_dom._generate_candidates(dict(space), "grid", 4, 0)
        self.assertEqual(len(grid), 4)
        coord = algo_dom._generate_candidates(dict(space), "coordinate", 3, 0)
        self.assertEqual(len(coord), 3)
        random_rows = algo_dom._generate_candidates(dict(space), "random", 5, 7)
        self.assertEqual(len(random_rows), 5)
        self.assertEqual(len({tuple(sorted(r.items())) for r in random_rows}), 5)

    def test_invalid_space_is_rejected(self) -> None:
        from vision_cli.errors import UsageError

        with self.assertRaises(UsageError):
            self._run(
                space={"a": []},
                objective={"metric": "x", "goal": "target", "target": 1},
            )

    def test_composite_objective_weighted_sum_normalize_and_goals(self) -> None:
        res = self._run(
            space={"二值化下限值": ["100"]},
            objective={
                "aggregate": "weighted_sum",
                "terms": [
                    {
                        "metric": "当前斑点个数",
                        "goal": "target",
                        "target": 2,
                        "tolerance": 0,
                        "weight": 2.0,
                        "normalize": {"min": 0, "max": 10},
                    },
                    {
                        "metric": "处理时间(us)",
                        "goal": "minimize",
                        "weight": 1.0,
                        "normalize": {"min": 1000, "max": 2000},
                    },
                    {
                        "metric": "当前斑点个数",
                        "goal": "maximize",
                        "weight": 1.0,
                        "normalize": {"min": 0, "max": 10},
                    },
                ],
            },
            strategy="grid",
            max_evals=4,
        )
        self.assertEqual(res.returncode, 0)
        self.assertEqual(len(res.data["results"]), 1)
        self.assertEqual(res.data["objective_normalized"]["aggregate"], "weighted_sum")
        best = res.data["best"]
        self.assertIsNotNone(best)
        self.assertAlmostEqual(best["score"], 0.0, places=9)
        terms = best["term_scores"]
        self.assertEqual([t["goal"] for t in terms], ["target", "minimize", "maximize"])
        self.assertAlmostEqual(terms[0]["raw_score"], 0.0)
        self.assertAlmostEqual(terms[0]["normalized_score"], 0.0)
        self.assertAlmostEqual(terms[1]["raw_score"], 1200.0)
        self.assertAlmostEqual(terms[1]["normalized_score"], 0.2)
        self.assertAlmostEqual(terms[2]["raw_score"], -2.0)
        self.assertAlmostEqual(terms[2]["normalized_score"], -0.2)
        self.assertAlmostEqual(sum(t["contribution"] for t in terms), 0.0)

    def test_invalid_composite_objectives_are_rejected(self) -> None:
        from vision_cli.errors import UsageError

        cases = [
            {"aggregate": "weighted_sum", "terms": []},
            {
                "aggregate": "weighted_sum",
                "terms": [{"metric": "x", "goal": "minimize", "weight": 0}],
            },
            {
                "aggregate": "weighted_sum",
                "terms": [{"metric": "x", "goal": "minimize", "weight": -1}],
            },
            {
                "aggregate": "weighted_sum",
                "terms": [
                    {"metric": "x", "goal": "minimize", "normalize": {"min": 5, "max": 5}}
                ],
            },
            {
                "aggregate": "weighted_sum",
                "terms": [{"metric": "x", "goal": "target", "tolerance": 1}],
            },
            {
                "aggregate": "weighted_sum",
                "terms": [{"metric": "x", "goal": "minimize", "weight": float("inf")}],
            },
        ]
        for objective in cases:
            with self.subTest(objective=objective):
                with self.assertRaises(UsageError):
                    self._run(space={"a": ["1"]}, objective=objective)
                self.assertEqual(FakeSession.instances, 0)

    def test_multi_image_mean_and_std_aggregation(self) -> None:
        images = self._make_images("imgs", ["a.bmp", "b.png"])
        FakeSession.outputs_by_image = {
            "a.bmp": {"当前斑点个数": "1", "处理时间(us)": "1000"},
            "b.png": {"当前斑点个数": "3", "处理时间(us)": "3000"},
        }
        res = self._run(
            image=str(images),
            space={"二值化下限值": ["100"]},
            objective={
                "aggregate": "weighted_sum",
                "terms": [
                    {
                        "metric": "当前斑点个数",
                        "goal": "target",
                        "target": 2,
                        "tolerance": 0,
                        "stat": "mean",
                    },
                    {
                        "metric": "当前斑点个数",
                        "goal": "target",
                        "target": 1,
                        "tolerance": 0,
                        "stat": "std",
                    },
                ],
            },
            max_evals=4,
        )
        self.assertEqual(res.returncode, 0)
        self.assertEqual(len(res.data["images"]), 2)
        best = res.data["best"]
        self.assertEqual(best["images_evaluated"], 2)
        self.assertEqual(best["failed_images"], [])
        self.assertEqual(best["outputs"]["当前斑点个数"], "2")
        self.assertEqual(best["outputs"]["检测结果"], "通过")
        self.assertTrue(best["per_image"][0]["image"].endswith("a.bmp"))
        self.assertTrue(best["per_image"][1]["image"].endswith("b.png"))
        stats = best["aggregate_stats"]["当前斑点个数"]
        self.assertAlmostEqual(stats["mean"], 2.0)
        self.assertAlmostEqual(stats["std"], 1.0)
        self.assertAlmostEqual(stats["min"], 1.0)
        self.assertAlmostEqual(stats["max"], 3.0)
        self.assertEqual(stats["count"], 2.0)
        term_values = {t["stat"]: t["value"] for t in best["term_scores"]}
        self.assertAlmostEqual(term_values["mean"], 2.0)
        self.assertAlmostEqual(term_values["std"], 1.0)

    def test_image_limit_limits_directory_images(self) -> None:
        images = self._make_images("limited", ["a.bmp", "b.png", "c.jpg"])
        FakeSession.outputs_by_image = {
            "a.bmp": {"当前斑点个数": "1"},
            "b.png": {"当前斑点个数": "3"},
            "c.jpg": {"当前斑点个数": "9"},
        }
        res = self._run(
            image=str(images),
            space={"二值化下限值": ["100"]},
            objective={"metric": "当前斑点个数", "goal": "target", "target": 2, "tolerance": 0},
            image_limit=2,
            max_evals=2,
        )
        self.assertEqual(res.returncode, 0)
        self.assertEqual(len(res.data["images"]), 2)
        self.assertEqual(res.data["best"]["images_evaluated"], 2)
        self.assertEqual(len(res.data["best"]["per_image"]), 2)
        self.assertEqual(res.data["best"]["outputs"]["当前斑点个数"], "2")

        from vision_cli.errors import UsageError

        with self.assertRaises(UsageError):
            self._run(
                space={"a": ["1"]},
                objective={"metric": "x", "goal": "minimize"},
                image_limit=0,
            )

    def test_multi_image_calls_use_isolated_temp_directories(self) -> None:
        images = self._make_images("isolated", ["a.bmp", "b.png"])
        FakeSession.outputs_by_image = {
            "a.bmp": {"当前斑点个数": "1"},
            "b.png": {"当前斑点个数": "3"},
        }
        res = self._run(
            image=str(images),
            space={"二值化下限值": ["100"]},
            objective={"metric": "当前斑点个数", "goal": "target", "target": 2, "tolerance": 0},
            max_evals=1,
        )
        self.assertEqual(res.returncode, 0)
        calls = FakeSession.calls
        self.assertEqual(len(calls), 2)
        for call, expected_name in zip(calls, ["a.bmp", "b.png"]):
            self.assertTrue(call["is_dir"])
            self.assertEqual(call["entries"], [expected_name])
            self.assertNotEqual(Path(str(call["image"])).resolve(), images.resolve())
            # The per-image staging directory must be removed after the call.
            self.assertFalse(Path(str(call["image"])).exists())
        self.assertEqual(sorted(p.name for p in images.iterdir()), ["a.bmp", "b.png"])

    def test_single_image_keeps_legacy_directory_argument(self) -> None:
        single_dir = self._make_images("single", ["one.bmp"])
        image = single_dir / "one.bmp"
        res = self._run(
            image=str(image),
            space={"二值化下限值": ["100"]},
            objective={"metric": "当前斑点个数", "goal": "target", "target": 2, "tolerance": 0},
            max_evals=1,
        )
        self.assertEqual(res.returncode, 0)
        self.assertEqual(len(FakeSession.calls), 1)
        call = FakeSession.calls[0]
        self.assertTrue(call["is_dir"])
        self.assertEqual(call["entries"], ["one.bmp"])
        self.assertEqual(Path(str(call["image"])).resolve(), single_dir.resolve())
        self.assertTrue(single_dir.exists())

    def test_plan_only_does_not_create_session(self) -> None:
        images = self._make_images("plan", ["a.bmp", "b.png"])
        res = self._run(
            image=str(images),
            space={"二值化下限值": ["80", "100"]},
            objective={
                "aggregate": "weighted_sum",
                "terms": [{"metric": "当前斑点个数", "goal": "minimize"}],
            },
            strategy="grid",
            max_evals=10,
            plan_only=True,
        )
        self.assertEqual(res.returncode, 0)
        self.assertEqual(FakeSession.instances, 0)
        self.assertTrue(res.data["plan_only"])
        self.assertEqual(res.data["results"], [])
        self.assertIsNone(res.data["best"])
        self.assertIsNone(res.data["recommendation"])
        self.assertEqual(res.data["candidates_evaluated"], 0)
        plan = res.data["plan"]
        self.assertEqual(len(plan["images"]), 2)
        self.assertEqual(plan["candidates_count"], 2)
        self.assertEqual(plan["estimated_candidates"], 2)
        self.assertEqual(plan["objective"]["aggregate"], "weighted_sum")
        self.assertEqual(plan["objective"]["terms"][0]["stat"], "mean")
        self.assertEqual(plan["objective"]["terms"][0]["weight"], 1.0)
        self.assertEqual(plan["strategy"], "grid")
        self.assertEqual(plan["max_evals"], 10)
        self.assertEqual(plan["constraints"], [])

    def test_validation_image_evaluates_best(self) -> None:
        train = self._make_images("train", ["train.bmp"])
        val = self._make_images("val", ["v1.bmp", "v2.png"])
        FakeSession.outputs_by_image = {
            "v1.bmp": {"当前斑点个数": "2"},
            "v2.png": {"当前斑点个数": "2"},
        }
        res = self._run(
            image=str(train),
            space={"二值化下限值": ["80", "100"]},
            objective={"metric": "当前斑点个数", "goal": "target", "target": 2, "tolerance": 0},
            validation_image=str(val),
            max_evals=4,
        )
        self.assertEqual(res.returncode, 0)
        self.assertIsNotNone(res.data["best"])
        validation = res.data["validation"]
        self.assertIsNotNone(validation)
        self.assertEqual(validation["status"], "ok")
        self.assertAlmostEqual(validation["score"], 0.0)
        self.assertEqual(validation["images_evaluated"], 2)
        self.assertEqual(len(validation["per_image"]), 2)
        self.assertEqual(validation["outputs"]["当前斑点个数"], "2")

    def test_validation_failure_keeps_search_best(self) -> None:
        train = self._make_images("train_fail", ["train.bmp"])
        val = self._make_images("val_fail", ["v.bmp"])
        FakeSession.fail_images = {"v.bmp"}
        res = self._run(
            image=str(train),
            space={"二值化下限值": ["100"]},
            objective={"metric": "当前斑点个数", "goal": "target", "target": 2, "tolerance": 0},
            validation_image=str(val),
            max_evals=2,
        )
        self.assertEqual(res.returncode, 0)
        self.assertIsNotNone(res.data["best"])
        self.assertEqual(res.data["best"]["params"]["二值化下限值"], "100")
        self.assertEqual(res.data["validation"]["status"], "failed")
        self.assertIsNone(res.data["validation"]["score"])
        self.assertIn("failure_reason", res.data["validation"])

    def test_expression_objective_composes_multiple_functions(self) -> None:
        res = self._run(
            space={"二值化下限值": ["80", "100", "120"], "二值化上限值": ["255"]},
            objective={
                "expression": (
                    "0.7*target_diff(metric('当前斑点个数'),2,0)"
                    "+0.3*normalize(metric('处理时间(us)'),0,2000)"
                )
            },
            strategy="grid",
            max_evals=10,
        )
        self.assertEqual(res.returncode, 0)
        self.assertEqual(res.data["best"]["params"]["二值化下限值"], "100")
        self.assertAlmostEqual(res.data["best"]["score"], 0.18)
        self.assertIn("expression", res.data["best"]["term_scores"][0])

    def test_expression_rejects_arbitrary_code_and_mixing(self) -> None:
        from vision_cli.errors import UsageError

        for objective in (
            {"expression": "__import__('os').system('x')"},
            {"expression": "metric('当前斑点个数').real"},
            {"expression": "metric('当前斑点个数')", "metric": "当前斑点个数"},
        ):
            with self.subTest(objective=objective), self.assertRaises(UsageError):
                self._run(
                    space={"二值化下限值": ["100"]},
                    objective=objective,
                )

    def test_expression_plan_only_does_not_start_session(self) -> None:
        before = FakeSession.instances
        res = self._run(
            space={"二值化下限值": ["100"]},
            objective={"expression": "metric('当前斑点个数')"},
            plan_only=True,
        )
        self.assertEqual(res.returncode, 0)
        self.assertTrue(res.data["plan_only"])
        self.assertEqual(FakeSession.instances, before)

    def _write_script(self, name: str, body: str) -> Path:
        path = self.root / name
        path.write_text(textwrap.dedent(body), encoding="utf-8")
        return path

    def test_script_objective_scores_candidates(self) -> None:
        script = self._write_script(
            "score.py",
            """
            import json
            import sys

            payload = json.load(sys.stdin)
            if payload.get("args", {}).get("expected") != "ok":
                sys.exit(3)
            if not isinstance(payload.get("stats"), dict):
                sys.exit(4)
            if not isinstance(payload.get("images"), list) or not payload["images"]:
                sys.exit(5)
            count = float(payload["outputs"]["当前斑点个数"])
            print(json.dumps({"score": abs(count - 2), "terms": {"count": count}}))
            """,
        )
        res = self._run(
            space={"二值化下限值": ["80", "100", "120"]},
            objective={
                "script": str(script),
                "timeout_seconds": 2,
                "args": {"expected": "ok"},
            },
            strategy="grid",
            max_evals=10,
        )
        self.assertEqual(res.returncode, 0)
        normalized = res.data["objective_normalized"]
        self.assertEqual(normalized["aggregate"], "script")
        self.assertEqual(normalized["script"], str(script.resolve()))
        self.assertEqual(normalized["timeout_seconds"], 2.0)
        self.assertEqual(normalized["args"], {"expected": "ok"})
        self.assertEqual(res.data["best"]["params"]["二值化下限值"], "100")
        self.assertAlmostEqual(res.data["best"]["score"], 0.0)
        self.assertEqual(res.data["best"]["script_terms"], {"count": 2.0})
        self.assertEqual(res.data["best"]["term_scores"][0]["script"], str(script.resolve()))

    def test_script_failures_mark_candidate_invalid_without_crashing(self) -> None:
        cases = {
            "timeout.py": (
                "import time\ntime.sleep(5)\n",
                0.2,
                "script_timeout",
            ),
            "exit.py": (
                "import sys\nsys.exit(7)\n",
                2,
                "script_exit_code:7",
            ),
            "badjson.py": (
                "print('not json')\n",
                2,
                "script_invalid_json",
            ),
            "infinite.py": (
                "import json\nprint(json.dumps({'score': float('inf')}))\n",
                2,
                "script_non_finite",
            ),
            "wrongtype.py": (
                "import json\nprint(json.dumps({'score': 'high'}))\n",
                2,
                "script_invalid_output",
            ),
        }
        for name, (body, timeout, expected) in cases.items():
            with self.subTest(name=name):
                FakeSession.reset()
                script = self._write_script(name, body)
                res = self._run(
                    space={"二值化下限值": ["100"]},
                    objective={"script": str(script), "timeout_seconds": timeout},
                    max_evals=1,
                )
                self.assertEqual(res.returncode, 1)
                self.assertIsNone(res.data["best"])
                row = res.data["results"][0]
                self.assertEqual(row["status"], "invalid_output")
                self.assertIn(expected, row["failure_reason"])

    def test_script_objective_mutual_exclusion_and_validation(self) -> None:
        from vision_cli.errors import UsageError

        script = self._write_script("fine.py", "print('{\"score\": 0}')\n")
        cases = [
            {"script": str(script), "expression": "metric('x')"},
            {"script": str(script), "terms": [{"metric": "x", "goal": "minimize"}]},
            {"script": str(script), "metric": "x"},
            {"script": str(script), "aggregate": "weighted_sum"},
            {"script": str(script), "pareto": True},
            {"script": str(script), "timeout_seconds": 0},
            {"script": str(script), "timeout_seconds": -1},
            {"script": str(script), "args": ["not-a-dict"]},
            {"script": str(self.root / "missing.py")},
        ]
        for objective in cases:
            with self.subTest(objective=objective):
                with self.assertRaises(UsageError):
                    self._run(space={"a": ["1"]}, objective=objective)
                self.assertEqual(FakeSession.instances, 0)

    def test_pareto_front_marks_dominated_candidates(self) -> None:
        FakeSession.outputs_by_param = {
            "80": {"当前斑点个数": "1", "处理时间(us)": "2000"},
            "100": {"当前斑点个数": "2", "处理时间(us)": "2000"},
            "120": {"当前斑点个数": "1", "处理时间(us)": "1000"},
        }
        res = self._run(
            space={"二值化下限值": ["80", "100", "120"]},
            objective={
                "aggregate": "weighted_sum",
                "pareto": True,
                "terms": [
                    {"metric": "当前斑点个数", "goal": "target", "target": 2, "tolerance": 0},
                    {"metric": "处理时间(us)", "goal": "minimize"},
                ],
            },
            strategy="grid",
            max_evals=10,
        )
        self.assertEqual(res.returncode, 0)
        self.assertTrue(res.data["pareto_enabled"])
        # c002 dominates c001; c002 and c003 are mutually non-dominated.
        self.assertEqual(res.data["pareto_front"], ["c002", "c003"])
        by_id = {row["candidate_id"]: row for row in res.data["results"]}
        self.assertEqual(by_id["c002"]["pareto_rank"], 1)
        self.assertFalse(by_id["c002"]["dominated"])
        self.assertEqual(by_id["c003"]["pareto_rank"], 1)
        self.assertFalse(by_id["c003"]["dominated"])
        self.assertEqual(by_id["c001"]["pareto_rank"], 2)
        self.assertTrue(by_id["c001"]["dominated"])
        # Pareto reporting must not change the weighted-total "best" semantics.
        self.assertEqual(res.data["best"]["candidate_id"], "c003")

    def test_invalid_pareto_configuration_is_rejected(self) -> None:
        from vision_cli.errors import UsageError

        for objective in (
            {
                "aggregate": "weighted_sum",
                "pareto": "yes",
                "terms": [{"metric": "x", "goal": "minimize"}],
            },
            {"expression": "metric('x')", "pareto": True},
        ):
            with self.subTest(objective=objective), self.assertRaises(UsageError):
                self._run(space={"a": ["1"]}, objective=objective)
            self.assertEqual(FakeSession.instances, 0)

    def test_plan_only_validates_script_without_executing(self) -> None:
        marker = self.root / "executed.txt"
        script = self._write_script(
            "marker.py",
            f"""
            from pathlib import Path

            Path({str(marker)!r}).write_text("ran", encoding="utf-8")
            print('{{"score": 0}}')
            """,
        )
        res = self._run(
            space={"二值化下限值": ["100"]},
            objective={"script": str(script), "timeout_seconds": 1},
            plan_only=True,
        )
        self.assertEqual(res.returncode, 0)
        self.assertTrue(res.data["plan_only"])
        self.assertFalse(marker.exists())
        self.assertEqual(FakeSession.instances, 0)
        normalized = res.data["objective_normalized"]
        self.assertEqual(normalized["aggregate"], "script")
        self.assertEqual(normalized["script"], str(script.resolve()))
        self.assertEqual(normalized["timeout_seconds"], 1.0)
        self.assertEqual(res.data["pareto_front"], [])

    def test_plan_only_validates_pareto_configuration(self) -> None:
        res = self._run(
            space={"二值化下限值": ["100"]},
            objective={
                "aggregate": "weighted_sum",
                "pareto": True,
                "terms": [{"metric": "当前斑点个数", "goal": "minimize"}],
            },
            plan_only=True,
        )
        self.assertEqual(res.returncode, 0)
        self.assertTrue(res.data["plan_only"])
        self.assertTrue(res.data["pareto_enabled"])
        self.assertTrue(res.data["plan"]["pareto"])
        self.assertTrue(res.data["plan"]["objective"]["pareto"])
        self.assertEqual(res.data["pareto_front"], [])
        self.assertEqual(FakeSession.instances, 0)

    def test_explicit_links_roi_and_fixed_params_reach_session(self) -> None:
        res = self._run(
            space={"二值化下限值": ["100"]},
            objective={"metric": "当前斑点个数", "goal": "target", "target": 2},
            links={"输入图像": "相机-1.输出图像"},
            roi="(5,6),(50,60)",
            params=["二值化上限值=255"],
            max_evals=1,
        )
        self.assertEqual(res.returncode, 0)
        self.assertEqual(res.data["links"], {"输入图像": "相机-1.输出图像"})
        self.assertEqual(res.data["base_params"], {"二值化上限值": "255"})
        self.assertEqual(res.data["roi"], "(5,6),(50,60)")
        call = FakeSession.calls[0]
        self.assertEqual(call["links"], {"输入图像": "相机-1.输出图像"})
        self.assertEqual(call["params"]["二值化上限值"], "255")
        self.assertEqual(call["params"]["区域位置"], "(5,6),(50,60)")

    def test_component_context_resolves_algo_links_and_roi(self) -> None:
        (self.root / "p" / "demo.xml").write_text(
            """<?xml version="1.0" encoding="utf-8"?>
<Project>
<Component name="斑点分析工具-1" type="1">
<区域位置 type="1"><Val>(10,20),(100,200)</Val></区域位置>
<二值化下限值 type="1"><Val>80</Val><LinkAttr>预处理-1.输出图像</LinkAttr></二值化下限值>
<二值化上限值 type="1"><Val>255</Val></二值化上限值>
</Component>
</Project>
""",
            encoding="utf-8",
        )
        res = self._run(
            space={"二值化下限值": ["100"]},
            objective={"metric": "当前斑点个数", "goal": "target", "target": 2},
            component="斑点分析工具-1",
            project="demo",
            max_evals=1,
        )
        self.assertEqual(res.returncode, 0)
        self.assertEqual(res.data["algo"], "斑点分析工具")
        self.assertEqual(res.data["component"], "斑点分析工具-1")
        self.assertEqual(res.data["links"], {"二值化下限值": "预处理-1.输出图像"})
        self.assertEqual(res.data["context"]["roi"], "(10,20),(100,200)")
        call = FakeSession.calls[0]
        self.assertEqual(call["links"], {"二值化下限值": "预处理-1.输出图像"})
        self.assertEqual(call["params"]["区域位置"], "(10,20),(100,200)")

    def test_component_context_can_supply_algo_type(self) -> None:
        (self.root / "p" / "demo.xml").write_text(
            """<?xml version="1.0" encoding="utf-8"?>
<Project>
<Component name="斑点分析工具-1" type="1">
<区域位置 type="1"><Val>(0,0),(10,10)</Val></区域位置>
</Component>
</Project>
""",
            encoding="utf-8",
        )
        with mock.patch("vision_cli.native_session.NativeSession", FakeSession):
            res = algo_dom.algo_auto_tune(
                self.cfg,
                None,
                image=str(self.image),
                space={"二值化下限值": ["100"]},
                objective={"metric": "当前斑点个数", "goal": "target", "target": 2},
                component="斑点分析工具-1",
                project="demo",
                wait_ms=10,
                max_evals=1,
            )
        self.assertEqual(res.returncode, 0)
        self.assertEqual(res.data["algo"], "斑点分析工具")

    def test_component_context_rejects_mismatched_algo_type(self) -> None:
        (self.root / "p" / "demo.xml").write_text(
            """<?xml version="1.0" encoding="utf-8"?>
<Project>
<Component name="斑点分析工具-1" type="1">
<区域位置 type="1"><Val>(0,0),(10,10)</Val></区域位置>
</Component>
</Project>
""",
            encoding="utf-8",
        )
        from vision_cli.errors import UsageError

        with self.assertRaises(UsageError):
            self._run(
                space={"二值化下限值": ["100"]},
                objective={"metric": "当前斑点个数", "goal": "target", "target": 2},
                algo_type="颜色统计工具",
                component="斑点分析工具-1",
                project="demo",
                max_evals=1,
            )

    def test_invalid_image_preflight_fails_before_session(self) -> None:
        from vision_cli.errors import ValidationError

        broken = self.root / "broken.bmp"
        broken.write_bytes(b"not an image")
        with self.assertRaises(ValidationError) as ctx:
            self._run(
                image=str(broken),
                space={"二值化下限值": ["100"]},
                objective={"metric": "当前斑点个数", "goal": "minimize"},
                max_evals=1,
            )
        self.assertEqual(FakeSession.instances, 0)
        self.assertIn("图像预检失败", str(ctx.exception))
        dataset = ctx.exception.details.get("dataset") or {}
        self.assertEqual(dataset["invalid"], 1)
        self.assertFalse(dataset["images"][0]["ok"])

    def test_allow_invalid_images_continues_and_reports_dataset(self) -> None:
        broken = self.root / "broken_ok.bmp"
        broken.write_bytes(b"still not an image")
        res = self._run(
            image=str(broken),
            space={"二值化下限值": ["100"]},
            objective={"metric": "当前斑点个数", "goal": "minimize"},
            max_evals=1,
            allow_invalid_images=True,
        )
        self.assertEqual(res.returncode, 0)
        self.assertEqual(res.data["dataset"]["invalid"], 1)
        self.assertEqual(res.data["dataset"]["valid"], 0)
        self.assertEqual(len(FakeSession.calls), 1)

    def test_duplicate_hashes_are_reported_not_fatal(self) -> None:
        duplicates = self.root / "dups"
        duplicates.mkdir()
        write_image(duplicates / "a.bmp", color=99)
        write_image(duplicates / "b.bmp", color=99)
        res = self._run(
            image=str(duplicates),
            space={"二值化下限值": ["100"]},
            objective={"metric": "当前斑点个数", "goal": "minimize"},
            max_evals=1,
        )
        self.assertEqual(res.returncode, 0)
        dataset = res.data["dataset"]
        self.assertEqual(dataset["valid"], 2)
        self.assertEqual(dataset["invalid"], 0)
        self.assertEqual(dataset["duplicates"], 1)
        self.assertEqual(dataset["images"][1]["duplicate_of"], dataset["images"][0]["path"])
        self.assertEqual(len(dataset["images"][0]["sha256"]), 64)

    def test_run_record_files_and_metrics(self) -> None:
        res = self._run(
            space={"二值化下限值": ["80", "100"]},
            objective={"metric": "当前斑点个数", "goal": "target", "target": 2, "tolerance": 0},
            max_evals=4,
        )
        self.assertEqual(res.returncode, 0)
        run_id = res.data["run_id"]
        run_dir = Path(res.data["run_dir"])
        self.assertIsNotNone(run_id)
        self.assertEqual(run_dir.name, run_id)
        self.assertTrue((run_dir / "manifest.json").is_file())
        self.assertTrue((run_dir / "report.json").is_file())
        self.assertTrue((run_dir / "command.txt").is_file())

        manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["kind"], "auto-tune")
        self.assertEqual(manifest["run_id"], run_id)
        self.assertEqual(manifest["algo"], "斑点分析工具")
        self.assertEqual(manifest["seed"], 0)
        self.assertEqual(manifest["images"][0]["sha256"], res.data["dataset"]["images"][0]["sha256"])
        self.assertTrue(manifest["command"])

        report = json.loads((run_dir / "report.json").read_text(encoding="utf-8"))
        metrics = report["metrics"]
        self.assertEqual(metrics["candidates"], 2)
        self.assertGreaterEqual(metrics["valid"], 1)
        self.assertIsNotNone(metrics["best_score"])
        self.assertIsNotNone(metrics["best_candidate_ms"])
        self.assertGreaterEqual(metrics["mean_candidate_ms"], 0.0)
        self.assertIn("total_candidate_ms", metrics)
        self.assertEqual(len(report["results"]), 2)

    def test_run_record_directories_are_never_reused(self) -> None:
        kwargs = dict(
            space={"二值化下限值": ["100"]},
            objective={"metric": "当前斑点个数", "goal": "minimize"},
            max_evals=1,
        )
        first = self._run(**kwargs)
        second = self._run(**kwargs)
        self.assertNotEqual(first.data["run_id"], second.data["run_id"])
        self.assertNotEqual(first.data["run_dir"], second.data["run_dir"])
        self.assertTrue(Path(first.data["run_dir"]).is_dir())
        self.assertTrue(Path(second.data["run_dir"]).is_dir())

    def test_no_run_record_suppresses_writes(self) -> None:
        res = self._run(
            space={"二值化下限值": ["100"]},
            objective={"metric": "当前斑点个数", "goal": "minimize"},
            max_evals=1,
            no_run_record=True,
        )
        self.assertEqual(res.returncode, 0)
        self.assertIsNone(res.data["run_id"])
        self.assertIsNone(res.data["run_dir"])
        runs_dir = self.cfg.state_dir / "tune_runs"
        self.assertFalse(runs_dir.exists() and any(runs_dir.iterdir()))

    def test_plan_only_includes_dataset_and_records_run(self) -> None:
        images = self._make_images("plan_ds", ["a.bmp", "b.png"])
        res = self._run(
            image=str(images),
            space={"二值化下限值": ["80", "100"]},
            objective={"metric": "当前斑点个数", "goal": "minimize"},
            plan_only=True,
        )
        self.assertEqual(res.returncode, 0)
        self.assertEqual(res.data["dataset"]["total"], 2)
        self.assertEqual(res.data["plan"]["dataset"]["valid"], 2)
        self.assertIsNotNone(res.data["run_id"])
        run_dir = Path(res.data["run_dir"])
        manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["status"], "plan_only")


class BenchRunRecordTests(unittest.TestCase):
    def setUp(self) -> None:
        FakeSession.reset()
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / "p").mkdir()
        (self.root / "s").mkdir()
        (self.root / "b").mkdir()
        (self.root / "b" / "Com_dll").mkdir()
        self.cfg = RuntimeConfig.load(
            bin_dir=self.root / "b", project_dir=self.root / "p", state_dir=self.root / "s"
        )
        self.image = self.root / "bench.bmp"
        write_image(self.image)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _bench(self, **kwargs):
        with mock.patch("vision_cli.native_session.NativeSession", FakeSession):
            return algo_dom.algo_bench(
                self.cfg,
                "斑点分析工具",
                image=kwargs.pop("image", str(self.image)),
                wait_ms=10,
                timeout=5.0,
                **kwargs,
            )

    def test_bench_writes_run_record_with_case_durations(self) -> None:
        res = self._bench(sweep="二值化下限值=80,100")
        self.assertEqual(res.returncode, 0, msg=json.dumps(res.data, ensure_ascii=False))
        self.assertEqual(len(res.data["results"]), 2)
        self.assertEqual(res.data["dataset"]["valid"], 1)
        run_dir = Path(res.data["run_dir"])
        manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
        report = json.loads((run_dir / "report.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["kind"], "bench")
        self.assertEqual(manifest["images"][0]["path"], str(self.image.resolve()))
        metrics = report["metrics"]
        self.assertEqual(metrics["cases"], 2)
        self.assertEqual(metrics["ok"], 2)
        self.assertEqual(metrics["failed"], 0)
        self.assertEqual(len(metrics["case_durations_ms"]), 2)
        self.assertEqual(len(report["results"]), 2)

    def test_bench_invalid_image_preflight(self) -> None:
        from vision_cli.errors import ValidationError

        broken = self.root / "broken.bmp"
        broken.write_bytes(b"nope")
        with self.assertRaises(ValidationError):
            self._bench(image=str(broken))
        self.assertEqual(FakeSession.instances, 0)

        allowed = self._bench(image=str(broken), allow_invalid_images=True)
        self.assertEqual(allowed.returncode, 0)
        self.assertEqual(allowed.data["dataset"]["invalid"], 1)

    def test_bench_no_run_record(self) -> None:
        res = self._bench(no_run_record=True)
        self.assertEqual(res.returncode, 0)
        self.assertIsNone(res.data["run_id"])
        self.assertIsNone(res.data["run_dir"])
        runs_dir = self.cfg.state_dir / "tune_runs"
        self.assertFalse(runs_dir.exists() and any(runs_dir.iterdir()))


if __name__ == "__main__":
    unittest.main()
