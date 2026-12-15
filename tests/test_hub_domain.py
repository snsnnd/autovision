"""Tests for `vision_cli` Hub domain (`hub auth/status/search/publish/pull/deps-*`) using an OpenAPI stub server."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import io
import json
import re
import tempfile
import threading
import unittest
import urllib.parse
import uuid
from email.parser import BytesParser
from email.policy import default as email_policy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from vision_cli import cli, env_snapshot, history_store as hs, hub_bundle as hb, hub_client as hc, xml_store as xs
from vision_cli.config import RuntimeConfig
from vision_cli.domains import hub as hub_dom, memo as memo_dom, project as proj_dom, script as script_dom
from vision_cli.errors import ConflictError, UsageError, ValidationError


def _make_isolated_cfg(root: Path, name: str) -> RuntimeConfig:
    base = root / name
    bin_dir = base / "bin"
    com_dll = bin_dir / "Com_dll"
    proj_dir = base / "projects"
    state_dir = base / "state"
    com_dll.mkdir(parents=True, exist_ok=True)
    proj_dir.mkdir(parents=True, exist_ok=True)
    state_dir.mkdir(parents=True, exist_ok=True)
    return RuntimeConfig.load(bin_dir=bin_dir, project_dir=proj_dir, state_dir=state_dir)


class _StubHubState:
    """In-memory state machine mimicking Hub OpenAPI v0.8.0 endpoints."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.user_token = "user_tok_secret_123456"
        self.agent_token = "hub_agent_" + ("a" * 64)
        self.projects: dict[str, dict] = {
            "11111111-1111-4111-8111-111111111111": {
                "id": "11111111-1111-4111-8111-111111111111",
                "slug": "vision-assets",
                "name": "视觉工程资产库",
                "description": "过往视觉工程与知识库",
                "state": "active",
                "version": 1,
                "created_at": "2026-12-07T00:00:00Z",
            }
        }
        self.repos: dict[str, dict] = {}
        # repo_id -> {branch_full: [commit_oid, ...]}
        self.branches: dict[str, dict[str, str]] = {}
        # commit_oid -> {path: bytes}
        self.commits: dict[str, dict[str, bytes]] = {}
        # blob_oid -> bytes
        self.blobs: dict[str, bytes] = {}
        # attachment_id -> {meta: dict, data: bytes}
        self.attachments: dict[str, dict] = {}
        self.next_seq = 1
        self.create_repo(
            "11111111-1111-4111-8111-111111111111",
            slug="common-deps",
            name="公共依赖库",
            repo_id="22222222-2222-4222-8222-222222222222",
        )

    def _oid(self, seed: str) -> str:
        self.next_seq += 1
        return hashlib.sha1(f"{seed}:{self.next_seq}".encode("utf-8")).hexdigest()

    def create_repo(self, project_id: str, *, slug: str, name: str, description: str = "", default_branch: str = "main", repo_id: str | None = None) -> dict:
        rid = repo_id or str(uuid.uuid4())
        repo = {
            "id": rid,
            "project_id": project_id,
            "slug": slug,
            "name": name,
            "description": description,
            "default_branch": default_branch,
            "object_format": "sha1",
            "state": "ready",
            "version": 1,
            "created_by": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
            "created_at": "2026-12-07T00:00:00Z",
            "clone_url": f"/git/{rid}.git",
        }
        self.repos[rid] = repo
        self.branches[rid] = {}
        return repo

    def resolve_ref(self, repo_id: str, ref: str | None) -> str | None:
        if repo_id not in self.repos:
            return None
        if ref and re.fullmatch(r"[0-9a-f]{40}", ref):
            return ref if ref in self.commits else None
        branch_map = self.branches.get(repo_id, {})
        if not ref:
            ref = f"refs/heads/{self.repos[repo_id]['default_branch']}"
        if ref in branch_map:
            return branch_map[ref]
        if f"refs/heads/{ref}" in branch_map:
            return branch_map[f"refs/heads/{ref}"]
        return None


