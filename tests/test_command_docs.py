"""Generated indexes, capability docs and the acceptance ledger stay in sync.

Three invariants are enforced here:

* generated command indexes match the static registry;
* every registry domain appears in the capability matrix of ``docs/cli/README.md``,
  and every page/test referenced there exists;
* every row of ``docs/acceptance/README.md`` binds a real test class and method.
"""

from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from vision_cli import command_registry as registry

SCRIPT = ROOT / 'scripts' / 'generate_command_index.py'
GENERATED = ROOT / 'docs' / 'cli' / 'commands.generated.md'
SKILL_TOPIC = ROOT / 'skills' / 'vcli' / 'topics' / 'commands.md'
CLI_README = ROOT / 'docs' / 'cli' / 'README.md'
ACCEPTANCE_LEDGER = ROOT / 'docs' / 'acceptance' / 'README.md'
WRITE_CONTRACT = ROOT / 'docs' / 'contracts' / 'write-semantics.md'
MATRIX_HEADER = '## 能力页覆盖与验证状态'


def _section(text: str, header: str) -> str:
    start = text.find(header)
    if start < 0:
        raise AssertionError(f'missing section: {header}')
    rest = text[start + len(header):]
    end = rest.find('\n## ')
    return rest if end < 0 else rest[:end]


