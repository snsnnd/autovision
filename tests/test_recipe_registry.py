"""Onboard recipes must reference real CLI domains and existing Skill topics."""

from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from vision_cli import command_registry as registry
from vision_cli.domains.onboard import VALID_TASKS, _build_recipes

TOPICS_DIR = ROOT / 'skills' / 'vcli' / 'topics'
CLI_DOMAIN_RE = re.compile(r'python\s+-m\s+vision_cli\s+([A-Za-z0-9_-]+)')


def _first_domain(step: str) -> str | None:
    match = CLI_DOMAIN_RE.search(step)
    return match.group(1) if match else None


class RecipeRegistryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.recipes = _build_recipes('<工程名>')
        cls.domains = {spec.domain for spec in registry.list_command_specs()}
        cls.topics = {path.stem for path in TOPICS_DIR.glob('*.md')}

    def test_every_declared_task_has_one_recipe(self) -> None:
        self.assertEqual(tuple(self.recipes), VALID_TASKS)
        for task, recipe in self.recipes.items():
            with self.subTest(task=task):
                self.assertTrue(recipe['summary'])
                self.assertTrue(recipe['when'])
                self.assertTrue(recipe['steps'])

    def test_first_command_domain_exists_in_registry(self) -> None:
        for task, recipe in self.recipes.items():
            first_cmd = recipe['steps'][0]
            domain = _first_domain(first_cmd)
            with self.subTest(task=task, domain=domain):
                self.assertIsNotNone(domain, f'{task} first step has no CLI command: {first_cmd}')
                self.assertIn(domain, self.domains)

    def test_every_step_command_domain_exists_in_registry(self) -> None:
        for task, recipe in self.recipes.items():
            for index, step in enumerate(recipe['steps']):
                domain = _first_domain(step)
                if domain is None:
                    # Pure prose/comment guardrail lines are allowed, but every
                    # command-bearing step must point at a registered domain.
                    continue
                with self.subTest(task=task, step=index + 1, domain=domain):
                    self.assertIn(domain, self.domains, step)

    def test_skill_topics_exist(self) -> None:
        for task, recipe in self.recipes.items():
            topic = recipe['skill_topic']
            with self.subTest(task=task, topic=topic):
                self.assertIn(topic, self.topics)


if __name__ == '__main__':
    unittest.main()
