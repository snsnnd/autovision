"""Byte-bounded REST commits and recoverable project snapshot publication."""
from __future__ import annotations

import base64
import hashlib
import json
import unittest
from unittest import mock

from vision_cli import hub_client as hc, hub_bundle as hb
from vision_cli.errors import ConflictError, RuntimeFailure, ValidationError
from test_hub_domain import _start_stub_hub


class HubCommitBatchingTests(unittest.TestCase):
    def test_exact_wire_bytes_unicode_escaping_base64_and_cas(self):
        client = hc.HubClient("http://unused", max_commit_request_bytes=620)
        changes = [
            {"op": "upsert", "path": "项目/引号\".txt", "text": '汉字\\\"\n' * 15},
            {"op": "upsert", "path": "binary.mem", "content_base64": base64.b64encode(b"\xff" * 180).decode()},
            {"op": "delete", "path": "removed/文件.txt"},
            {"op": "upsert", "path": "another.txt", "text": "X" * 220},
        ]
        bodies = []
        def raw(method, path, **kwargs):
            body = kwargs["body"]
            self.assertLessEqual(len(body), client.max_commit_request_bytes)
            payload = json.loads(body)
            expected = "f" * 40 if not bodies else f"{len(bodies):040x}"
            self.assertEqual(payload["expected_head_oid"], expected)
            bodies.append(payload)
            oid = f"{len(bodies):040x}"
            return 201, {}, client.json_bytes({"head_oid": oid, "commit_oid": oid})
        with mock.patch.object(client, "request_raw", side_effect=raw):
            receipts = client.commit_changes("repo", branch="refs/heads/测试", expected_head_oid="f" * 40,
                                             message="提交\n\"快照", changes=changes)
        self.assertGreater(len(receipts), 1)
        self.assertEqual([ch for p in bodies for ch in p["changes"]], changes)
        self.assertEqual(bodies[-1]["message"], f'提交\n"快照 ({len(bodies)}/{len(bodies)})')

    def test_exact_single_request_boundary_and_unchanged_small_payload(self):
        change = {"op": "upsert", "path": "a.txt", "text": "汉\n\""}
        payload = {"branch": "refs/heads/main", "expected_head_oid": None, "message": "m", "changes": [change]}
        size = len(hc.HubClient.json_bytes(payload))
        client = hc.HubClient("http://unused", max_commit_request_bytes=size)
        self.assertEqual(client.plan_commit_changes(branch=payload["branch"], expected_head_oid=None,
                                                    message="m", changes=[change]), [payload])
        client.max_commit_request_bytes = size - 1
        with self.assertRaises(ValidationError):
            client.plan_commit_changes(branch=payload["branch"], expected_head_oid=None, message="m", changes=[change])

    def test_count_limit_still_applies_and_null_head_grows_to_sha1(self):
        client = hc.HubClient("http://unused", max_commit_request_bytes=100000)
        changes = [{"op": "delete", "path": str(i)} for i in range(201)]
        batches = client.plan_commit_changes(branch="refs/heads/main", expected_head_oid=None, message="m", changes=changes)
        self.assertEqual([len(p["changes"]) for p in batches], [100, 100, 1])
        self.assertIsNone(batches[0]["expected_head_oid"])
        self.assertEqual(len(batches[1]["expected_head_oid"]), 40)

    def test_oversized_last_change_prevents_all_posts(self):
        client = hc.HubClient("http://unused", max_commit_request_bytes=500)
        with mock.patch.object(client, "request_json") as post:
            with self.assertRaises(ValidationError) as caught:
                client.commit_changes("repo", branch="refs/heads/main", expected_head_oid=None, message="m",
                                      changes=[{"op": "delete", "path": "small"}, {"op": "upsert", "path": "big", "text": "X" * 500}])
            post.assert_not_called()
        self.assertEqual(caught.exception.code, "HUB_COMMIT_REQUEST_TOO_LARGE")
        self.assertEqual(caught.exception.details["path"], "big")

    def test_failure_preserves_code_receipts_and_stops_without_retry(self):
        for status, exception_type in [(409, ConflictError), (413, ValidationError), (503, RuntimeFailure)]:
            with self.subTest(status=status):
                client = hc.HubClient("http://unused", max_commit_request_bytes=400)
                count = 0
                def post(*args, **kwargs):
                    nonlocal count
                    count += 1
                    if count == 2:
                        client._raise_http_error(status, b'{"error":{"code":"TEST","message":"failure"}}', "/commits")
                    oid = f"{count:040x}"
                    return {"head_oid": oid, "commit_oid": oid}
                changes = [{"op": "upsert", "path": str(i), "text": "X" * 150} for i in range(4)]
                with mock.patch.object(client, "request_json", side_effect=post):
                    with self.assertRaises(exception_type) as caught:
                        client.commit_changes("repo", branch="refs/heads/main", expected_head_oid="f" * 40, message="m", changes=changes)
                exc = caught.exception
                self.assertEqual(exc.code, "HUB_TEST")
                self.assertEqual(count, 2)
                self.assertTrue(exc.partial)
                progress = exc.details["commit_progress"]
                self.assertEqual(progress["last_confirmed_head_oid"], f"{1:040x}")
                self.assertEqual(len(progress["receipts"]), 1)
                self.assertEqual(progress["failed_batch_outcome"], "unknown" if status == 503 else "rejected")

    def test_bad_receipt_does_not_continue_and_is_unknown(self):
        client = hc.HubClient("http://unused")
        for receipt in ({}, {"head_oid": None}, {"head_oid": "1" * 40, "commit_oid": "2" * 40}):
            with self.subTest(receipt=receipt), mock.patch.object(client, "request_json", return_value=receipt) as post:
                with self.assertRaises(RuntimeFailure) as caught:
                    client.commit_changes("repo", branch="refs/heads/main", expected_head_oid=None, message="m",
                                          changes=[{"op": "delete", "path": str(i)} for i in range(101)])
                self.assertEqual(post.call_count, 1)
                self.assertTrue(caught.exception.partial)
                self.assertEqual(caught.exception.details["commit_progress"]["failed_batch_outcome"], "unknown")

    def test_network_failure_does_not_retry(self):
        client = hc.HubClient("http://unused")
        with mock.patch.object(client, "request_json", side_effect=RuntimeFailure("timeout", code="HUB_UNREACHABLE")) as post:
            with self.assertRaises(RuntimeFailure) as caught:
                client.commit_changes("repo", branch="refs/heads/main", expected_head_oid=None, message="m", changes=[{"op": "delete", "path": "a"}])
            self.assertEqual(post.call_count, 1)
        self.assertEqual(caught.exception.details["commit_progress"]["last_confirmed_head_oid"], None)
        self.assertTrue(caught.exception.partial)

    def test_default_budget_matches_hub_json_body_limit(self):
        client = hc.HubClient("http://unused")
        self.assertEqual(hc.MAX_COMMIT_REQUEST_BYTES, 1024 * 1024)
        self.assertEqual(client.max_commit_request_bytes, 1024 * 1024)
        # Decoded blobs below the 2 MiB REST file limit can still exceed the
        # 1 MiB JSON body budget once base64 inflation is counted; they must
        # split into batches whose serialized bodies stay within the limit.
        changes = [
            {"op": "upsert", "path": f"payload-{i}.bin",
             "content_base64": base64.b64encode(bytes([i]) * 450_000).decode()}
            for i in range(2)
        ]
        batches = client.plan_commit_changes(branch="refs/heads/main", expected_head_oid=None,
                                             message="m", changes=changes)
        self.assertEqual(len(batches), 2)
        for batch in batches:
            self.assertLessEqual(len(client.json_bytes(batch)), hc.MAX_COMMIT_REQUEST_BYTES)

    def test_invalid_budget(self):
        for value in (0, -1, True, 1.5):
            with self.subTest(value=value), self.assertRaises(hc.UsageError):
                hc.HubClient("http://unused", max_commit_request_bytes=value)