def _load_generator():
    spec = importlib.util.spec_from_file_location('generate_command_index', SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _table_rows(text: str) -> list[str]:
    return [line for line in text.splitlines() if line.startswith('| `')]


class GeneratedCommandDocsTests(unittest.TestCase):
    def test_generated_cli_file_matches_registry(self) -> None:
        generator = _load_generator()
        document = generator.render_cli_document()
        self.assertEqual(GENERATED.read_text(encoding='utf-8'), document)
        self.assertIn(registry.command_index(), document)

    def test_generated_skill_topic_matches_registry(self) -> None:
        generator = _load_generator()
        document = generator.render_skill_document()
        self.assertEqual(SKILL_TOPIC.read_text(encoding='utf-8'), document)

    def test_both_generated_files_are_deterministic_and_auto_headed(self) -> None:
        generator = _load_generator()
        self.assertEqual(generator.render_cli_document(), generator.render_cli_document())
        self.assertEqual(generator.render_skill_document(), generator.render_skill_document())
        for path, render in (
            (GENERATED, generator.render_cli_document),
            (SKILL_TOPIC, generator.render_skill_document),
        ):
            with self.subTest(path=path.name):
                text = path.read_text(encoding='utf-8')
                self.assertEqual(text, render())
                self.assertIn('自动生成，请勿手工编辑', text)

    def test_both_generated_files_contain_every_operation(self) -> None:
        operations = list(registry.COMMAND_REGISTRY)
        self.assertGreaterEqual(len(operations), 189)
        for path in (GENERATED, SKILL_TOPIC):
            text = path.read_text(encoding='utf-8')
            self.assertIn('`snap`', text)
            rows = _table_rows(text)
            self.assertEqual(len(rows), len(operations), path.name)
            self.assertEqual(
                [line.split('|')[2].strip().strip('`') for line in rows],
                operations,
                path.name,
            )
            for operation in operations:
                self.assertIn(f'`{operation}`', text, path.name)

    def test_skill_topic_is_summary_only_with_effect_tiers(self) -> None:
        text = SKILL_TOPIC.read_text(encoding='utf-8')
        self.assertIn('| Command | Operation | Effect | Summary |', text)
        valid_tiers = {spec.effect_tier for spec in registry.list_command_specs()}
        for line in _table_rows(text):
            effect = line.split('|')[3].strip().strip('`')
            self.assertIn(effect, valid_tiers)
        # Keep the topic readable/token-bounded: no full capability payloads.
        for field_name in ('requires_host', 'supports_sandbox', 'side_effects'):
            self.assertNotIn(field_name, text)

    def test_read_only_mode_prints_without_writing(self) -> None:
        generator = _load_generator()
        with tempfile.TemporaryDirectory() as td:
            cli_target = Path(td) / 'commands.generated.md'
            skill_target = Path(td) / 'commands.md'
            result = subprocess.run(
                [
                    sys.executable, str(SCRIPT), '--target', 'all',
                    '--output', str(cli_target),
                    '--skill-output', str(skill_target),
                ],
                cwd=ROOT, capture_output=True, text=True,
                encoding='utf-8', errors='replace',
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse(cli_target.exists(), 'read-only mode must not write --output')
            self.assertFalse(skill_target.exists(), 'read-only mode must not write --skill-output')
            self.assertEqual(
                result.stdout,
                generator.render_cli_document() + generator.render_skill_document(),
            )

    def test_target_selection_controls_printed_document(self) -> None:
        generator = _load_generator()
        for target, expected in (
            ('cli', generator.render_cli_document()),
            ('skill', generator.render_skill_document()),
        ):
            with self.subTest(target=target):
                result = subprocess.run(
                    [sys.executable, str(SCRIPT), '--target', target],
                    cwd=ROOT, capture_output=True, text=True,
                    encoding='utf-8', errors='replace',
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, expected)

    def test_default_read_only_mode_does_not_touch_generated_files(self) -> None:
        cli_before = GENERATED.read_bytes()
        skill_before = SKILL_TOPIC.read_bytes()
        result = subprocess.run(
            [sys.executable, str(SCRIPT)],
            cwd=ROOT, capture_output=True, text=True,
            encoding='utf-8', errors='replace',
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('`snap`', result.stdout)
        self.assertEqual(GENERATED.read_bytes(), cli_before)
        self.assertEqual(SKILL_TOPIC.read_bytes(), skill_before)

    def test_render_is_json_friendly(self) -> None:
        summary = json.loads(json.dumps(registry.capability_summary(), ensure_ascii=False))
        self.assertEqual(summary['totals']['command_count'], len(registry.COMMAND_REGISTRY))

    def test_generator_does_not_import_cli_or_heavy_domains(self) -> None:
        code = (
            'import sys; sys.path.insert(0, "scripts"); '
            'import generate_command_index as g; '
            'g.render_cli_document(); g.render_skill_document(); '
            'blocked = [m for m in sys.modules if m.startswith("vision_cli.domains") '
            'or m in ("vision_cli.cli", "vision_cli.catalog", "vision_cli.daemon", '
            '"vision_cli.host_client", "vision_cli.native_client")]; '
            'assert not blocked, blocked'
        )
        result = subprocess.run(
            [sys.executable, '-c', code], cwd=ROOT, capture_output=True,
            text=True, encoding='utf-8', errors='replace',
        )
        self.assertEqual(result.returncode, 0, result.stderr)


class CapabilityDocCoverageTests(unittest.TestCase):
    """Registry domains, capability pages and referenced tests must stay linked."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.text = CLI_README.read_text(encoding='utf-8')
        cls.section = _section(cls.text, MATRIX_HEADER)

    def test_every_registry_domain_has_a_capability_page(self) -> None:
        domains = sorted({spec.domain for spec in registry.COMMAND_REGISTRY.values()})
        missing = [domain for domain in domains if f'`{domain}`' not in self.section]
        self.assertEqual(missing, [], f'undocumented domains: {missing}')

    def test_no_capability_page_is_orphaned(self) -> None:
        listed = set(re.findall(r'^\| \[([^\]]+\.md)\]', self.section, re.MULTILINE))
        actual = {path.name for path in CLI_README.parent.glob('*.md') if path.name != 'README.md'}
        self.assertEqual(sorted(actual - listed), [], 'pages missing from the matrix')

    def test_capability_page_links_resolve(self) -> None:
        rows = [line for line in self.section.splitlines() if line.startswith('| [')]
        self.assertGreaterEqual(len(rows), 25)
        for line in rows:
            target = line.split('](')[1].split(')')[0]
            with self.subTest(target=target):
                self.assertTrue((CLI_README.parent / target).resolve().is_file(), target)

    def test_referenced_test_files_exist(self) -> None:
        paths = set(re.findall(r'`(tests/[A-Za-z0-9_./]+\.py)`', self.section))
        self.assertGreaterEqual(len(paths), 20)
        for relative in sorted(paths):
            with self.subTest(test_file=relative):
                self.assertTrue((ROOT / relative).is_file(), relative)

    def test_contract_and_ledger_are_linked_from_the_index(self) -> None:
        self.assertIn('../contracts/write-semantics.md', self.text)
        self.assertIn('../acceptance/README.md', self.text)


class AcceptanceLedgerTests(unittest.TestCase):
    """Every acceptance row must point at a test that actually exists."""

    REF = re.compile(r'`(tests/[A-Za-z0-9_./]+\.py)::([A-Za-z0-9_]+)\.([A-Za-z0-9_]+)`')

    def test_every_entry_binds_an_existing_test(self) -> None:
        refs = self.REF.findall(ACCEPTANCE_LEDGER.read_text(encoding='utf-8'))
        self.assertGreaterEqual(len(refs), 20)
        for relative, class_name, method_name in refs:
            with self.subTest(test=f'{relative}::{class_name}.{method_name}'):
                source = (ROOT / relative).read_text(encoding='utf-8')
                self.assertIn(f'class {class_name}', source)
                self.assertIn(f'def {method_name}', source)

    def test_ledger_keeps_an_explicit_unverified_boundary(self) -> None:
        text = ACCEPTANCE_LEDGER.read_text(encoding='utf-8')
        self.assertIn('## 未验证边界', text)
        for token in ('真机', '相机', 'Hub', '管理员'):
            self.assertIn(token, text)

    def test_write_contract_declares_the_five_outcomes(self) -> None:
        text = WRITE_CONTRACT.read_text(encoding='utf-8')
        for outcome in ('Unchanged', 'Verified', 'Rejected', 'Mismatch', 'Unknown'):
            self.assertIn(outcome, text)
        self.assertIn('不得返回 `changed=false`', text)


if __name__ == '__main__':
    unittest.main()