def _start_stub_hub() -> tuple[ThreadingHTTPServer, _StubHubState, str]:
    state = _StubHubState()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:  # pragma: no cover
            return

        def _send_json(self, code: int, obj: dict) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("X-Request-Id", "req-stub-1")
            self.end_headers()
            self.wfile.write(raw)

        def _err(self, code: int, hub_code: str, msg: str) -> None:
            self._send_json(code, {"error": {"code": hub_code, "message": msg, "request_id": "req-stub-1", "details": {}}})

        def _check_auth(self, *, write_branch: str | None = None, allow_agent_write: bool = True) -> str | None:
            auth = self.headers.get("Authorization", "")
            if not auth.startswith("Bearer "):
                self._err(401, "UNAUTHENTICATED", "Missing token")
                return None
            tok = auth[7:].strip()
            if tok == state.user_token:
                return "user"
            if tok == state.agent_token:
                if write_branch is not None:
                    if not allow_agent_write or not write_branch.startswith("refs/heads/agent/"):
                        self._err(403, "PERMISSION_DENIED", "Agent token restricted to refs/heads/agent/*")
                        return None
                return "agent"
            self._err(401, "UNAUTHENTICATED", "Invalid token")
            return None

        def do_GET(self) -> None:
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)

            if path == "/health/live":
                self._send_json(200, {"status": "alive"})
                return
            if path == "/health/ready":
                self._send_json(200, {"status": "ready", "database": True, "fts5": True, "initialized": True})
                return

            actor = self._check_auth()
            if actor is None:
                return

            if path == "/api/v1/me":
                self._send_json(200, {"id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa", "username": "admin" if actor == "user" else "agent-bot", "actor_type": actor})
                return

            if path == "/api/v1/projects":
                self._send_json(200, {"items": list(state.projects.values()), "next_cursor": None})
                return

            m = re.fullmatch(r"/api/v1/projects/([^/]+)", path)
            if m:
                p = state.projects.get(m.group(1))
                if not p:
                    self._err(404, "NOT_FOUND", "Project not found")
                    return
                self._send_json(200, p)
                return

            m = re.fullmatch(r"/api/v1/projects/([^/]+)/repositories", path)
            if m:
                pid = m.group(1)
                if pid not in state.projects:
                    self._err(404, "NOT_FOUND", "Project not found")
                    return
                items = [r for r in state.repos.values() if r["project_id"] == pid]
                self._send_json(200, {"items": items, "next_cursor": None})
                return

            m = re.fullmatch(r"/api/v1/repositories/([^/]+)", path)
            if m:
                r = state.repos.get(m.group(1))
                if not r:
                    self._err(404, "NOT_FOUND", "Repo not found")
                    return
                self._send_json(200, r)
                return

            m = re.fullmatch(r"/api/v1/repositories/([^/]+)/refs", path)
            if m:
                rid = m.group(1)
                if rid not in state.repos:
                    self._err(404, "NOT_FOUND", "Repo not found")
                    return
                items = [
                    {"name": b.removeprefix("refs/heads/"), "type": "branch", "oid": oid}
                    for b, oid in sorted(state.branches.get(rid, {}).items())
                ]
                self._send_json(200, {"items": items})
                return

            m = re.fullmatch(r"/api/v1/repositories/([^/]+)/tree", path)
            if m:
                rid = m.group(1)
                ref = (qs.get("ref") or [None])[0]
                subpath = ((qs.get("path") or [""])[0]).strip("/")
                oid = state.resolve_ref(rid, ref)
                if not oid:
                    self._err(409, "REF_NOT_FOUND", "Ref not found")
                    return
                files = state.commits[oid]
                prefix = f"{subpath}/" if subpath else ""
                seen_dirs: set[str] = set()
                items: list[dict] = []
                for fpath, raw in sorted(files.items()):
                    if prefix and not fpath.startswith(prefix):
                        continue
                    rem = fpath[len(prefix):]
                    if "/" in rem:
                        dname = rem.split("/", 1)[0]
                        dpath = f"{prefix}{dname}"
                        if dpath not in seen_dirs:
                            seen_dirs.add(dpath)
                            items.append({"name": dname, "path": dpath, "type": "tree", "mode": "040000", "oid": "0" * 40, "size": None})
                    else:
                        boid = hc.git_blob_sha1(raw)
                        state.blobs[boid] = raw
                        items.append({"name": rem, "path": fpath, "type": "blob", "mode": "100644", "oid": boid, "size": len(raw)})
                self._send_json(200, {"ref": ref or "HEAD", "oid": oid, "path": subpath, "items": items, "truncated": False})
                return

            m = re.fullmatch(r"/api/v1/repositories/([^/]+)/blobs/([0-9a-f]{40})", path)
            if m:
                rid, boid = m.group(1), m.group(2)
                if rid not in state.repos or boid not in state.blobs:
                    self._err(404, "NOT_FOUND", "Blob not found")
                    return
                raw = state.blobs[boid]
                self._send_json(200, {"oid": boid, "size": len(raw), "encoding": "base64", "content": base64.b64encode(raw).decode("ascii")})
                return

            m = re.fullmatch(r"/api/v1/repositories/([^/]+)/knowledge/tree", path)
            if m:
                rid = m.group(1)
                ref = (qs.get("ref") or [None])[0]
                oid = state.resolve_ref(rid, ref)
                if not oid:
                    self._send_json(200, {"ref": ref or "main", "resolved_oid": None, "root": ".hub/knowledge", "items": [], "truncated": False})
                    return
                items = [
                    {"path": p, "name": Path(p).name, "type": "page", "size": len(raw)}
                    for p, raw in sorted(state.commits[oid].items())
                    if p.startswith(".hub/knowledge/") and p.endswith(".md")
                ]
                self._send_json(200, {"ref": ref or "main", "resolved_oid": oid, "root": ".hub/knowledge", "items": items, "truncated": False})
                return

            m = re.fullmatch(r"/api/v1/repositories/([^/]+)/knowledge/page", path)
            if m:
                rid = m.group(1)
                kpath = (qs.get("path") or [""])[0]
                oid = state.resolve_ref(rid, (qs.get("oid") or qs.get("ref") or [None])[0])
                if not oid or kpath not in state.commits[oid]:
                    self._err(404, "NOT_FOUND", "Knowledge page not found")
                    return
                raw = state.commits[oid][kpath]
                text = raw.decode("utf-8")
                title = Path(kpath).name
                for ln in text.splitlines():
                    if ln.startswith("# "):
                        title = ln[2:].strip()
                        break
                self._send_json(200, {
                    "ref": (qs.get("ref") or [oid])[0],
                    "source_oid": oid,
                    "path": kpath,
                    "title": title,
                    "blob_oid": hc.git_blob_sha1(raw),
                    "size": len(raw),
                    "content": text,
                })
                return

            if path == "/api/v1/knowledge/search":
                q = (qs.get("q") or [""])[0]
                limit = int((qs.get("limit") or ["20"])[0])
                global_hits: list[dict] = []
                for rid, repo in sorted(state.repos.items()):
                    oid = state.resolve_ref(rid, None)
                    if not oid:
                        continue
                    for p, raw in sorted(state.commits[oid].items()):
                        if not (p.startswith(".hub/knowledge/") and p.endswith(".md")):
                            continue
                        text = raw.decode("utf-8", errors="replace")
                        cnt = text.count(q)
                        if cnt > 0:
                            idx = text.find(q)
                            snip = text[max(0, idx - 20) : idx + 60].replace("\n", " ")
                            title = p
                            for ln in text.splitlines():
                                if ln.startswith("# "):
                                    title = ln[2:].strip()
                                    break
                            global_hits.append({
                                "repository_id": rid,
                                "project_id": repo["project_id"],
                                "repository_slug": repo["slug"],
                                "repository_name": repo["name"],
                                "path": p,
                                "title": title,
                                "snippet": snip,
                                "score": float(cnt),
                                "source_oid": oid,
                                "blob_oid": hc.git_blob_sha1(raw),
                            })
                global_hits.sort(key=lambda x: (-x["score"], x["repository_id"], x["path"]))
                self._send_json(200, {"query": q, "limit": limit, "hits": global_hits[:limit]})
                return

            m = re.fullmatch(r"/api/v1/repositories/([^/]+)/knowledge/search", path)
            if m:
                rid = m.group(1)
                q = (qs.get("q") or [""])[0]
                limit = int((qs.get("limit") or ["20"])[0])
                oid = state.resolve_ref(rid, None)
                if not oid:
                    self._send_json(200, {"query": q, "status": "empty", "indexed_oid": None, "hits": []})
                    return
                hits = []
                for p, raw in sorted(state.commits[oid].items()):
                    if not (p.startswith(".hub/knowledge/") and p.endswith(".md")):
                        continue
                    text = raw.decode("utf-8", errors="replace")
                    cnt = text.count(q)
                    if cnt > 0:
                        idx = text.find(q)
                        snip = text[max(0, idx - 20) : idx + 60].replace("\n", " ")
                        title = p
                        for ln in text.splitlines():
                            if ln.startswith("# "):
                                title = ln[2:].strip()
                                break
                        hits.append({"path": p, "title": title, "snippet": snip, "score": float(cnt), "source_oid": oid})
                hits.sort(key=lambda x: x["score"], reverse=True)
                self._send_json(200, {"query": q, "status": "ready", "indexed_oid": oid, "hits": hits[:limit]})
                return

            m = re.fullmatch(r"/api/v1/attachments/([^/]+)/content", path)
            if m:
                att = state.attachments.get(m.group(1))
                if not att:
                    self._err(404, "NOT_FOUND", "Attachment not found")
                    return
                raw = att["data"]
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return

            self._err(404, "NOT_FOUND", f"Unknown GET {path}")

        def do_POST(self) -> None:
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path
            length = int(self.headers.get("Content-Length", "0") or "0")
            body = self.rfile.read(length) if length > 0 else b""

            if path == "/api/v1/auth/login":
                req = json.loads(body.decode("utf-8"))
                if req.get("username") == "admin" and req.get("password") == "pass-2026":
                    self._send_json(200, {
                        "access_token": state.user_token,
                        "token_type": "Bearer",
                        "expires_at": "2026-12-08T00:00:00Z",
                        "user": {"id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa", "username": "admin"},
                    })
                else:
                    self._err(401, "UNAUTHENTICATED", "Bad credentials")
                return

            m = re.fullmatch(r"/api/v1/projects/([^/]+)/repositories", path)
            if m:
                if self._check_auth(write_branch="refs/heads/main", allow_agent_write=False) is None:
                    return
                req = json.loads(body.decode("utf-8"))
                repo = state.create_repo(
                    m.group(1),
                    slug=req["slug"],
                    name=req["name"],
                    description=req.get("description", ""),
                    default_branch=req.get("default_branch", "main"),
                )
                self._send_json(201, repo)
                return

            m = re.fullmatch(r"/api/v1/repositories/([^/]+)/refs", path)
            if m:
                req = json.loads(body.decode("utf-8"))
                ref_name = req["name"]
                if self._check_auth(write_branch=ref_name, allow_agent_write=True) is None:
                    return
                rid = m.group(1)
                if rid not in state.repos:
                    self._err(404, "NOT_FOUND", "Repo not found")
                    return
                if ref_name in state.branches[rid]:
                    self._err(409, "ALREADY_EXISTS", "Ref exists")
                    return
                state.branches[rid][ref_name] = req["oid"]
                self._send_json(201, {"name": ref_name, "type": "branch", "oid": req["oid"]})
                return

            m = re.fullmatch(r"/api/v1/repositories/([^/]+)/commits", path)
            if m:
                req = json.loads(body.decode("utf-8"))
                branch = req["branch"]
                actor = self._check_auth(write_branch=branch, allow_agent_write=True)
                if actor is None:
                    return
                if actor == "agent" and not req.get("expected_head_oid"):
                    self._err(400, "INVALID_ARGUMENT", "Agents must provide expected_head_oid")
                    return
                rid = m.group(1)
                if rid not in state.repos:
                    self._err(404, "NOT_FOUND", "Repo not found")
                    return
                with state.lock:
                    cur_oid = state.branches[rid].get(branch)
                    if req.get("expected_head_oid") != cur_oid:
                        self._err(409, "REF_CONFLICT", "Expected head OID mismatch")
                        return
                    tree = dict(state.commits.get(cur_oid, {})) if cur_oid else {}
                    for ch in req["changes"]:
                        op = ch["op"]
                        if op == "upsert":
                            if "text" in ch:
                                raw = ch["text"].encode("utf-8")
                            else:
                                raw = base64.b64decode(ch["content_base64"])
                            tree[ch["path"]] = raw
                            state.blobs[hc.git_blob_sha1(raw)] = raw
                        elif op == "delete":
                            tree.pop(ch["path"], None)
                        elif op == "rename":
                            if ch["from"] in tree:
                                tree[ch["path"]] = tree.pop(ch["from"])
                    new_oid = state._oid(f"{rid}:{branch}")
                    state.commits[new_oid] = tree
                    state.branches[rid][branch] = new_oid
                self._send_json(201, {
                    "operation_id": str(uuid.uuid4()),
                    "commit_oid": new_oid,
                    "head_oid": new_oid,
                })
                return

            m = re.fullmatch(r"/api/v1/repositories/([^/]+)/attachments", path)
            if m:
                if self._check_auth(write_branch="refs/heads/main", allow_agent_write=False) is None:
                    return
                rid = m.group(1)
                ctype = self.headers.get("Content-Type", "")
                raw_msg = f"Content-Type: {ctype}\r\nMIME-Version: 1.0\r\n\r\n".encode("ascii") + body
                msg = BytesParser(policy=email_policy).parsebytes(raw_msg)
                display_name = "upload.bin"
                file_bytes = b""
                for part in msg.iter_parts():
                    name = part.get_param("name", header="Content-Disposition")
                    if name == "display_name":
                        display_name = part.get_content().strip()
                    elif name == "file":
                        file_bytes = part.get_payload(decode=True)
                att_id = str(uuid.uuid4())
                meta = {
                    "id": att_id,
                    "repository_id": rid,
                    "kind": "attachment",
                    "display_name": display_name,
                    "content_type": "application/octet-stream",
                    "size": len(file_bytes),
                    "sha256": hashlib.sha256(file_bytes).hexdigest(),
                    "state": "ready",
                    "creator_id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
                    "created_at": "2026-12-07T00:00:00Z",
                    "version": 1,
                    "download_url": f"/api/v1/attachments/{att_id}/content",
                }
                state.attachments[att_id] = {"meta": meta, "data": file_bytes}
                self._send_json(201, meta)
                return

            self._err(404, "NOT_FOUND", f"Unknown POST {path}")

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, state, f"http://127.0.0.1:{srv.server_port}"