class SnapshotBatchingTests(unittest.TestCase):
    @staticmethod
    def snapshot(value=b"old", *, stale=True):
        data = {"project/a.xml": value, "project/memos.json": b'{"memos": []}', "BRIEF.md": b"brief"}
        if stale:
            data["project/stale.c"] = b"old"
        checksums = {("BRIEF.md" if p == "BRIEF.md" else p.removeprefix("project/")): hashlib.sha256(raw).hexdigest()
                     for p, raw in data.items()}
        data["project/share_manifest.json"] = json.dumps({"project": "a", "checksums": checksums, "created_at": "t"}).encode()
        return {"project": "a", "files": data, "oversized": [], "env_manifest": {}}

    def test_final_manifest_after_deletes_and_recover_manifest_only_remainder(self):
        srv, state, url = _start_stub_hub()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        client = hc.HubClient(url, token=state.user_token)
        repo = "22222222-2222-4222-8222-222222222222"
        original = self.snapshot()
        with mock.patch.object(hb, "build_repo_snapshot_files", return_value=original):
            first = hb.publish_project_to_hub(None, client, "a", repo_ref=repo, apply=True)
        desired = self.snapshot(b"new", stale=False)
        real_post = client.request_json
        posts = []
        def fail_final(method, path, **kwargs):
            if method == "POST" and path.endswith("/commits"):
                posts.append(kwargs["payload"])
                if kwargs["payload"]["changes"][-1]["path"] == "project/share_manifest.json":
                    client._raise_http_error(503, b"interrupted", path)
            return real_post(method, path, **kwargs)
        with mock.patch.object(hb, "build_repo_snapshot_files", return_value=desired), mock.patch.object(hc, "MAX_COMMIT_CHANGES_BATCH", 1):
            preview = hb.publish_project_to_hub(None, client, "a", repo_ref=repo, apply=False)
            self.assertFalse(preview["persisted_to_hub"])
            self.assertEqual(state.branches[repo]["refs/heads/main"], first["head_oid"])
            self.assertEqual(preview["commit_plan"]["batches_count"], 3)
            with mock.patch.object(client, "request_json", side_effect=fail_final):
                with self.assertRaises(RuntimeFailure) as caught:
                    hb.publish_project_to_hub(None, client, "a", repo_ref=repo, apply=True)
            self.assertEqual(caught.exception.details["commit_progress"]["completed_batches"], 2)
            self.assertEqual([p["changes"][0]["path"] for p in posts], ["project/a.xml", "project/stale.c", "project/share_manifest.json"])
            remaining = hb.publish_project_to_hub(None, client, "a", repo_ref=repo, apply=False)
            self.assertEqual(remaining["upserts"], ["project/share_manifest.json"])
            final = hb.publish_project_to_hub(None, client, "a", repo_ref=repo, apply=True)
            self.assertEqual(state.commits[final["head_oid"]], desired["files"])
            noop = hb.publish_project_to_hub(None, client, "a", repo_ref=repo, apply=True)
            self.assertEqual(noop["effect_tier"], "applied_to_hub_noop")

    def test_new_repository_and_agent_ref_preflight_happens_before_writes(self):
        client = hc.HubClient("http://unused", max_commit_request_bytes=180)
        client.resolve_repository = mock.Mock(side_effect=hc.UsageError("not found"))
        client.resolve_project = mock.Mock(return_value={"id": "project"})
        client.create_repository = mock.Mock()
        with mock.patch.object(hb, "build_repo_snapshot_files", return_value=self.snapshot()):
            with self.assertRaises(ValidationError):
                hb.publish_project_to_hub(None, client, "a", repo_ref="new", project_hub="p", create_repo=True, apply=True)
        client.create_repository.assert_not_called()
        client.resolve_repository = mock.Mock(return_value={"id": "repo", "default_branch": "main"})
        client.list_refs = mock.Mock(return_value=[{"type": "branch", "name": "main", "oid": "f" * 40}])
        client.walk_tree_blobs = mock.Mock(return_value=[])
        client.create_ref = mock.Mock()
        with mock.patch.object(hb, "build_repo_snapshot_files", return_value=self.snapshot()):
            with self.assertRaises(ValidationError):
                hb.publish_project_to_hub(None, client, "a", repo_ref="repo", is_agent_token=True, apply=True)
        client.create_ref.assert_not_called()


if __name__ == "__main__":
    unittest.main()
