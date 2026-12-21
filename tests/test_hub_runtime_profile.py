"""Focused tests for runtime profile selection, incremental publishing and chunking."""
from __future__ import annotations

import base64
import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from vision_cli import hub_bundle as hb
from vision_cli.errors import ValidationError


class FakeHub:
    """In-memory HubClient stand-in covering the runtime publish/pull surface."""

    def __init__(self) -> None:
        self.attachments: dict[str, bytes] = {}
        self.manifest: dict | None = None
        self.upload_calls: list[dict] = []
        self.download_calls: list[str] = []
        self.commit_calls: list[dict] = []
        self.ref_oid: str | None = "head-1"
        self._commit_seq = 0

    def resolve_repository(self, ref, *, project_ref=None):
        return {"id": "repo-1", "slug": "runtime", "default_branch": "main"}

    def list_refs(self, repo_id):
        if self.ref_oid is None:
            return []
        return [{"type": "branch", "name": "refs/heads/main", "oid": self.ref_oid}]

    def walk_tree_blobs(self, repo_id, *, ref=None):
        if self.manifest is None:
            return []
        return [{"path": hb.RUNTIME_MANIFEST_PATH, "oid": "manifest-oid"}]

    def get_blob_bytes(self, repo_id, oid):
        return (json.dumps(self.manifest) + "\n").encode("utf-8")

    def upload_attachment(self, repo_id, path, *, display_name=None):
        raw = Path(path).read_bytes()
        aid = f"att-{len(self.attachments) + 1}"
        self.attachments[aid] = raw
        self.upload_calls.append({
            "path": str(path),
            "display_name": display_name,
            "size": len(raw),
        })
        return {"id": aid}

    def commit_changes(self, repo_id, *, branch, expected_head_oid, message, changes):
        change = changes[0]
        if "text" in change:
            raw = change["text"].encode("utf-8")
        else:
            raw = base64.b64decode(change["content_base64"])
        self.manifest = json.loads(raw.decode("utf-8"))
        self.commit_calls.append({
            "branch": branch,
            "expected_head_oid": expected_head_oid,
            "message": message,
            "changes": changes,
        })
        self._commit_seq += 1
        self.ref_oid = f"head-{self._commit_seq + 1}"
        return [{"head_oid": self.ref_oid, "commit_oid": f"commit-{self._commit_seq}"}]

    def download_attachment_bytes(self, attachment_id, *, expected_sha256=None):
        self.download_calls.append(attachment_id)
        raw = self.attachments[attachment_id]
        if expected_sha256 and hashlib.sha256(raw).hexdigest().lower() != expected_sha256.lower():
            raise ValidationError("attachment hash mismatch")
        return raw


def _write(root: Path, rel: str, data: bytes = b"x") -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


