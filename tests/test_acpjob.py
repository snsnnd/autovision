import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mvpcli import acpjob


class AcpJobTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="visioncli_acpjob_")
        self.addCleanup(temporary.cleanup)
        self.jobs = Path(temporary.name) / "jobs"
        redirect = patch.object(acpjob, "JOBS_DIR", self.jobs)
        redirect.start()
        self.addCleanup(redirect.stop)

    def create_at(self, job_id, kind, mtime):
        with patch.object(acpjob, "new_id", return_value=job_id):
            job = acpjob.create(kind)
        os.utime(acpjob.path_of(job_id), (mtime, mtime))
        return job

    def test_create_persists_defaults_and_unicode_metadata(self):
        job = acpjob.create("train", algorithm="检测模型", project="中文工程")
        self.assertEqual(acpjob.load(job["id"]), job)
        self.assertEqual(job["state"], "pending")
        self.assertEqual(job["kind"], "train")
        self.assertEqual(job["algorithm"], "检测模型")
        self.assertEqual(job["project"], "中文工程")
        for field in ("progress", "result", "error"):
            self.assertIsNone(job[field])
        for field in ("created_at", "updated_at"):
            self.assertRegex(job[field], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}$")
        raw = acpjob.path_of(job["id"]).read_bytes()
        self.assertEqual(json.loads(raw.decode("utf-8")), job)

    def test_patch_updates_fields_and_preserves_metadata(self):
        job = acpjob.create("eval", project="fixture")
        changed = acpjob.patch(job["id"], state="done", progress=100,
                               result={"score": 0.95})
        self.assertEqual(changed["state"], "done")
        self.assertEqual(changed["progress"], 100)
        self.assertEqual(changed["result"], {"score": 0.95})
        self.assertEqual(changed["project"], "fixture")
        self.assertEqual(changed["created_at"], job["created_at"])
        self.assertEqual(acpjob.load(job["id"]), changed)

    def test_patch_missing_job_does_not_create_files(self):
        self.assertIsNone(acpjob.patch("missing", state="done"))
        self.assertFalse(self.jobs.exists())

    def test_load_missing_job_returns_none(self):
        self.assertIsNone(acpjob.load("missing"))
        self.assertFalse(self.jobs.exists())

    def test_load_corrupt_json_returns_none(self):
        self.jobs.mkdir()
        acpjob.path_of("broken").write_text('{"state":', encoding="utf-8")
        self.assertIsNone(acpjob.load("broken"))

    def test_missing_directory_queries_are_read_only(self):
        self.assertIsNone(acpjob.latest())
        self.assertEqual(acpjob.all_jobs(), [])
        self.assertFalse(self.jobs.exists())

    def test_empty_directory_has_no_jobs(self):
        self.jobs.mkdir()
        self.assertIsNone(acpjob.latest())
        self.assertEqual(acpjob.all_jobs(), [])

    def test_latest_uses_mtime_not_filename(self):
        self.create_at("z-old", "train", 1000)
        newest = self.create_at("a-new", "eval", 2000)
        self.assertEqual(acpjob.latest(), newest)

    def test_latest_filters_kind(self):
        older_train = self.create_at("t-old", "train", 1000)
        self.create_at("e-new", "eval", 2000)
        self.assertEqual(acpjob.latest("train"), older_train)

    def test_latest_unknown_kind_returns_none(self):
        self.create_at("t-only", "train", 1000)
        self.assertIsNone(acpjob.latest("export"))

    def test_queries_skip_corrupt_json_and_non_job_files(self):
        valid = self.create_at("t-valid", "train", 1000)
        corrupt = acpjob.path_of("corrupt")
        corrupt.write_text("not JSON", encoding="utf-8")
        os.utime(corrupt, (2000, 2000))
        (self.jobs / "worker.log").write_text("output", encoding="utf-8")
        (self.jobs / "worker.stop").touch()
        self.assertEqual(acpjob.latest(), valid)
        self.assertEqual(acpjob.all_jobs(), [valid])

    def test_all_jobs_are_ordered_oldest_first(self):
        newest = self.create_at("a-new", "eval", 2000)
        oldest = self.create_at("z-old", "train", 1000)
        self.assertEqual(acpjob.all_jobs(), [oldest, newest])

    def test_stop_flag_and_job_path_are_separate_and_read_only(self):
        self.assertEqual(acpjob.path_of("t-fixture"), self.jobs / "t-fixture.json")
        self.assertEqual(acpjob.stop_flag("t-fixture"), self.jobs / "t-fixture.stop")
        self.assertFalse(self.jobs.exists())

    def test_same_second_creates_keep_distinct_jobs(self):
        with patch.object(acpjob.time, "strftime", return_value="20261126-120000"):
            first = acpjob.create("train", project="first")
            second = acpjob.create("train", project="second")
        self.assertNotEqual(first["id"], second["id"])
        self.assertEqual(acpjob.load(first["id"])["project"], "first")
        self.assertEqual(acpjob.load(second["id"])["project"], "second")
        self.assertEqual(len(acpjob.all_jobs()), 2)


if __name__ == "__main__":
    unittest.main()
