"""Every emitted error code must exist in vision_cli/error_codes.py."""

from __future__ import annotations

import json
import re
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from vision_cli import error_codes
from vision_cli.job_manager import DEFAULT_TRANSIENT_ERROR_CODES

SOURCE = ROOT / "vision_cli"
LITERAL_PATTERNS = (
    re.compile(r'code\s*=\s*"([A-Za-z][\w.-]*)"'),
    re.compile(r'"code"\s*:\s*"([A-Za-z][\w.-]*)"'),
    re.compile(r'default_code\s*=\s*"([A-Za-z][\w.-]*)"'),
)
LEGACY_PATTERN = re.compile(r'_error\(\s*"([a-z][a-z0-9_]*)"')
CANONICAL = re.compile(r"[A-Z][A-Z0-9_]*\Z")


def _scan(pattern: re.Pattern[str]) -> list[tuple[Path, int, str]]:
    hits: list[tuple[Path, int, str]] = []
    for path in sorted(SOURCE.rglob("*.py")):
        text = path.read_text(encoding="utf-8", errors="replace")
        for lineno, line in enumerate(text.splitlines(), 1):
            for match in pattern.finditer(line):
                hits.append((path, lineno, match.group(1)))
    return hits


class ErrorCodeTableTests(unittest.TestCase):
    def test_table_entries_are_complete(self) -> None:
        self.assertGreaterEqual(len(error_codes.ERROR_CODES), 90)
        for name, entry in error_codes.ERROR_CODES.items():
            with self.subTest(code=name):
                self.assertEqual(entry.code, name)
                self.assertRegex(name, CANONICAL)
                self.assertIn(entry.category, error_codes.CATEGORIES)
                self.assertIn(entry.owner, error_codes.OWNERS)
                self.assertIsInstance(entry.retryable, bool)
                self.assertIsInstance(entry.recoverable, bool)
                self.assertTrue(entry.description.strip())

    def test_aliases_are_unique_and_do_not_shadow_codes(self) -> None:
        aliases = error_codes.ALIASES
        self.assertEqual(len(aliases), len(set(aliases)))
        for alias, target in aliases.items():
            with self.subTest(alias=alias):
                self.assertFalse(CANONICAL.match(alias), "别名必须是小写旧拼写")
                self.assertIn(target, error_codes.ERROR_CODES)

    def test_every_emitted_literal_is_declared(self) -> None:
        offenders: list[str] = []
        for path, lineno, code in _scan_many(LITERAL_PATTERNS):
            if error_codes.canonical(code) is None:
                offenders.append(f"{path.relative_to(ROOT)}:{lineno} -> {code}")
        self.assertEqual(offenders, [], "存在未登记的错误码，必须先在 error_codes.py 声明")

    def test_every_legacy_spelling_is_aliased(self) -> None:
        offenders: list[str] = []
        for path, lineno, code in _scan(LEGACY_PATTERN):
            if code not in error_codes.ALIASES:
                offenders.append(f"{path.relative_to(ROOT)}:{lineno} -> {code}")
        self.assertEqual(offenders, [], "小写错误码必须登记为 legacy 别名")

    def test_job_transient_codes_come_from_the_table(self) -> None:
        declared = error_codes.retryable_codes()
        missing = sorted(DEFAULT_TRANSIENT_ERROR_CODES - declared)
        self.assertEqual(missing, [], f"job 可重试码未在表中标记 retryable: {missing}")

    def test_terminal_lease_codes_are_declared(self) -> None:
        from vision_cli.hub_runner import _TERMINAL_LEASE_CODES

        missing = sorted(set(_TERMINAL_LEASE_CODES) - set(error_codes.ERROR_CODES))
        self.assertEqual(missing, [], f"Hub 终态码未登记: {missing}")

    def test_canonical_resolves_aliases_and_rejects_noise(self) -> None:
        self.assertEqual(error_codes.canonical("bridge_timeout"), "BRIDGE_TIMEOUT")
        self.assertEqual(error_codes.canonical("HUB_NOT_FOUND"), "HUB_NOT_FOUND")
        self.assertIsNone(error_codes.canonical("not_a_code"))
        self.assertIsNone(error_codes.canonical(400))
        entry = error_codes.resolve("bridge_timeout")
        self.assertIsNotNone(entry)
        self.assertTrue(entry.retryable)

    def test_aliases_inherit_retryability(self) -> None:
        for alias, target in error_codes.ALIASES.items():
            with self.subTest(alias=alias):
                self.assertEqual(
                    error_codes.resolve(alias).retryable,
                    error_codes.ERROR_CODES[target].retryable,
                )

    def test_legacy_bridge_timeout_now_matches_job_retry(self) -> None:
        # The original defect: lowercase codes never matched the uppercase
        # transient set, so automatic retry was dead code.
        self.assertIn(
            error_codes.canonical("bridge_timeout"),
            DEFAULT_TRANSIENT_ERROR_CODES,
        )


class EnvelopeErrorMetaTests(unittest.TestCase):
    """Failures must expose code/owner/retryable from the table."""

    def _meta(self, code, **kwargs):
        from vision_cli.envelope import attach_error_meta

        payload: dict = {}
        attach_error_meta(payload, code=code, **kwargs)
        return payload

    def test_known_code_gets_owner_and_retryable(self) -> None:
        payload = self._meta("HUB_UNREACHABLE")
        self.assertEqual(payload["code"], "HUB_UNREACHABLE")
        self.assertEqual(payload["owner"], "remote")
        self.assertTrue(payload["retryable"])
        self.assertNotIn("unknown_code", payload)

    def test_explicit_retryable_wins_over_table(self) -> None:
        payload = self._meta("HUB_BAD_RESPONSE", retryable=True)
        self.assertTrue(payload["retryable"])

    def test_unknown_code_collapses_but_is_preserved(self) -> None:
        payload = self._meta("WEIRD_CODE")
        self.assertEqual(payload["code"], "INTERNAL_ERROR")
        self.assertEqual(payload["unknown_code"], "WEIRD_CODE")
        self.assertEqual(payload["owner"], "environment")
        self.assertFalse(payload["retryable"])

    def test_parse_receipt_carries_error_meta(self) -> None:
        proc = subprocess.run(
            [sys.executable, "-m", "vision_cli", "--json", "project", "validate"],
            cwd=str(ROOT), capture_output=True, text=True,
            encoding="utf-8", errors="replace",
        )
        payload = json.loads(proc.stdout)
        self.assertEqual(proc.returncode, 2)
        self.assertEqual(payload["code"], "USAGE_ERROR")
        self.assertEqual(payload["owner"], "caller")
        self.assertFalse(payload["retryable"])


def _scan_many(patterns) -> list[tuple[Path, int, str]]:
    hits: list[tuple[Path, int, str]] = []
    for pattern in patterns:
        hits.extend(_scan(pattern))
    return hits


if __name__ == "__main__":
    unittest.main()
