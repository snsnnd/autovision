import contextlib
import io
import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import gray_acceptance as gray


class GrayAcceptanceContracts(unittest.TestCase):
    def test_gray_bmp_has_exact_pixels_and_valid_header(self):
        data = gray.gray_bmp(70, width=3, height=2)
        self.assertEqual(data[:2], b"BM")
        self.assertEqual(struct.unpack_from("<I", data, 2)[0], len(data))
        offset = struct.unpack_from("<I", data, 10)[0]
        self.assertEqual(data[offset:], bytes([70, 70, 70, 0]) * 2)

    def test_plan_contains_metric_assertions_without_tool_specific_runtime_code(self):
        recipe = {"project": "gray", "camera": "相机-2", "detector": "检测器-3",
                  "summary": "综合-4", "tool": "工具-5", "samples": [
                      {"file": "images/one.bmp", "sha256": "a" * 64, "gray": 180, "expected": True}]}
        plan = gray.acceptance_plan(recipe)
        self.assertEqual(plan["version"], 1)
        self.assertNotIn("tool", plan)
        self.assertEqual(plan["samples"][0]["expect"], {
            "工具-5.实际均值": {"value": 180, "tolerance": 0.01}})

    def test_verify_uses_public_cli_command_and_propagates_failure(self):
        with patch.object(gray.paths, "project_file", return_value=Path("gray.xml")), \
             patch.object(gray.cli, "main", return_value=4) as main:
            self.assertEqual(gray.verify("gray", port=8090), 4)
        self.assertEqual(main.call_args.args[0][:4], ["mvp", "accept", "gray", "--plan"])
        self.assertIn("--apply", main.call_args.args[0])

    def test_build_refuses_existing_target_without_mutation(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            project = folder / "existing.xml"
            project.write_bytes(b"keep")
            with patch.object(gray.paths, "PROJECT_DIR", folder):
                with self.assertRaises(SystemExit):
                    gray.build("existing", apply=True)
            self.assertEqual(project.read_bytes(), b"keep")


if __name__ == "__main__":
    unittest.main()
