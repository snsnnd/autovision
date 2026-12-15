"""Parser-spec consistency and lazy-import regression tests."""

from __future__ import annotations

import subprocess
import sys
import unittest
from pathlib import Path

HARNESS_ROOT = Path(__file__).resolve().parents[1]
if str(HARNESS_ROOT) not in sys.path:
    sys.path.insert(0, str(HARNESS_ROOT))


class CommandSpecTests(unittest.TestCase):
    def test_specs_match_owner_constants(self) -> None:
        from vision_cli import catalog, command_specs
        from vision_cli.domains import onboard

        self.assertEqual(command_specs.CATEGORIES, catalog.CATEGORIES)
        self.assertEqual(command_specs.VALID_TASKS, onboard.VALID_TASKS)

    def test_help_does_not_import_heavy_domains(self) -> None:
        code = (
            "import sys;"
            "import vision_cli.cli as c;"
            "c.build_parser();"
            "heavy=[m for m in ('vision_cli.daemon','vision_cli.domains.host',"
            "'vision_cli.domains.script','vision_cli.domains.buffer',"
            "'vision_cli.domainalgo','vision_cli.catalog') if m in sys.modules];"
            "print(','.join(heavy))"
        )
        proc = subprocess.run(
            [sys.executable, "-c", code],
            cwd=str(HARNESS_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        loaded = [x for x in proc.stdout.strip().split(",") if x]
        self.assertEqual(loaded, [], f"parser build imported heavy modules: {loaded}")

    def test_importing_cli_does_not_import_unrelated_domains(self) -> None:
        code = (
            "import sys;"
            "from vision_cli import cli;"
            "print('daemon' if 'vision_cli.daemon' in sys.modules else 'clean')"
        )
        proc = subprocess.run(
            [sys.executable, "-c", code],
            cwd=str(HARNESS_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("clean", proc.stdout)


if __name__ == "__main__":
    unittest.main()
