# -*- coding: utf-8 -*-
import contextlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mvpcli import monitorops, paths


class MonitorLogRotationContracts(unittest.TestCase):
    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.log_dir = self.root / "log"
        self.log_dir.mkdir()
        self.date = "20261128"
        self.log = self.log_dir / (self.date + ".log")
        self.profile = {"expect": {"log_patterns": ["ERROR"]}}
        self.stack.enter_context(patch.object(paths, "LOG_DIR", self.log_dir))

    def test_same_file_uses_saved_offset(self):
        self.log.write_bytes("INFO old\n".encode("gbk"))
        first = monitorops._log_scan(self.profile, self.date)
        self.assertEqual(first["hits"], [])
        self.log.write_bytes(self.log.read_bytes() + "ERROR new\n".encode("gbk"))
        second = monitorops._log_scan(self.profile, self.date, first)
        self.assertEqual(second["hits"], ["ERROR new"])

    def test_replaced_same_size_file_resets_offset_by_identity(self):
        self.log.write_bytes("INFO old\n".encode("gbk"))
        first = monitorops._log_scan(self.profile, self.date)
        # Deliberately provide an identity from another file. The size and the
        # old offset are unchanged, so an offset-only implementation misses it.
        replacement = self.root / "replacement.log"
        replacement.write_bytes("ERROR xx\n".encode("gbk"))
        replacement.replace(self.log)
        second = monitorops._log_scan(self.profile, self.date, first)
        self.assertEqual(second["hits"], ["ERROR xx"])
        self.assertEqual(second["offset"], self.log.stat().st_size)


if __name__ == "__main__":
    unittest.main()
