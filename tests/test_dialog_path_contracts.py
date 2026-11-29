# -*- coding: utf-8 -*-
import contextlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mvpcli import mvpops


class DialogProjectPathContracts(unittest.TestCase):
    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.project_dir = self.root / "Project"
        self.project_dir.mkdir()
        self.stack.enter_context(patch.object(mvpops.paths, "PROJECT_DIR", self.project_dir))

    def test_project_root_file_uses_basename(self):
        path = self.project_dir / "sample.xml"
        path.write_text("", encoding="utf-8")
        self.assertEqual(mvpops._dialog_project_text(path), "sample.xml")

    def test_external_file_uses_absolute_path(self):
        path = self.root / "outside" / "sample.xml"
        path.parent.mkdir()
        path.write_text("", encoding="utf-8")
        self.assertEqual(mvpops._dialog_project_text(path), str(path))


if __name__ == "__main__":
    unittest.main()