def _build_sample_vision_project(cfg: RuntimeConfig, project_name: str, *, dll_bytes: bytes) -> None:
    """Create a valid isolated XML + C script + memo + custom Com_dll project."""
    dll_path = cfg.com_dll_dir / "CustomTestPlugin.dll"
    dll_path.write_bytes(dll_bytes)

    proj_xml = cfg.resolve_project_file(project_name)
    doc = xs.ProjectDocument.blank(proj_xml)
    doc.set_component_prop("组件管理器", "已使用的库文件", "CustomTestPlugin;")
    doc.commit(backup_root=cfg.backup_dir, apply=True)

    # Add companion C script and semantic memo
    script_dom.script_write(
        cfg,
        project_name,
        "inspect_pin.c",
        content='// inspect pin pitch\nint main() { return 0; }\n',
        verify=False,
        apply=True,
    )
    memo_dom.memo_set(
        cfg,
        project=project_name,
        tag="warning",
        key="thresh_cap",
        pinned=True,
        text="U203 引脚检测二值化上限保持 145 以内",
    )


class HubDomainTests(unittest.TestCase):
    def _environment_tree(self, root: Path) -> dict[str, bytes]:
        contents = {
            "Project/其他工程.xml": b"<other/>",
            "Com_dll/Plugin.dll": b"MZ-ENV-PLUGIN",
            "Com_depend/runtime.dll": b"MZ" + b"R" * hc.MAX_REST_BLOB_BYTES,
            "MVPlatform.exe": b"MZ-ENV-EXE",
            "MVPlatform.cfg": b"password=DO-NOT-UPLOAD-THIS-CONTENT",
            "LIC/license.dat": b"PRIVATE-LICENSE-CONTENT",
            "Log/session.log": b"PRIVATE-LOG-CONTENT",
            "unclassified.dat": b"UNKNOWN-CONTENT",
        }
        for rel, raw in contents.items():
            dest = root / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(raw)
        return contents

    def test_env_inventory_snapshot_is_opt_in_stable_and_metadata_only(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_isolated_cfg(Path(td), "dev")
            _build_sample_vision_project(cfg, "Demo", dll_bytes=b"DLL")
            env_root = Path(td) / "环境"
            contents = self._environment_tree(env_root)
            with mock.patch.object(env_snapshot, "build_inventory") as scan:
                legacy = hb.build_repo_snapshot_files(cfg, "Demo")
                scan.assert_not_called()
            self.assertNotIn(hb.ENV_INVENTORY_PATH, legacy["files"])
            self.assertNotIn("env_inventory", legacy)

            inventory = env_snapshot.build_inventory(env_root)
            captures = [{**inventory, "generated_at": timestamp} for timestamp in ("first", "later")]
            with mock.patch.object(env_snapshot, "build_inventory", side_effect=captures):
                first = hb.build_repo_snapshot_files(cfg, "Demo", env_root=env_root)
                later = hb.build_repo_snapshot_files(cfg, "Demo", env_root=env_root)
            self.assertEqual(set(first["files"]) - set(legacy["files"]), {hb.ENV_INVENTORY_PATH})
            self.assertEqual(first["env_manifest"], legacy["env_manifest"])
            raw = first["files"][hb.ENV_INVENTORY_PATH]
            self.assertEqual(raw, later["files"][hb.ENV_INVENTORY_PATH])
            self.assertEqual(json.loads(raw), first["env_inventory"])
            self.assertNotIn("generated_at", first["env_inventory"])
            by_path = {item["path"]: item for item in first["env_inventory"]["files"]}
            self.assertEqual(set(by_path), set(contents))
            self.assertEqual(set(first["env_inventory"]["categories"]), set(env_snapshot.CATEGORIES))
            self.assertEqual(first["env_inventory"]["totals"]["hashed_count"], len(contents))
            self.assertEqual(first["oversized"], [])  # Runtime bytes exceed the REST cap, metadata does not.
            for rel, content in contents.items():
                self.assertEqual(by_path[rel]["sha256"], hashlib.sha256(content).hexdigest())
                self.assertEqual((env_root / rel).read_bytes(), content)
                self.assertNotIn(content, raw)
            self.assertEqual(first["env_inventory_path"], hb.ENV_INVENTORY_PATH)
            self.assertEqual(first["workspace_delivery"]["schema_version"], 1)
            self.assertRegex(first["workspace_delivery"]["delivery_id"], r"^[0-9a-f]{64}$")
            self.assertTrue(first["workspace_delivery"]["acceptance_next_steps"])

    def test_env_inventory_preview_apply_noop_and_legacy_preservation(self) -> None:
        srv, state, url = _start_stub_hub()
        try:
            with tempfile.TemporaryDirectory() as td:
                cfg = _make_isolated_cfg(Path(td), "dev")
                _build_sample_vision_project(cfg, "Demo", dll_bytes=b"DLL")
                env_root = Path(td) / "environment"
                contents = self._environment_tree(env_root)
                options = dict(server=url, token=state.user_token, project_hub="vision-assets")
                before_repos = dict(state.repos)
                preview = hub_dom.hub_publish(
                    cfg, "Demo", repo="env-demo", create_repo=True, env_root=str(env_root), **options
                ).data
                self.assertEqual(preview["effect_tier"], "previewed")
                self.assertFalse(preview["persisted_to_hub"])
                self.assertIn(hb.ENV_INVENTORY_PATH, preview["upserts"])
                self.assertRegex(preview["workspace_delivery"]["delivery_id"], r"^[0-9a-f]{64}$")
                self.assertIn("acceptance_next_steps", preview["workspace_delivery"])
                self.assertEqual(state.repos, before_repos)
                self.assertEqual(state.commits, {})
                self.assertEqual(state.attachments, {})

                # Exercise the real parser/handler/JSON path against an existing repository.
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    rc = cli.main([
                        "--state-dir", str(cfg.state_dir), "--bin-dir", str(cfg.bin_dir),
                        "--project-dir", str(cfg.project_dir), "--local", "hub", "publish", "Demo",
                        "--repo", "common-deps", "--server", url, "--token", state.user_token,
                        "--env-root", str(env_root), "--json",
                    ])
                self.assertEqual(rc, 0, out.getvalue())
                data = json.loads(out.getvalue())["data"]
                self.assertFalse(data["applied"])
                self.assertEqual(data["env_inventory"], preview["env_inventory"])
                self.assertEqual(state.commits, {})

                published = hub_dom.hub_publish(
                    cfg, "Demo", repo="env-demo", create_repo=True, env_root=str(env_root), apply=True, **options
                ).data
                files = state.commits[published["head_oid"]]
                inventory_bytes = files[hb.ENV_INVENTORY_PATH]
                self.assertEqual(json.loads(inventory_bytes), published["env_inventory"])
                self.assertEqual(set(files), set(preview["upserts"]))
                self.assertEqual(state.attachments, {})
                noop = hub_dom.hub_publish(
                    cfg, "Demo", repo="env-demo", env_root=str(env_root), apply=True, **options
                ).data
                self.assertEqual(noop["effect_tier"], "applied_to_hub_noop")
                self.assertEqual(noop["changes_count"], 0)
                self.assertEqual(noop["env_inventory"], published["env_inventory"])

                # Opting out later must neither scan nor prune the previously managed baseline.
                with mock.patch.object(env_snapshot, "build_inventory") as scan:
                    legacy = hub_dom.hub_publish(cfg, "Demo", repo="env-demo", apply=True, **options).data
                    scan.assert_not_called()
                self.assertNotIn("env_inventory", legacy)
                self.assertEqual(legacy["effect_tier"], "applied_to_hub_noop")
                self.assertEqual(state.commits[legacy["head_oid"]][hb.ENV_INVENTORY_PATH], inventory_bytes)

                # Agent preview must not create a branch; apply retains the existing Agent restriction.
                agent_options = {**options, "token": state.agent_token}
                agent_preview = hub_dom.hub_publish(
                    cfg, "Demo", repo="env-demo", env_root=str(env_root), **agent_options
                ).data
                self.assertEqual(agent_preview["create_branch_from"], "refs/heads/main")
                repo_id = published["repository"]["id"]
                self.assertNotIn("refs/heads/agent/demo", state.branches[repo_id])
                (env_root / "MVPlatform.exe").write_bytes(b"MZ-CHANGED-EXE")
                agent = hub_dom.hub_publish(
                    cfg, "Demo", repo="env-demo", env_root=str(env_root), apply=True, **agent_options
                ).data
                self.assertEqual(agent["branch"], "refs/heads/agent/demo")
                self.assertIn(hb.ENV_INVENTORY_PATH, agent["upserts"])
                self.assertEqual(state.attachments, {})
                for rel, content in contents.items():
                    if rel != "MVPlatform.exe":
                        self.assertEqual((env_root / rel).read_bytes(), content)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_env_inventory_invalid_roots_and_oversized_metadata_fail_before_hub_writes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_isolated_cfg(Path(td), "dev")
            _build_sample_vision_project(cfg, "Demo", dll_bytes=b"DLL")
            client = mock.Mock(spec=hc.HubClient)
            for root in ("", str(Path(td) / "missing"), str(cfg.resolve_project_file("Demo"))):
                with self.subTest(root=root), self.assertRaises(UsageError):
                    hb.publish_project_to_hub(cfg, client, "Demo", repo_ref="demo", env_root=root, apply=True)
                self.assertEqual(client.mock_calls, [])
            inventory = env_snapshot.build_inventory(cfg.bin_dir)
            inventory["warnings"].append({"path": "x", "code": "test", "message": "X" * hc.MAX_REST_BLOB_BYTES})
            with mock.patch.object(env_snapshot, "build_inventory", return_value=inventory):
                with self.assertRaises(ValidationError) as caught:
                    hb.publish_project_to_hub(
                        cfg, client, "Demo", repo_ref="demo", env_root=cfg.bin_dir, create_repo=True, apply=True
                    )
            self.assertEqual(caught.exception.code, "HUB_BLOB_TOO_LARGE")
            self.assertEqual(caught.exception.details["oversized"][0]["path"], hb.ENV_INVENTORY_PATH)
            self.assertEqual(client.mock_calls, [])

    def test_auth_publish_search_deps_and_pull_roundtrip(self) -> None:
        srv, hub_state, base_url = _start_stub_hub()
        try:
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                src_cfg = _make_isolated_cfg(root, "dev_machine")
                dst_cfg = _make_isolated_cfg(root, "field_machine")
                dll_bytes = b"MZ-CUSTOM-VISION-PLUGIN-V1"
                _build_sample_vision_project(src_cfg, "U203_Demo", dll_bytes=dll_bytes)

                # 1. Preview auth then --apply login via stdin (password never saved, history masks token)
                prev_auth = hub_dom.hub_auth(
                    src_cfg,
                    server=base_url,
                    username="admin",
                    password_stdin=True,
                    default_project="vision-assets",
                    deps_repo="common-deps",
                    apply=False,
                )
                self.assertFalse(prev_auth.data["applied"])
                self.assertFalse(hc.hub_config_path(src_cfg).exists())

                with mock.patch("sys.stdin", io.StringIO("pass-2026\n")):
                    applied_auth = hub_dom.hub_auth(
                        src_cfg,
                        server=base_url,
                        username="admin",
                        password_stdin=True,
                        default_project="vision-assets",
                        deps_repo="common-deps",
                        apply=True,
                    )
                self.assertTrue(applied_auth.data["applied"])
                self.assertTrue(applied_auth.data["settings"]["authenticated"])
                self.assertEqual(applied_auth.data["settings"]["token_type"], "user")
                saved_raw = hc.hub_config_path(src_cfg).read_text(encoding="utf-8")
                self.assertNotIn("pass-2026", saved_raw)

                # Verify CLI token sanitization in history_store
                buf_out = io.StringIO()
                with contextlib.redirect_stdout(buf_out):
                    rc = cli.main([
                        "--state-dir", str(src_cfg.state_dir),
                        "--bin-dir", str(src_cfg.bin_dir),
                        "--project-dir", str(src_cfg.project_dir),
                        "--local",
                        "hub", "status", "--check", "--token", hub_state.user_token, "--json",
                    ])
                self.assertEqual(rc, 0, buf_out.getvalue())
                status_json = json.loads(buf_out.getvalue())
                self.assertTrue(status_json["ok"])
                self.assertTrue(status_json["data"]["identity_ok"])
                events = hs.query_events(src_cfg, limit=5)
                self.assertTrue(any("***" in e.get("argv", []) for e in events))
                self.assertFalse(any(hub_state.user_token in json.dumps(e) for e in events))

                # 2. Upload shared DLL dependency into common-deps repo
                src_dll = src_cfg.com_dll_dir / "CustomTestPlugin.dll"
                dep_prev = hub_dom.hub_deps_publish(src_cfg, [str(src_dll)], apply=False)
                self.assertFalse(dep_prev.data["applied"])
                dep_pub = hub_dom.hub_deps_publish(src_cfg, [str(src_dll)], apply=True)
                self.assertTrue(dep_pub.data["applied"])
                self.assertEqual(dep_pub.data["manifest_files_count"], 1)

                # 3. Publish vision project to a newly created Hub repo (preview -> --apply)
                pub_prev = hub_dom.hub_publish(
                    src_cfg,
                    "U203_Demo",
                    repo="u203-tray",
                    create_repo=True,
                    goal="U203 引脚间距与有无检测",
                    apply=False,
                )
                self.assertFalse(pub_prev.data["applied"])
                self.assertIn(".hub/knowledge/overview.md", pub_prev.data["upserts"])
                self.assertIn(".hub/pipeline.json", pub_prev.data["upserts"])
                self.assertIn("env.manifest.json", pub_prev.data["upserts"])

                pub_res = hub_dom.hub_publish(
                    src_cfg,
                    "U203_Demo",
                    repo="u203-tray",
                    create_repo=True,
                    goal="U203 引脚间距与有无检测",
                    apply=True,
                )
                self.assertTrue(pub_res.data["applied"])
                self.assertEqual(pub_res.data["branch"], "refs/heads/main")
                self.assertIn("commit_oid", pub_res.data)

                # Re-publishing unchanged project should be a clean noop
                pub_noop = hub_dom.hub_publish(
                    src_cfg,
                    "U203_Demo",
                    repo="u203-tray",
                    goal="U203 引脚间距与有无检测",
                    apply=True,
                )
                self.assertEqual(pub_noop.data["changes_count"], 0)
                self.assertEqual(pub_noop.data["effect_tier"], "applied_to_hub_noop")

                # 4. Knowledge search (Hub global search & single-repo) + tree + page
                search_cross = hub_dom.hub_search(src_cfg, "二值化", compact=True)
                self.assertGreaterEqual(search_cross.data["count"], 1)
                self.assertEqual(search_cross.data["scope"], "global")
                hit = search_cross.data["hits"][0]
                self.assertEqual(hit["repository_slug"], "u203-tray")

                ktree = hub_dom.hub_knowledge_tree(src_cfg, "u203-tray")
                self.assertEqual(len(ktree.data["items"]), 3)
                kpage = hub_dom.hub_knowledge_page(src_cfg, "u203-tray", path=".hub/knowledge/tuning-notes.md")
                self.assertIn("145", kpage.data["content"])

                # 5. Agent token publish creates `refs/heads/agent/<project>` from main and commits delta
                memo_dom.memo_set(src_cfg, project="U203_Demo", tag="tip", key="agent_note", text="Agent 自动补充调参建议")
                agent_pub = hub_dom.hub_publish(
                    src_cfg,
                    "U203_Demo",
                    repo="u203-tray",
                    goal="U203 引脚间距与有无检测",
                    token=hub_state.agent_token,
                    apply=True,
                )
                self.assertTrue(agent_pub.data["applied"])
                self.assertEqual(agent_pub.data["effect_tier"], "applied_to_hub")
                self.assertTrue(agent_pub.data["branch"].startswith("refs/heads/agent/"))
                self.assertIn("commit_oid", agent_pub.data)

                # 6. Pull to clean field machine with `--with-deps`
                hub_dom.hub_auth(
                    dst_cfg,
                    server=base_url,
                    token=hub_state.user_token,
                    default_project="vision-assets",
                    deps_repo="common-deps",
                    apply=True,
                )
                self.assertFalse((dst_cfg.com_dll_dir / "CustomTestPlugin.dll").exists())

                pull_prev = hub_dom.hub_pull(dst_cfg, "u203-tray", as_name="U203_Field", with_deps=True, apply=False)
                self.assertFalse(pull_prev.data["applied"])
                self.assertEqual(pull_prev.data["deps_sync_actions"][0]["status"], "planned-download")
                self.assertFalse(dst_cfg.resolve_project_file("U203_Field").exists())

                pull_done = hub_dom.hub_pull(dst_cfg, "u203-tray", as_name="U203_Field", with_deps=True, apply=True)
                self.assertTrue(pull_done.data["applied"])
                self.assertTrue((dst_cfg.com_dll_dir / "CustomTestPlugin.dll").is_file())
                self.assertEqual((dst_cfg.com_dll_dir / "CustomTestPlugin.dll").read_bytes(), dll_bytes)
                self.assertTrue(dst_cfg.resolve_project_file("U203_Field").is_file())
                self.assertTrue((dst_cfg.project_dir / "U203_Field" / "inspect_pin.c").is_file())
                self.assertTrue(pull_done.data["resources"]["resources_ready"])
                self.assertEqual(pull_done.data["memo_import"]["imported"], 1)

                # Validate pulled project strictly
                val = proj_dom.project_validate(dst_cfg, "U203_Field", strict=True, with_resources=True)
                self.assertTrue(val.data["ok"])

                # 7. Verify hub projects/repos & standalone deps-sync after deleting DLL
                self.assertEqual(hub_dom.hub_projects(dst_cfg).data["count"], 1)
                self.assertGreaterEqual(hub_dom.hub_repos(dst_cfg).data["count"], 2)
                (dst_cfg.com_dll_dir / "CustomTestPlugin.dll").unlink()
                sync_prev = hub_dom.hub_deps_sync(dst_cfg, project="U203_Field", apply=False)
                self.assertFalse(sync_prev.data["applied"])
                self.assertEqual(sync_prev.data["actions"][0]["status"], "planned-download")
                sync_done = hub_dom.hub_deps_sync(dst_cfg, project="U203_Field", apply=True)
                self.assertTrue(sync_done.data["applied"])
                self.assertTrue((dst_cfg.com_dll_dir / "CustomTestPlugin.dll").is_file())
        finally:
            srv.shutdown()
            srv.server_close()

    def test_oversized_blob_rejected_and_cas_conflict_mapped(self) -> None:
        srv, hub_state, base_url = _start_stub_hub()
        try:
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                cfg = _make_isolated_cfg(root, "edge")
                _build_sample_vision_project(cfg, "BigProj", dll_bytes=b"DLL")
                hub_dom.hub_auth(
                    cfg,
                    server=base_url,
                    token=hub_state.user_token,
                    default_project="vision-assets",
                    apply=True,
                )

                # Oversized companion file > 2 MiB fails before Hub commit
                big_file = cfg.project_dir / "BigProj" / "huge_template.mem"
                big_file.write_bytes(b"X" * (hc.MAX_REST_BLOB_BYTES + 10))
                with self.assertRaises(ValidationError):
                    hub_dom.hub_publish(cfg, "BigProj", repo="common-deps", apply=False)
                big_file.unlink()

                # Direct commit CAS mismatch maps to ConflictError (exit 3)
                client = hc.HubClient.from_config(cfg)
                with self.assertRaises(ConflictError) as ctx:
                    client.commit_changes(
                        "22222222-2222-4222-8222-222222222222",
                        branch="refs/heads/main",
                        expected_head_oid="f" * 40,
                        message="bad cas",
                        changes=[{"op": "upsert", "path": "test.txt", "text": "hi"}],
                    )
                self.assertEqual(ctx.exception.returncode, 3)
                self.assertEqual(ctx.exception.code, "HUB_REF_CONFLICT")
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
