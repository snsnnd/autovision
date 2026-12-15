"""Hub release-rollout fan-out contract tests (fake Hub client, no network)."""

from __future__ import annotations

import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from vision_cli.config import RuntimeConfig
from vision_cli.domains import hub as hub_dom


class _FakeClient:
    def __init__(self) -> None:
        self.created: list[tuple[str, str]] = []
        self.environments = [
            {
                "id": "e1",
                "slug": "line-1",
                "name": "产线1",
                "target_platform": "windows-x64",
                "target_labels": {"line": "1"},
                "current_release_id": None,
            },
            {
                "id": "e2",
                "slug": "line-2",
                "name": "产线2",
                "target_platform": "windows-x64",
                "target_labels": {"line": "2"},
                "current_release_id": None,
            },
            {
                "id": "e3",
                "slug": "line-3",
                "name": "产线3",
                "target_platform": "linux-x64",
                "target_labels": {},
                "current_release_id": None,
            },
        ]

    def get_release(self, release_id: str) -> dict:
        return {
            "id": release_id,
            "version_label": "v1.0.0",
            "repository_id": "repo-1",
            "state": "published",
        }

    def get_repository(self, repo_id: str) -> dict:
        return {"id": repo_id, "project_id": "proj-1", "slug": "repo"}

    def list_environments(self, project_id: str) -> list[dict]:
        return [dict(item) for item in self.environments]

    def create_deployment(self, env_id: str, *, release_id: str) -> dict:
        self.created.append((env_id, release_id))
        return {"id": f"dep-{env_id}", "environment_id": env_id, "release_id": release_id, "state": "queued"}


_SETTINGS = types.SimpleNamespace(default_project_id=None, default_project_slug=None)


class ReleaseRolloutTests(unittest.TestCase):
    def _cfg(self, tmp: str) -> RuntimeConfig:
        return RuntimeConfig.load(state_dir=Path(tmp) / "state")

    def test_preview_matches_all_environments_without_side_effects(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fake = _FakeClient()
            with patch.object(hub_dom, "_client_from_args", return_value=(fake, _SETTINGS)):
                result = hub_dom.hub_release_rollout(self._cfg(td), "rel-1")
            self.assertFalse(result.data["applied"])
            self.assertEqual(result.data["matched"], 3)
            self.assertEqual(fake.created, [])

    def test_platform_and_label_filters(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fake = _FakeClient()
            with patch.object(hub_dom, "_client_from_args", return_value=(fake, _SETTINGS)):
                by_platform = hub_dom.hub_release_rollout(
                    self._cfg(td), "rel-1", platform="windows-x64"
                )
                by_label = hub_dom.hub_release_rollout(
                    self._cfg(td), "rel-1", platform="windows-x64", labels=["line=1"]
                )
            self.assertEqual(by_platform.data["matched"], 2)
            self.assertEqual(by_label.data["matched"], 1)

    def test_apply_creates_one_deployment_per_match(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fake = _FakeClient()
            with patch.object(hub_dom, "_client_from_args", return_value=(fake, _SETTINGS)):
                result = hub_dom.hub_release_rollout(
                    self._cfg(td), "rel-1", labels=["line=1"], apply=True
                )
            self.assertTrue(result.data["applied"])
            self.assertEqual(result.data["matched"], 1)
            self.assertEqual(fake.created, [("e1", "rel-1")])
            self.assertEqual(result.returncode, 0)

    def test_no_match_is_a_check_failure_on_apply(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fake = _FakeClient()
            with patch.object(hub_dom, "_client_from_args", return_value=(fake, _SETTINGS)):
                result = hub_dom.hub_release_rollout(
                    self._cfg(td), "rel-1", labels=["line=missing"], apply=True
                )
            self.assertEqual(result.data["matched"], 0)
            self.assertEqual(result.returncode, 1)
            self.assertEqual(fake.created, [])


if __name__ == "__main__":
    unittest.main()