class RuntimeProfileSelectionTests(unittest.TestCase):
    def _build_tree(self, root: Path) -> None:
        # Required MVP runtime.
        for name in (
            "MVPlatform.exe",
            "MVP_Console.exe",
            "MVP_QApp.exe",
            "QAppSimulator.exe",
            "QAppScriptTest.exe",
            "MVP_ParaTuning.exe",
            "MVPScriptTest.exe",
            "MVPUserManager.exe",
            "MVP_BaseLib.dll",
            "MVP_ImgProcLib.dll",
            "WebApi.dll",
            "opencv_world341.dll",
            "onnxruntime.dll",
            "tcc.dll",
            "PCPH_User.dll",
            "camera_sdk.dll",
        ):
            _write(root, name)
        _write(root, "runtime.cfg")
        _write(root, "runtime.tdk")
        _write(root, "layout.map")
        _write(root, "weights.bin")
        _write(root, "ConfigRuleMain.xml")
        _write(root, "HikPara.xml")
        _write(root, "DahuaPara.xml")
        for rel in (
            "Com_dll/foo.dll",
            "Com_depend/bar.dll",
            "tcc/lib/tcclib.dll",
            "pyLib/site.py",
            "pyLib/native.pyd",
            "UITemplate/Main.ui",
            "Lib/helper.dll",
            "DLLs/extra.dll",
            "LocatorWrap/locator.dll",
            "PCP/pcp.dll",
            "Qt/Qt5.9.9/5.9.9/msvc2017_64/bin/Qt5Core.dll",
            "Qt/Qt5.9.9/5.9.9/msvc2017_64/plugins/platforms/qwindows.dll",
            "Qt/Qt5.9.9/5.9.9/msvc2017_64/plugins/imageformats/qjpeg.dll",
            "Qt/Qt5.9.9/5.9.9/msvc2017_64/plugins/styles/qwindowsvistastyle.dll",
            "Qt/Qt5.9.9/5.9.9/msvc2017_64/plugins/sqldrivers/qsqlite.dll",
            "Qt/Qt5.9.9/5.9.9/msvc2017_64/plugins/iconengines/qsvgicon.dll",
            # Qt also searches these beside the executable.
            "platforms/qwindows.dll",
            "imageformats/qjpeg.dll",
            "iconengines/qsvgicon.dll",
            "sqldrivers/qsqlite.dll",
            "styles/qwindowsvistastyle.dll",
        ):
            _write(root, rel)
        # Excluded dev/project data.
        for rel in (
            "Project/Demo.xml",
            "Project/companion/main.c",
            "BackupProject/Demo.xml",
            "log/run.log",
            "Crash/dump.dmp",
            "docs/manual.md",
            "help/index.html",
            "samples/demo.exe",
            "examples/demo.dll",
            "Qt/Qt5.9.9/Tools/designer.exe",
            "Qt/Qt5.9.9/5.9.9/msvc2017_64/Toolchain/clang/clang.exe",
            "QtCreator/bin/qtcreator.exe",
            "MaintenanceTool.exe",
            "vcredist/vc_redist.x64.exe",
            ".git/config",
            "cache/blob.dat",
            "symbols/app.pdb",
            "app.pdb",
            "vld_x64.dll",
            "unrelated/readme.md",
            "unrelated/extra.dll",
            "other.xml",
        ):
            _write(root, rel)

    def test_minimal_includes_required_runtime_and_excludes_dev_data(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "runtime"
            root.mkdir()
            self._build_tree(root)
            result = hb._select_runtime_files(root, "minimal")
            paths = {item["path"] for item in result["files"]}

            for expected in (
                "MVPlatform.exe",
                "MVP_BaseLib.dll",
                "WebApi.dll",
                "opencv_world341.dll",
                "onnxruntime.dll",
                "tcc.dll",
                "PCPH_User.dll",
                "camera_sdk.dll",
                "runtime.cfg",
                "runtime.tdk",
                "layout.map",
                "weights.bin",
                "ConfigRuleMain.xml",
                "HikPara.xml",
                "DahuaPara.xml",
                "Com_dll/foo.dll",
                "Com_depend/bar.dll",
                "tcc/lib/tcclib.dll",
                "pyLib/site.py",
                "UITemplate/Main.ui",
                "Lib/helper.dll",
                "DLLs/extra.dll",
                "LocatorWrap/locator.dll",
                "PCP/pcp.dll",
                "Qt/Qt5.9.9/5.9.9/msvc2017_64/bin/Qt5Core.dll",
                "Qt/Qt5.9.9/5.9.9/msvc2017_64/plugins/platforms/qwindows.dll",
                "Qt/Qt5.9.9/5.9.9/msvc2017_64/plugins/imageformats/qjpeg.dll",
                "Qt/Qt5.9.9/5.9.9/msvc2017_64/plugins/styles/qwindowsvistastyle.dll",
                "Qt/Qt5.9.9/5.9.9/msvc2017_64/plugins/sqldrivers/qsqlite.dll",
                "Qt/Qt5.9.9/5.9.9/msvc2017_64/plugins/iconengines/qsvgicon.dll",
                "platforms/qwindows.dll",
                "imageformats/qjpeg.dll",
                "iconengines/qsvgicon.dll",
                "sqldrivers/qsqlite.dll",
                "styles/qwindowsvistastyle.dll",
            ):
                self.assertIn(expected, paths)
            for excluded in (
                "Project/Demo.xml",
                "BackupProject/Demo.xml",
                "log/run.log",
                "Crash/dump.dmp",
                "docs/manual.md",
                "help/index.html",
                "samples/demo.exe",
                "examples/demo.dll",
                "Qt/Qt5.9.9/Tools/designer.exe",
                "QtCreator/bin/qtcreator.exe",
                "MaintenanceTool.exe",
                "vcredist/vc_redist.x64.exe",
                ".git/config",
                "cache/blob.dat",
                "symbols/app.pdb",
                "app.pdb",
                "vld_x64.dll",
                "unrelated/extra.dll",
                "other.xml",
            ):
                self.assertNotIn(excluded, paths)

            self.assertGreater(result["included_bytes"], 0)
            self.assertGreater(result["excluded_files"], 0)
            reasons = result["excluded_reasons"]
            for reason in (
                "project_or_backup",
                "logs_or_crash",
                "help_samples_examples",
                "dev_toolchain",
                "vcs_or_cache",
                "debug_symbols",
            ):
                self.assertIn(reason, reasons)
            self.assertIn("root_launcher", result["included_reasons"])
            self.assertIn("qt_runtime", result["included_reasons"])
            self.assertIn("profile_directory", result["included_reasons"])

    def test_full_scans_broad_runtime_but_still_excludes_project_logs_dev(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "runtime"
            root.mkdir()
            self._build_tree(root)
            result = hb._select_runtime_files(root, "full")
            paths = {item["path"] for item in result["files"]}
            self.assertIn("unrelated/extra.dll", paths)
            self.assertIn("MVPlatform.exe", paths)
            for excluded in (
                "Project/Demo.xml",
                "BackupProject/Demo.xml",
                "log/run.log",
                "Crash/dump.dmp",
                "docs/manual.md",
                "Qt/Qt5.9.9/Tools/designer.exe",
                "QtCreator/bin/qtcreator.exe",
                "MaintenanceTool.exe",
                "other.xml",
            ):
                self.assertNotIn(excluded, paths)
            self.assertIn("ConfigRuleMain.xml", paths)


class RuntimeIncrementalPublishTests(unittest.TestCase):
    def _root(self, td: str) -> Path:
        root = Path(td) / "runtime"
        root.mkdir()
        _write(root, "a.dll", b"aaaa")
        _write(root, "b.dll", b"bbbb")
        return root

    def test_first_publish_second_skips_changed_reuploads_removed_drops(self):
        with tempfile.TemporaryDirectory() as td:
            root = self._root(td)
            hub = FakeHub()

            first = hb.publish_runtime_to_hub(hub, root, repo_ref="runtime", profile="full", apply=True)
            self.assertTrue(first["applied"])
            self.assertTrue(first["changed"])
            self.assertEqual(2, first["upload_summary"]["uploaded_files"])
            self.assertEqual(2, len(hub.upload_calls))
            self.assertEqual(1, len(hub.commit_calls))
            self.assertEqual(2, first["schema_version"])
            manifest_files = {item["path"]: item for item in hub.manifest["files"]}
            self.assertIn("attachment_id", manifest_files["a.dll"])

            second = hb.publish_runtime_to_hub(hub, root, repo_ref="runtime", profile="full", apply=True)
            self.assertTrue(second["applied"])
            self.assertFalse(second["changed"])
            self.assertEqual("applied_to_hub_noop", second["effect_tier"])
            self.assertEqual(2, second["upload_summary"]["skipped_unchanged"])
            self.assertEqual(8, second["upload_summary"]["bytes_saved"])
            self.assertEqual(2, len(hub.upload_calls))  # no new uploads
            self.assertEqual(1, len(hub.commit_calls))  # no new commit

            _write(root, "a.dll", b"zzzz")
            third = hb.publish_runtime_to_hub(hub, root, repo_ref="runtime", profile="full", apply=True)
            self.assertTrue(third["changed"])
            self.assertEqual(1, third["upload_summary"]["uploaded_files"])
            self.assertEqual(3, len(hub.upload_calls))
            self.assertEqual(2, len(hub.commit_calls))
            new_manifest = {item["path"]: item for item in hub.manifest["files"]}
            self.assertNotEqual(
                manifest_files["a.dll"]["attachment_id"],
                new_manifest["a.dll"]["attachment_id"],
            )

            (root / "b.dll").unlink()
            fourth = hb.publish_runtime_to_hub(hub, root, repo_ref="runtime", profile="full", apply=True)
            self.assertTrue(fourth["changed"])
            self.assertEqual(1, fourth["upload_summary"]["removed_files"])
            self.assertEqual(["b.dll"], fourth["upload_summary"]["removed_paths"])
            remaining = {item["path"] for item in hub.manifest["files"]}
            self.assertEqual({"a.dll"}, remaining)
            self.assertEqual(3, len(hub.upload_calls))  # removal uploads nothing

            fifth = hb.publish_runtime_to_hub(hub, root, repo_ref="runtime", profile="full", apply=True)
            self.assertFalse(fifth["changed"])
            self.assertEqual(3, len(hub.commit_calls))

    def test_zero_byte_file_is_skipped_unchanged(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "runtime"
            root.mkdir()
            _write(root, "empty.dll", b"")
            hub = FakeHub()
            first = hb.publish_runtime_to_hub(hub, root, repo_ref="runtime", profile="full", apply=True)
            self.assertTrue(first["changed"])
            self.assertEqual(1, first["upload_summary"]["uploaded_files"])
            uploads = len(hub.upload_calls)
            commits = len(hub.commit_calls)

            second = hb.publish_runtime_to_hub(hub, root, repo_ref="runtime", profile="full", apply=True)
            self.assertFalse(second["changed"])
            self.assertEqual(1, second["upload_summary"]["skipped_unchanged"])
            self.assertEqual(0, second["upload_summary"]["uploaded_files"])
            self.assertEqual(uploads, len(hub.upload_calls))
            self.assertEqual(commits, len(hub.commit_calls))

    def test_preview_reports_profile_and_skips_without_uploading(self):
        with tempfile.TemporaryDirectory() as td:
            root = self._root(td)
            hub = FakeHub()
            preview = hb.publish_runtime_to_hub(hub, root, repo_ref="runtime", profile="full", apply=False)
            self.assertFalse(preview["applied"])
            self.assertTrue(preview["changed"])
            self.assertEqual(0, len(hub.upload_calls))
            self.assertEqual(2, preview["profile_summary"]["included_files"])
            self.assertIsInstance(preview["profile_summary"]["excluded_reasons"], dict)
            self.assertEqual(2, preview["upload_summary"]["pending_upload_files"])

            hb.publish_runtime_to_hub(hub, root, repo_ref="runtime", profile="full", apply=True)
            after = hb.publish_runtime_to_hub(hub, root, repo_ref="runtime", profile="full", apply=False)
            self.assertFalse(after["changed"])
            self.assertEqual(2, after["upload_summary"]["skipped_unchanged"])
            self.assertEqual(2, len(hub.upload_calls))


class RuntimeChunkingTests(unittest.TestCase):
    def setUp(self):
        self._old_max = hb.MAX_ATTACHMENT_BYTES
        self._old_chunk = hb.RUNTIME_CHUNK_BYTES
        hb.MAX_ATTACHMENT_BYTES = 10
        hb.RUNTIME_CHUNK_BYTES = 4

    def tearDown(self):
        hb.MAX_ATTACHMENT_BYTES = self._old_max
        hb.RUNTIME_CHUNK_BYTES = self._old_chunk

    def test_oversized_file_is_chunked_and_pull_reassembles_exact_sha(self):
        data = b"0123456789A"  # 11 bytes > 10-byte (simulated) attachment limit
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "runtime"
            root.mkdir()
            _write(root, "big.dll", data)
            hub = FakeHub()
            published = hb.publish_runtime_to_hub(
                hub, root, repo_ref="runtime", profile="full", apply=True
            )
            self.assertTrue(published["changed"])
            self.assertEqual(3, len(hub.upload_calls))
            self.assertEqual(3, published["upload_summary"]["uploaded_chunks"])
            self.assertEqual(1, published["upload_summary"]["chunked_files"])
            entry = hub.manifest["files"][0]
            self.assertNotIn("attachment_id", entry)
            self.assertEqual(3, len(entry["chunks"]))
            self.assertEqual([0, 1, 2], [c["index"] for c in entry["chunks"]])
            self.assertEqual([0, 4, 8], [c["offset"] for c in entry["chunks"]])
            self.assertEqual([4, 4, 3], [c["size"] for c in entry["chunks"]])
            # Display names follow the runtime/<path>.partNNN convention.
            self.assertEqual(
                "runtime/big.dll.part000", hub.upload_calls[0]["display_name"]
            )

            target = Path(td) / "target"
            pulled = hb.pull_runtime_from_hub(hub, "runtime", target_dir=target, apply=True)
            self.assertTrue(pulled["applied"])
            self.assertEqual(3, pulled["files"][0]["chunks_count"])
            self.assertEqual(data, (target / "big.dll").read_bytes())
            self.assertEqual(
                hashlib.sha256(data).hexdigest(),
                hashlib.sha256((target / "big.dll").read_bytes()).hexdigest(),
            )

    def test_pull_rejects_duplicate_chunk_index_and_unsafe_paths(self):
        with tempfile.TemporaryDirectory() as td:
            good_sha = hashlib.sha256(b"abcd").hexdigest()
            hub = FakeHub()
            hub.manifest = {
                "schema_version": 2,
                "kind": "vision-runtime",
                "delivery_id": "a" * 64,
                "files": [{
                    "path": "x.dll",
                    "size": 8,
                    "sha256": good_sha,
                    "chunks": [
                        {"index": 0, "offset": 0, "size": 4, "sha256": good_sha, "attachment_id": "a"},
                        {"index": 0, "offset": 4, "size": 4, "sha256": good_sha, "attachment_id": "b"},
                    ],
                }],
            }
            with self.assertRaises(ValidationError):
                hb.pull_runtime_from_hub(hub, "runtime", target_dir=Path(td) / "t1", apply=True)

            hub.manifest = {
                "schema_version": 2,
                "kind": "vision-runtime",
                "delivery_id": "b" * 64,
                "files": [{
                    "path": "../escape.dll",
                    "size": 4,
                    "sha256": good_sha,
                    "attachment_id": "a",
                }],
            }
            with self.assertRaises(ValidationError):
                hb.pull_runtime_from_hub(hub, "runtime", target_dir=Path(td) / "t2", apply=True)

            hub.manifest["files"][0]["path"] = "C:/Windows/escape.dll"
            with self.assertRaises(ValidationError):
                hb.pull_runtime_from_hub(hub, "runtime", target_dir=Path(td) / "t3", apply=True)

            hub.manifest["files"] = [{
                "path": "zero.dll",
                "size": 4,
                "sha256": good_sha,
                "chunks": [],
            }]
            with self.assertRaises(ValidationError):
                hb.pull_runtime_from_hub(hub, "runtime", target_dir=Path(td) / "t4", apply=True)

    def test_v1_manifest_still_pulls(self):
        payload = b"legacy"
        sha = hashlib.sha256(payload).hexdigest()
        with tempfile.TemporaryDirectory() as td:
            hub = FakeHub()
            hub.attachments["att-1"] = payload
            hub.manifest = {
                "schema_version": 1,
                "kind": "vision-runtime",
                "delivery_id": "c" * 64,
                "files": [{"path": "legacy.dll", "size": len(payload), "sha256": sha}],
                "attachments": [{
                    "path": "legacy.dll",
                    "size": len(payload),
                    "sha256": sha,
                    "attachment_id": "att-1",
                    "source": "C:/old/source/legacy.dll",
                }],
            }
            target = Path(td) / "target"
            preview = hb.pull_runtime_from_hub(hub, "runtime", target_dir=target, apply=False)
            self.assertEqual(1, preview["schema_version"])
            self.assertFalse(preview["files"][0]["chunked"])
            pulled = hb.pull_runtime_from_hub(hub, "runtime", target_dir=target, apply=True)
            self.assertTrue(pulled["applied"])
            self.assertEqual(payload, (target / "legacy.dll").read_bytes())


class RuntimePackAndResumeTests(unittest.TestCase):
    def test_many_small_files_pack_into_one_upload_and_pull_skips_existing(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "runtime"
            root.mkdir()
            payloads = {}
            for index in range(12):
                rel = f"f{index:02d}.dll"
                data = (f"payload-{index}-".encode("utf-8") * (index + 1))
                _write(root, rel, data)
                payloads[rel] = data
            hub = FakeHub()
            published = hb.publish_runtime_to_hub(
                hub, root, repo_ref="runtime", profile="full", apply=True
            )
            self.assertEqual(3, published["schema_version"])
            self.assertEqual(1, len(hub.upload_calls))
            self.assertTrue(hub.upload_calls[0]["display_name"].startswith("runtime/packs/"))
            self.assertEqual(1, published["upload_summary"]["uploaded_packs"])
            self.assertEqual(12, published["upload_summary"]["packed_files"])
            self.assertEqual(12, published["upload_summary"]["uploaded_files"])
            self.assertEqual(1, published["upload_summary"]["transfer_requests"])
            manifest = hub.manifest
            self.assertEqual(3, manifest["schema_version"])
            self.assertEqual(1, len(manifest["packs"]))
            entries = {item["path"]: item for item in manifest["files"]}
            self.assertEqual(set(payloads), set(entries))
            offsets = []
            for rel, item in entries.items():
                self.assertIn("pack_id", item)
                self.assertNotIn("attachment_id", item)
                offsets.append(item["pack_offset"])
            pack_meta = next(iter(manifest["packs"].values()))
            self.assertEqual(sum(len(data) for data in payloads.values()), pack_meta["size"])
            self.assertEqual(sorted(offsets), sorted(set(offsets)))

            again = hb.publish_runtime_to_hub(
                hub, root, repo_ref="runtime", profile="full", apply=True
            )
            self.assertFalse(again["changed"])
            self.assertEqual(3, again["schema_version"])
            self.assertEqual(1, len(hub.upload_calls))
            self.assertEqual(1, len(hub.commit_calls))

            target = Path(td) / "target"
            pulled = hb.pull_runtime_from_hub(hub, "runtime", target_dir=target, apply=True)
            self.assertTrue(pulled["applied"])
            self.assertEqual(12, pulled["download_summary"]["downloaded_files"])
            self.assertEqual(1, pulled["download_summary"]["downloaded_packs"])
            self.assertEqual(1, len(hub.download_calls))
            for rel, data in payloads.items():
                self.assertEqual(data, (target / rel).read_bytes())

            before = len(hub.download_calls)
            cached = hb.pull_runtime_from_hub(hub, "runtime", target_dir=target, apply=True)
            self.assertEqual(12, cached["download_summary"]["skipped_unchanged"])
            self.assertEqual(0, cached["download_summary"]["downloaded_files"])
            self.assertEqual(before, len(hub.download_calls))

            (target / "f03.dll").write_bytes(b"corrupted")
            (target / "f07.dll").unlink()
            repaired = hb.pull_runtime_from_hub(hub, "runtime", target_dir=target, apply=True)
            self.assertEqual(10, repaired["download_summary"]["skipped_unchanged"])
            self.assertEqual(2, repaired["download_summary"]["downloaded_files"])
            self.assertEqual(before + 1, len(hub.download_calls))
            self.assertEqual(payloads["f03.dll"], (target / "f03.dll").read_bytes())
            self.assertEqual(payloads["f07.dll"], (target / "f07.dll").read_bytes())

    def test_pack_grouping_respects_target_and_keeps_reversible_offsets(self):
        old_target = hb.RUNTIME_PACK_TARGET_BYTES
        old_entry = hb.RUNTIME_PACK_MAX_ENTRY_BYTES
        old_min = hb.RUNTIME_PACK_MIN_FILES
        hb.RUNTIME_PACK_TARGET_BYTES = 10
        hb.RUNTIME_PACK_MAX_ENTRY_BYTES = 10
        hb.RUNTIME_PACK_MIN_FILES = 4
        try:
            with tempfile.TemporaryDirectory() as td:
                root = Path(td) / "runtime"
                root.mkdir()
                payloads = {}
                for index in range(8):
                    rel = f"g{index:02d}.dll"
                    data = bytes([65 + index]) * 4
                    _write(root, rel, data)
                    payloads[rel] = data
                hub = FakeHub()
                published = hb.publish_runtime_to_hub(
                    hub, root, repo_ref="runtime", profile="full", apply=True
                )
                self.assertEqual(4, len(hub.upload_calls))
                self.assertEqual(4, published["upload_summary"]["uploaded_packs"])
                self.assertEqual(4, len(hub.manifest["packs"]))
                by_pack = {}
                for item in hub.manifest["files"]:
                    by_pack.setdefault(item["pack_id"], []).append(item)
                self.assertEqual(4, len(by_pack))
                for items in by_pack.values():
                    offsets = sorted(item["pack_offset"] for item in items)
                    self.assertEqual([0, 4], offsets)
                target = Path(td) / "target"
                hb.pull_runtime_from_hub(hub, "runtime", target_dir=target, apply=True)
                for rel, data in payloads.items():
                    self.assertEqual(data, (target / rel).read_bytes())
        finally:
            hb.RUNTIME_PACK_TARGET_BYTES = old_target
            hb.RUNTIME_PACK_MAX_ENTRY_BYTES = old_entry
            hb.RUNTIME_PACK_MIN_FILES = old_min

    def test_repack_migrates_unpacked_runtime_into_packs(self):
        old_min = hb.RUNTIME_PACK_MIN_FILES
        old_target = hb.RUNTIME_PACK_TARGET_BYTES
        try:
            with tempfile.TemporaryDirectory() as td:
                root = Path(td) / "runtime"
                root.mkdir()
                payloads = {}
                for index in range(8):
                    rel = f"h{index:02d}.dll"
                    data = f"legacy-{index}".encode("utf-8")
                    _write(root, rel, data)
                    payloads[rel] = data
                hub = FakeHub()
                hb.RUNTIME_PACK_MIN_FILES = 999
                hb.RUNTIME_PACK_TARGET_BYTES = 99 * 1024 * 1024
                legacy = hb.publish_runtime_to_hub(
                    hub, root, repo_ref="runtime", profile="full", apply=True
                )
                self.assertEqual(2, legacy["schema_version"])
                self.assertEqual(8, len(hub.upload_calls))
                hb.RUNTIME_PACK_MIN_FILES = 4
                hb.RUNTIME_PACK_TARGET_BYTES = 100
                migrated = hb.publish_runtime_to_hub(
                    hub, root, repo_ref="runtime", profile="full", apply=True, repack=True
                )
                self.assertEqual(3, migrated["schema_version"])
                self.assertEqual(1, migrated["upload_summary"]["uploaded_packs"])
                self.assertEqual(8, migrated["upload_summary"]["packed_files"])
                self.assertEqual(9, len(hub.upload_calls))
                target = Path(td) / "target"
                hb.pull_runtime_from_hub(hub, "runtime", target_dir=target, apply=True)
                for rel, data in payloads.items():
                    self.assertEqual(data, (target / rel).read_bytes())
        finally:
            hb.RUNTIME_PACK_MIN_FILES = old_min
            hb.RUNTIME_PACK_TARGET_BYTES = old_target

    def test_v2_direct_manifest_skips_unchanged_local_files(self):
        payloads = {"a.dll": b"alpha", "b.dll": b"beta"}
        with tempfile.TemporaryDirectory() as td:
            hub = FakeHub()
            files = []
            for index, (rel, data) in enumerate(payloads.items(), start=1):
                aid = f"att-{index}"
                hub.attachments[aid] = data
                files.append({
                    "path": rel,
                    "size": len(data),
                    "sha256": hashlib.sha256(data).hexdigest(),
                    "attachment_id": aid,
                })
            hub.manifest = {
                "schema_version": 2,
                "kind": "vision-runtime",
                "delivery_id": "d" * 64,
                "files": files,
            }
            target = Path(td) / "target"
            first = hb.pull_runtime_from_hub(hub, "runtime", target_dir=target, apply=True)
            self.assertEqual(2, first["download_summary"]["downloaded_files"])
            self.assertEqual(2, len(hub.download_calls))
            second = hb.pull_runtime_from_hub(hub, "runtime", target_dir=target, apply=True)
            self.assertEqual(2, second["download_summary"]["skipped_unchanged"])
            self.assertEqual(2, len(hub.download_calls))
            (target / "a.dll").write_bytes(b"stale")
            third = hb.pull_runtime_from_hub(hub, "runtime", target_dir=target, apply=True)
            self.assertEqual(1, third["download_summary"]["downloaded_files"])
            self.assertEqual(3, len(hub.download_calls))
            self.assertEqual(b"alpha", (target / "a.dll").read_bytes())


if __name__ == "__main__":
    unittest.main()
