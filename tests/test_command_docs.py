"""Generated command indexes must stay in sync with the static registry."""

from __future__ import annotations

import importlib.util
import json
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


if __name__ == '__main__':
    unittest.main()
