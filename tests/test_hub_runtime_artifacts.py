"""Focused tests for explicit Hub runtime artifact publish/pull."""
from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from vision_cli import hub_bundle as hb
from vision_cli.errors import UsageError, ValidationError


class FakeRuntimeHub:
    def __init__(self):
        self.attachments = {}
        self.manifest = None
        self.upload_calls = []
        self.commit_calls = []

    def resolve_repository(self, ref, *, project_ref=None):
        return {"id": "repo-1", "slug": "runtime", "default_branch": "main"}

    def list_refs(self, repo_id):
        return [{"name": "refs/heads/main", "oid": "head-1"}]

    def upload_attachment(self, repo_id, path, *, display_name=None):
        raw = Path(path).read_bytes()
        aid = f"att-{len(self.attachments)+1}"
        self.attachments[aid] = raw
        self.upload_calls.append((repo_id, str(path), display_name))
        return {"id": aid}

    def commit_changes(self, repo_id, *, branch, expected_head_oid, message, changes):
        self.commit_calls.append((repo_id, branch, expected_head_oid, message, changes))
        raw_change = changes[0]
        if "text" in raw_change:
            raw = raw_change["text"].encode("utf-8")
        else:
            import base64
            raw = base64.b64decode(raw_change["content_base64"])
        self.manifest = json.loads(raw.decode("utf-8"))
        return [{"head_oid": "head-2", "commit_oid": "commit-2"}]

    def walk_tree_blobs(self, repo_id, *, ref=None):
        return [{"path": "runtime.manifest.json", "oid": "manifest-oid"}]

    def get_blob_bytes(self, repo_id, oid):
        return (json.dumps(self.manifest) + "\n").encode("utf-8")

    def download_attachment_bytes(self, aid, *, expected_sha256=None):
        raw = self.attachments[aid]
        if expected_sha256 and hashlib.sha256(raw).hexdigest() != expected_sha256:
            raise ValidationError("attachment hash mismatch")
        return raw


class RuntimeArtifactTests(unittest.TestCase):
    def test_publish_preview_does_not_upload(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "runtime"
            root.mkdir()
            (root / "MVPlatform.exe").write_bytes(b"exe")
            (root / "ignored.tmp").write_bytes(b"ignored")
            hub = FakeRuntimeHub()
            result = hb.publish_runtime_to_hub(hub, root, repo_ref="runtime", apply=False)
            self.assertFalse(result["applied"])
            self.assertEqual([], hub.upload_calls)
            self.assertEqual(1, len(result["files"]))
            self.assertEqual(64, len(result["delivery_id"]))

    def test_publish_apply_uploads_manifest_and_delivery_id(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "runtime"
            root.mkdir()
            (root / "MVP_BaseLib.dll").write_bytes(b"dll")
            hub = FakeRuntimeHub()
            result = hb.publish_runtime_to_hub(hub, root, repo_ref="runtime", apply=True)
            self.assertTrue(result["applied"])
            self.assertEqual(1, len(hub.upload_calls))
            self.assertEqual(result["delivery_id"], hub.manifest["delivery_id"])
            self.assertEqual("att-1", hub.manifest["files"][0]["attachment_id"])

    def test_publish_rejects_oversized_file(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "runtime"
            root.mkdir()
            path = root / "MVP_BaseLib.dll"
            path.write_bytes(b"xx")
            hub = FakeRuntimeHub()
            old = hb.MAX_ATTACHMENT_BYTES
            hb.MAX_ATTACHMENT_BYTES = 1
            try:
                with self.assertRaises(ValidationError):
                    hb.publish_runtime_to_hub(hub, root, repo_ref="runtime", apply=False)
            finally:
                hb.MAX_ATTACHMENT_BYTES = old
            self.assertEqual([], hub.upload_calls)

    def test_pull_preview_does_not_write_and_apply_verifies_hash(self):
        with tempfile.TemporaryDirectory() as td:
            source = Path(td) / "runtime"
            source.mkdir()
            (source / "MVP_QApp.exe").write_bytes(b"qapp")
            hub = FakeRuntimeHub()
            published = hb.publish_runtime_to_hub(hub, source, repo_ref="runtime", apply=True)
            target = Path(td) / "target"
            preview = hb.pull_runtime_from_hub(hub, "runtime", target_dir=target, apply=False)
            self.assertFalse(preview["applied"])
            self.assertFalse(target.exists())
            result = hb.pull_runtime_from_hub(hub, "runtime", target_dir=target, apply=True)
            self.assertTrue(result["applied"])
            self.assertEqual(b"qapp", (target / "MVP_QApp.exe").read_bytes())
            self.assertEqual(published["delivery_id"], result["delivery_id"])

    def test_pull_rejects_unsafe_path_and_protected_target(self):
        with tempfile.TemporaryDirectory() as td:
            hub = FakeRuntimeHub()
            hub.manifest = {"schema_version": 1, "kind": "vision-runtime", "delivery_id": "a" * 64,
                            "files": [{"path": "../escape.dll", "size": 1, "sha256": "0" * 64,
                                       "attachment_id": "att-1"}]}
            with self.assertRaises(ValidationError):
                hb.pull_runtime_from_hub(hub, "runtime", target_dir=Path(td) / "target", apply=True)
            with self.assertRaises(ValidationError):
                hb.pull_runtime_from_hub(hub, "runtime", target_dir="D:/vision_work/bin_win64", apply=False)


if __name__ == "__main__":
    unittest.main()
