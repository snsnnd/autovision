"""Phase 2 tests for Hub Runners, targeted platform/labels deploy, remote-diagnose & artifacts."""

from __future__ import annotations

import hashlib
import io
import json
import re
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
import urllib.parse
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from PIL import Image, ImageDraw

from vision_cli import cli, hub_bundle as hb, hub_client as hc, hub_runner as hr, xml_store as xs
from vision_cli.config import RuntimeConfig
from vision_cli.domains import buffer as buf_dom, hub as hub_dom, memo as memo_dom, script as script_dom
from vision_cli.errors import ValidationError


def _make_cfg(root: Path, name: str) -> RuntimeConfig:
    base = root / name
    bin_dir = base / "bin"
    com_dll = bin_dir / "Com_dll"
    proj_dir = base / "projects"
    state_dir = base / "state"
    com_dll.mkdir(parents=True, exist_ok=True)
    proj_dir.mkdir(parents=True, exist_ok=True)
    state_dir.mkdir(parents=True, exist_ok=True)
    return RuntimeConfig.load(bin_dir=bin_dir, project_dir=proj_dir, state_dir=state_dir)


class _StubRunnerHubState:
    """In-memory Hub backend supporting Runners (platform/labels), Jobs, Attempts, Logs, and Artifacts."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.user_token = "user_tok_admin_2026"
        self.projects = {
            "11111111-1111-4111-8111-111111111111": {
                "id": "11111111-1111-4111-8111-111111111111",
                "slug": "vision-assets",
                "name": "视觉工程资产库",
                "description": "",
                "state": "active",
                "version": 1,
                "created_at": "2026-12-07T00:00:00Z",
            }
        }
        self.repos: dict[str, dict] = {}
        self.branches: dict[str, dict[str, str]] = {}
        self.commits: dict[str, dict[str, bytes]] = {}
        self.blobs: dict[str, bytes] = {}
        self.attachments: dict[str, dict] = {}
        self.runners: dict[str, dict] = {}
        self.runner_tokens: dict[str, str] = {}
        self.jobs: dict[str, dict] = {}
        self.job_order: list[str] = []
        self.job_pipelines: dict[str, dict] = {}
        self.attempts: dict[str, dict] = {}
        self.logs: dict[str, list[dict]] = {}
        self.job_artifacts: dict[str, list[dict]] = {}
        self.artifact_bytes: dict[str, bytes] = {}
        self.releases: dict[str, dict] = {}
        self.environments: dict[str, dict] = {}
        self.deployments: dict[str, dict] = {}
        self.seq = 0
        self.create_repo(
            "11111111-1111-4111-8111-111111111111",
            slug="common-deps",
            name="公共依赖库",
            repo_id="22222222-2222-4222-8222-222222222222",
        )

    def _oid(self, seed: str) -> str:
        self.seq += 1
        return hashlib.sha1(f"{seed}:{self.seq}".encode("utf-8")).hexdigest()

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
        bmap = self.branches.get(repo_id, {})
        if not ref:
            ref = f"refs/heads/{self.repos[repo_id]['default_branch']}"
        return bmap.get(ref) or bmap.get(f"refs/heads/{ref}")

    @staticmethod
    def runner_matches(runner: dict, pipeline: dict) -> bool:
        req_plat = pipeline.get("platform") or ""
        if req_plat and runner.get("platform") != req_plat:
            return False
        req_labels = pipeline.get("labels") or {}
        if req_labels:
            rlabels = runner.get("labels") or {}
            for k, v in req_labels.items():
                if rlabels.get(k) != v:
                    return False
        return True


def _start_runner_stub_hub() -> tuple[ThreadingHTTPServer, _StubRunnerHubState, str]:
    state = _StubRunnerHubState()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:  # pragma: no cover
            return

        def _send_json(self, code: int, obj: dict) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _err(self, code: int, hub_code: str, msg: str) -> None:
            self._send_json(code, {"error": {"code": hub_code, "message": msg, "request_id": "req-runner-1", "details": {}}})

        def _auth_user(self) -> bool:
            if self.headers.get("Authorization") == f"Bearer {state.user_token}":
                return True
            self._err(401, "UNAUTHENTICATED", "User auth required")
            return False

        def _auth_runner(self) -> dict | None:
            auth = self.headers.get("Authorization", "")
            if auth.startswith("Bearer "):
                rid = state.runner_tokens.get(auth[7:].strip())
                if rid and rid in state.runners:
                    return state.runners[rid]
            self._err(401, "UNAUTHENTICATED", "Runner auth required")
            return None

        def do_GET(self) -> None:
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)

            m = re.fullmatch(r"/api/v1/runner/attempts/([^/]+)/source", path)
            if m:
                if self._auth_runner() is None:
                    return
                att = state.attempts.get(m.group(1))
                if not att:
                    self._err(404, "NOT_FOUND", "Attempt not found")
                    return
                job = state.jobs[att["job_id"]]
                tree = state.commits[job["commit_oid"]]
                buf = io.BytesIO()
                with tarfile.open(fileobj=buf, mode="w") as tf:
                    for rel_path, raw in sorted(tree.items()):
                        info = tarfile.TarInfo(name=rel_path)
                        info.size = len(raw)
                        tf.addfile(info, io.BytesIO(raw))
                raw_tar = buf.getvalue()
                self.send_response(200)
                self.send_header("Content-Type", "application/x-tar")
                self.send_header("Content-Length", str(len(raw_tar)))
                self.end_headers()
                self.wfile.write(raw_tar)
                return

            if not self._auth_user():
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

            if path == "/api/v1/runners":
                self._send_json(200, {"items": list(state.runners.values()), "next_cursor": None})
                return

            m = re.fullmatch(r"/api/v1/projects/([^/]+)/repositories", path)
            if m:
                items = [r for r in state.repos.values() if r["project_id"] == m.group(1)]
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
                items = [{"name": b, "type": "branch", "oid": oid} for b, oid in state.branches.get(rid, {}).items()]
                self._send_json(200, {"items": items})
                return

            m = re.fullmatch(r"/api/v1/repositories/([^/]+)/tree", path)
            if m:
                rid = m.group(1)
                oid = state.resolve_ref(rid, (qs.get("ref") or [None])[0])
                if not oid:
                    self._err(409, "REF_NOT_FOUND", "Ref not found")
                    return
                sub = ((qs.get("path") or [""])[0]).strip("/")
                prefix = f"{sub}/" if sub else ""
                items = []
                seen_dirs = set()
                for fpath, raw in sorted(state.commits[oid].items()):
                    if prefix and not fpath.startswith(prefix):
                        continue
                    rem = fpath[len(prefix):]
                    if "/" in rem:
                        d = rem.split("/", 1)[0]
                        dp = f"{prefix}{d}"
                        if dp not in seen_dirs:
                            seen_dirs.add(dp)
                            items.append({"name": d, "path": dp, "type": "tree", "mode": "040000", "oid": "0" * 40, "size": None})
                    else:
                        boid = hc.git_blob_sha1(raw)
                        state.blobs[boid] = raw
                        items.append({"name": rem, "path": fpath, "type": "blob", "mode": "100644", "oid": boid, "size": len(raw)})
                self._send_json(200, {"ref": "HEAD", "oid": oid, "path": sub, "items": items, "truncated": False})
                return

            m = re.fullmatch(r"/api/v1/repositories/([^/]+)/blobs/([0-9a-f]{40})", path)
            if m:
                import base64
                raw = state.blobs[m.group(2)]
                self._send_json(200, {"oid": m.group(2), "size": len(raw), "encoding": "base64", "content": base64.b64encode(raw).decode("ascii")})
                return

            m = re.fullmatch(r"/api/v1/attachments/([^/]+)/content", path)
            if m:
                raw = state.attachments[m.group(1)]["data"]
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return

            m = re.fullmatch(r"/api/v1/repositories/([^/]+)/jobs", path)
            if m:
                rid = m.group(1)
                items = [state.jobs[jid] for jid in state.job_order if state.jobs[jid]["repository_id"] == rid]
                self._send_json(200, {"items": items, "next_cursor": None})
                return

            m = re.fullmatch(r"/api/v1/jobs/([^/]+)", path)
            if m:
                job = state.jobs.get(m.group(1))
                if not job:
                    self._err(404, "NOT_FOUND", "Job not found")
                    return
                self._send_json(200, job)
                return

            m = re.fullmatch(r"/api/v1/jobs/([^/]+)/logs", path)
            if m:
                jid = m.group(1)
                after = int((qs.get("after") or ["0"])[0])
                items = [x for x in state.logs.get(jid, []) if x["sequence"] > after]
                self._send_json(200, {"items": items, "next_cursor": None})
                return

            m = re.fullmatch(r"/api/v1/jobs/([^/]+)/artifacts", path)
            if m:
                items = state.job_artifacts.get(m.group(1), [])
                self._send_json(200, {"items": items, "next_cursor": None})
                return

            m = re.fullmatch(r"/api/v1/artifacts/([^/]+)/content", path)
            if m:
                raw = state.artifact_bytes.get(m.group(1))
                if raw is None:
                    self._err(404, "NOT_FOUND", "Artifact not found")
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return

            m = re.fullmatch(r"/api/v1/repositories/([^/]+)/releases", path)
            if m:
                items = [r for r in state.releases.values() if r["repository_id"] == m.group(1)]
                self._send_json(200, {"items": items, "next_cursor": None})
                return

            m = re.fullmatch(r"/api/v1/releases/([^/]+)", path)
            if m:
                rel = state.releases.get(m.group(1))
                if not rel:
                    self._err(404, "NOT_FOUND", "Release not found")
                    return
                self._send_json(200, rel)
                return

            m = re.fullmatch(r"/api/v1/projects/([^/]+)/environments", path)
            if m:
                items = [e for e in state.environments.values() if e["project_id"] == m.group(1)]
                self._send_json(200, {"items": items, "next_cursor": None})
                return

            m = re.fullmatch(r"/api/v1/environments/([^/]+)", path)
            if m:
                env = state.environments.get(m.group(1))
                if not env:
                    self._err(404, "NOT_FOUND", "Environment not found")
                    return
                self._send_json(200, env)
                return

            m = re.fullmatch(r"/api/v1/environments/([^/]+)/deployments", path)
            if m:
                items = [d for d in state.deployments.values() if d["environment_id"] == m.group(1)]
                self._send_json(200, {"items": items, "next_cursor": None})
                return

            m = re.fullmatch(r"/api/v1/deployments/([^/]+)", path)
            if m:
                dep = state.deployments.get(m.group(1))
                if not dep:
                    self._err(404, "NOT_FOUND", "Deployment not found")
                    return
                self._send_json(200, dep)
                return

            self._err(404, "NOT_FOUND", f"Unknown GET {path}")

        def do_PATCH(self) -> None:
            if not self._auth_user():
                return
            path = urllib.parse.urlsplit(self.path).path
            length = int(self.headers.get("Content-Length", "0") or "0")
            body = self.rfile.read(length) if length > 0 else b""
            m = re.fullmatch(r"/api/v1/environments/([^/]+)", path)
            if m:
                env = state.environments.get(m.group(1))
                if not env:
                    self._err(404, "NOT_FOUND", "Environment not found")
                    return
                if self.headers.get("If-Match") != f'"v{env["version"]}"':
                    self._err(409, "VERSION_CONFLICT", "ETag mismatch")
                    return
                req = json.loads(body.decode("utf-8"))
                for k in ("name", "description", "target_platform", "target_labels", "state"):
                    if k in req:
                        env[k] = req[k]
                env["version"] += 1
                self._send_json(200, env)
                return
            self._err(404, "NOT_FOUND", f"Unknown PATCH {path}")

        def do_DELETE(self) -> None:
            if not self._auth_user():
                return
            path = urllib.parse.urlsplit(self.path).path
            m = re.fullmatch(r"/api/v1/environments/([^/]+)", path)
            if m:
                env = state.environments.get(m.group(1))
                if not env:
                    self._err(404, "NOT_FOUND", "Environment not found")
                    return
                if self.headers.get("If-Match") != f'"v{env["version"]}"':
                    self._err(409, "VERSION_CONFLICT", "ETag mismatch")
                    return
                del state.environments[m.group(1)]
                self.send_response(204)
                self.end_headers()
                return
            self._err(404, "NOT_FOUND", f"Unknown DELETE {path}")

        def do_POST(self) -> None:
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path
            length = int(self.headers.get("Content-Length", "0") or "0")
            body = self.rfile.read(length) if length > 0 else b""

            # Runner protocol endpoints
            if path == "/api/v1/runner/claim":
                runner = self._auth_runner()
                if runner is None:
                    return
                with state.lock:
                    for jid in state.job_order:
                        job = state.jobs[jid]
                        if job["state"] != "queued":
                            continue
                        pipe_obj = state.job_pipelines[jid]
                        if not state.runner_matches(runner, pipe_obj):
                            continue
                        job["state"] = "claimed"
                        job["attempt"] += 1
                        aid = str(uuid.uuid4())
                        fencing = job["attempt"]
                        att = {
                            "id": aid,
                            "job_id": jid,
                            "attempt_no": job["attempt"],
                            "runner_id": runner["id"],
                            "fencing_token": fencing,
                            "lease_expires_at": "2026-12-08T00:00:00Z",
                        }
                        state.attempts[aid] = att
                        self._send_json(200, {
                            **job,
                            "attempt_detail": att,
                            "pipeline_json": json.dumps(pipe_obj, ensure_ascii=False),
                        })
                        return
                self.send_response(204)
                self.end_headers()
                return

            m = re.fullmatch(r"/api/v1/runner/attempts/([^/]+)/(start|heartbeat|logs|result|artifacts)", path)
            if m:
                aid, action = m.group(1), m.group(2)
                runner = self._auth_runner()
                if runner is None:
                    return
                att = state.attempts.get(aid)
                if not att:
                    self._err(404, "NOT_FOUND", "Attempt not found")
                    return
                fencing = int(self.headers.get("X-Fencing-Token", "0") or "0")
                if fencing != att["fencing_token"]:
                    self._err(409, "STALE_ATTEMPT", "Stale fencing token")
                    return
                job = state.jobs[att["job_id"]]
                if action == "start":
                    job["state"] = "running"
                    job["started_at"] = "2026-12-07T00:00:01Z"
                    self.send_response(204)
                    self.end_headers()
                    return
                if action == "heartbeat":
                    self._send_json(200, {"cancel_requested": bool(job["cancel_requested"])})
                    return
                if action == "logs":
                    req = json.loads(body.decode("utf-8"))
                    state.logs.setdefault(job["id"], []).append({
                        "sequence": req["sequence"],
                        "stream": req["stream"],
                        "text": req["text"],
                        "created_at": "2026-12-07T00:00:02Z",
                    })
                    self.send_response(204)
                    self.end_headers()
                    return
                if action == "artifacts":
                    art_id = str(uuid.uuid4())
                    art_name = self.headers.get("X-Artifact-Name", "artifact.bin")
                    meta = {
                        "id": art_id,
                        "job_id": job["id"],
                        "attempt_id": aid,
                        "name": art_name,
                        "size": len(body),
                        "sha256": hashlib.sha256(body).hexdigest(),
                        "created_at": "2026-12-07T00:00:03Z",
                        "download_url": f"/api/v1/artifacts/{art_id}/content",
                    }
                    state.artifact_bytes[art_id] = body
                    state.job_artifacts.setdefault(job["id"], []).append(meta)
                    self._send_json(201, meta)
                    return
                if action == "result":
                    req = json.loads(body.decode("utf-8"))
                    job["state"] = req["state"]
                    job["error_code"] = req.get("error_code", "")
                    job["error_message"] = req.get("error_message", "")
                    job["finished_at"] = "2026-12-07T00:00:04Z"
                    for dep in state.deployments.values():
                        if dep.get("job_id") == job["id"]:
                            dep["state"] = req["state"]
                            dep["error_code"] = req.get("error_code", "")
                            dep["error_message"] = req.get("error_message", "")
                            dep["finished_at"] = job["finished_at"]
                            if req["state"] == "succeeded":
                                env = state.environments[dep["environment_id"]]
                                if dep["action"] == "deploy":
                                    env["previous_release_id"] = env["current_release_id"]
                                    env["current_release_id"] = dep["release_id"]
                                elif dep["action"] == "rollback":
                                    env["current_release_id"], env["previous_release_id"] = (
                                        dep["release_id"],
                                        env["current_release_id"],
                                    )
                    self.send_response(204)
                    self.end_headers()
                    return

            if not self._auth_user():
                return

            if path == "/api/v1/runners":
                req = json.loads(body.decode("utf-8"))
                rid = str(uuid.uuid4())
                tok = "hub_runner_" + (uuid.uuid4().hex * 2)
                runner = {
                    "id": rid,
                    "name": req["name"],
                    "status": "ready",
                    "platform": req.get("platform", ""),
                    "labels": req.get("labels", {}),
                    "max_concurrency": 1,
                    "version": 1,
                    "last_seen_at": None,
                    "created_at": "2026-12-07T00:00:00Z",
                }
                state.runners[rid] = runner
                state.runner_tokens[tok] = rid
                self._send_json(201, {**runner, "access_token": tok, "token_type": "Bearer"})
                return

            m = re.fullmatch(r"/api/v1/projects/([^/]+)/repositories", path)
            if m:
                req = json.loads(body.decode("utf-8"))
                repo = state.create_repo(m.group(1), slug=req["slug"], name=req["name"])
                self._send_json(201, repo)
                return

            m = re.fullmatch(r"/api/v1/repositories/([^/]+)/commits", path)
            if m:
                import base64
                req = json.loads(body.decode("utf-8"))
                rid = m.group(1)
                branch = req["branch"]
                cur = state.branches[rid].get(branch)
                tree = dict(state.commits.get(cur, {})) if cur else {}
                for ch in req["changes"]:
                    if ch["op"] == "upsert":
                        raw = ch["text"].encode("utf-8") if "text" in ch else base64.b64decode(ch["content_base64"])
                        tree[ch["path"]] = raw
                    elif ch["op"] == "delete":
                        tree.pop(ch["path"], None)
                oid = state._oid(f"{rid}:{branch}")
                state.commits[oid] = tree
                state.branches[rid][branch] = oid
                self._send_json(201, {"operation_id": str(uuid.uuid4()), "commit_oid": oid, "head_oid": oid})
                return

            m = re.fullmatch(r"/api/v1/repositories/([^/]+)/attachments", path)
            if m:
                from email.parser import BytesParser
                from email.policy import default as email_policy
                ctype = self.headers.get("Content-Type", "")
                raw_msg = f"Content-Type: {ctype}\r\nMIME-Version: 1.0\r\n\r\n".encode("ascii") + body
                msg = BytesParser(policy=email_policy).parsebytes(raw_msg)
                display_name = "file.dll"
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
                    "repository_id": m.group(1),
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

            m = re.fullmatch(r"/api/v1/repositories/([^/]+)/jobs", path)
            if m:
                rid = m.group(1)
                req = json.loads(body.decode("utf-8"))
                oid = req["commit_oid"]
                ppath = req.get("pipeline_path") or ".hub/pipeline.json"
                pipe_raw = state.commits[oid].get(ppath)
                if not pipe_raw:
                    self._err(409, "PIPELINE_NOT_FOUND", f"Missing {ppath}")
                    return
                pipe_obj = json.loads(pipe_raw.decode("utf-8"))
                jid = str(uuid.uuid4())
                job = {
                    "id": jid,
                    "kind": "build",
                    "repository_id": rid,
                    "actor_id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
                    "commit_oid": oid,
                    "pipeline_path": ppath,
                    "state": "queued",
                    "attempt": 0,
                    "max_attempts": 1,
                    "cancel_requested": False,
                    "error_code": "",
                    "error_message": "",
                    "created_at": "2026-12-07T00:00:00Z",
                    "started_at": None,
                    "finished_at": None,
                }
                state.jobs[jid] = job
                state.job_pipelines[jid] = pipe_obj
                state.job_order.append(jid)
                self._send_json(201, job)
                return

            m = re.fullmatch(r"/api/v1/jobs/([^/]+)/cancel", path)
            if m:
                job = state.jobs.get(m.group(1))
                if not job:
                    self._err(404, "NOT_FOUND", "Job not found")
                    return
                job["cancel_requested"] = True
                self._send_json(200, job)
                return

            m = re.fullmatch(r"/api/v1/repositories/([^/]+)/releases", path)
            if m:
                rid = m.group(1)
                req = json.loads(body.decode("utf-8"))
                bjob = state.jobs.get(req["build_job_id"])
                if not bjob or bjob["state"] != "succeeded":
                    self._err(409, "BUILD_NOT_SUCCEEDED", "Build job not succeeded")
                    return
                rel_id = str(uuid.uuid4())
                arts = [
                    {"artifact_id": a["id"], "name": a["name"], "size": a["size"], "sha256": a["sha256"]}
                    for a in state.job_artifacts.get(bjob["id"], [])
                ]
                rel = {
                    "id": rel_id,
                    "repository_id": rid,
                    "commit_oid": bjob["commit_oid"],
                    "build_job_id": bjob["id"],
                    "version_label": req["version_label"],
                    "state": "published",
                    "artifacts": arts,
                    "manifest": {"artifacts": arts},
                    "created_by": {"kind": "user", "id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"},
                    "created_by_id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
                    "created_at": "2026-12-07T00:00:00Z",
                }
                state.releases[rel_id] = rel
                self._send_json(201, rel)
                return

            m = re.fullmatch(r"/api/v1/projects/([^/]+)/environments", path)
            if m:
                pid = m.group(1)
                req = json.loads(body.decode("utf-8"))
                eid = str(uuid.uuid4())
                env = {
                    "id": eid,
                    "project_id": pid,
                    "slug": req["slug"],
                    "name": req["name"],
                    "description": req.get("description", ""),
                    "state": "active",
                    "version": 1,
                    "target_platform": req.get("target_platform", ""),
                    "target_labels": req.get("target_labels", {}),
                    "current_release_id": None,
                    "previous_release_id": None,
                    "created_by": {"kind": "user", "id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"},
                    "created_by_id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
                    "created_at": "2026-12-07T00:00:00Z",
                }
                state.environments[eid] = env
                self._send_json(201, env)
                return

            m = re.fullmatch(r"/api/v1/environments/([^/]+)/deployments", path)
            if m:
                eid = m.group(1)
                env = state.environments.get(eid)
                if not env:
                    self._err(404, "NOT_FOUND", "Env not found")
                    return
                req = json.loads(body.decode("utf-8"))
                rel = state.releases[req["release_id"]]
                raw_dm = state.commits[rel["commit_oid"]].get(".hub/deploy.json")
                if not raw_dm:
                    self._err(409, "DEPLOY_MANIFEST_NOT_FOUND", "Missing .hub/deploy.json")
                    return
                dm = json.loads(raw_dm.decode("utf-8"))
                pipe = {**dm, "platform": env["target_platform"], "labels": env["target_labels"]}
                jid = str(uuid.uuid4())
                job = {
                    "id": jid,
                    "kind": "deploy",
                    "repository_id": rel["repository_id"],
                    "actor_id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
                    "commit_oid": rel["commit_oid"],
                    "pipeline_path": ".hub/deploy.json",
                    "state": "queued",
                    "attempt": 0,
                    "max_attempts": 1,
                    "cancel_requested": False,
                    "error_code": "",
                    "error_message": "",
                    "created_at": "2026-12-07T00:00:00Z",
                    "started_at": None,
                    "finished_at": None,
                }
                state.jobs[jid] = job
                state.job_pipelines[jid] = pipe
                state.job_order.append(jid)
                did = str(uuid.uuid4())
                dep = {
                    "id": did,
                    "environment_id": eid,
                    "release_id": rel["id"],
                    "previous_release_id": env["current_release_id"],
                    "action": "deploy",
                    "state": "queued",
                    "job_id": jid,
                    "requested_by": {"kind": "user", "id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"},
                    "requested_by_id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
                    "error_code": "",
                    "error_message": "",
                    "version": 1,
                    "created_at": "2026-12-07T00:00:00Z",
                    "started_at": None,
                    "finished_at": None,
                    "events": [],
                }
                state.deployments[did] = dep
                self._send_json(201, dep)
                return

            m = re.fullmatch(r"/api/v1/deployments/([^/]+)/rollback", path)
            if m:
                src = state.deployments.get(m.group(1))
                if not src:
                    self._err(404, "NOT_FOUND", "Deployment not found")
                    return
                env = state.environments[src["environment_id"]]
                prev_rel_id = env["previous_release_id"]
                rel = state.releases[prev_rel_id]
                dm = json.loads(state.commits[rel["commit_oid"]][".hub/deploy.json"].decode("utf-8"))
                pipe = {**dm, "platform": env["target_platform"], "labels": env["target_labels"]}
                jid = str(uuid.uuid4())
                job = {
                    "id": jid,
                    "kind": "deploy",
                    "repository_id": rel["repository_id"],
                    "actor_id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
                    "commit_oid": rel["commit_oid"],
                    "pipeline_path": ".hub/deploy.json",
                    "state": "queued",
                    "attempt": 0,
                    "max_attempts": 1,
                    "cancel_requested": False,
                    "error_code": "",
                    "error_message": "",
                    "created_at": "2026-12-07T00:00:00Z",
                    "started_at": None,
                    "finished_at": None,
                }
                state.jobs[jid] = job
                state.job_pipelines[jid] = pipe
                state.job_order.append(jid)
                did = str(uuid.uuid4())
                rb = {
                    "id": did,
                    "environment_id": env["id"],
                    "release_id": prev_rel_id,
                    "previous_release_id": env["current_release_id"],
                    "action": "rollback",
                    "state": "queued",
                    "job_id": jid,
                    "requested_by": {"kind": "user", "id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"},
                    "requested_by_id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
                    "error_code": "",
                    "error_message": "",
                    "version": 1,
                    "created_at": "2026-12-07T00:00:00Z",
                    "started_at": None,
                    "finished_at": None,
                    "events": [],
                }
                state.deployments[did] = rb
                self._send_json(201, rb)
                return

            self._err(404, "NOT_FOUND", f"Unknown POST {path}")

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, state, f"http://127.0.0.1:{srv.server_port}"


def _build_project_with_plugin(cfg: RuntimeConfig, project_name: str, *, dll_bytes: bytes) -> None:
    (cfg.com_dll_dir / "FieldPlugin.dll").write_bytes(dll_bytes)
    proj_xml = cfg.resolve_project_file(project_name)
    doc = xs.ProjectDocument.blank(proj_xml)
    doc.set_component_prop("组件管理器", "已使用的库文件", "FieldPlugin;")
    doc.commit(backup_root=cfg.backup_dir, apply=True)
    script_dom.script_write(cfg, project_name, "check_pin.c", content="int main() { return 0; }\n", verify=False, apply=True)
    memo_dom.memo_set(cfg, project=project_name, tag="warning", key="gain_cap", pinned=True, text="现场曝光增益保持 <= 12dB")


class HubRunnerAndJobsTests(unittest.TestCase):
    def test_step_cannot_consume_bridge_control_pipe(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            script = """
import sys, threading
from pathlib import Path
from vision_cli.config import RuntimeConfig
from vision_cli.hub_runner import _run_step
root = Path(sys.argv[1])
cfg = RuntimeConfig.load(bin_dir=root, project_dir=root, state_dir=root)
rc, out, err, _ = _run_step(cfg, root, sys.executable,
    ['-c', 'import sys; print(len(sys.stdin.buffer.read()))'],
    timeout_seconds=5, cancel_event=threading.Event())
print(rc, out.strip(), sys.stdin.readline().strip())
"""
            result = subprocess.run([sys.executable, "-c", script, root], input="pause\n",
                                    capture_output=True, text=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), "0 0 pause")

    def test_targeted_deploy_and_remote_diagnose_with_ng_collage(self) -> None:
        srv, hub_state, base_url = _start_runner_stub_hub()
        try:
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                dev_cfg = _make_cfg(root, "dev")
                wrong_cfg = _make_cfg(root, "wrong_runner")
                field_cfg = _make_cfg(root, "field_runner")
                dll_bytes = b"MZ-FIELD-PLUGIN-V2"
                _build_project_with_plugin(dev_cfg, "Line1_Proj", dll_bytes=dll_bytes)

                # Configure dev & upload deps + targeted project
                hub_dom.hub_auth(
                    dev_cfg,
                    server=base_url,
                    token=hub_state.user_token,
                    default_project="vision-assets",
                    deps_repo="common-deps",
                    apply=True,
                )
                hub_dom.hub_deps_publish(dev_cfg, [str(dev_cfg.com_dll_dir / "FieldPlugin.dll")], apply=True)

                pub = hub_dom.hub_publish(
                    dev_cfg,
                    "Line1_Proj",
                    repo="line1-vision",
                    create_repo=True,
                    target_platform="windows-x64",
                    target_labels=["line=line-1", "site=sz"],
                    apply=True,
                )
                self.assertTrue(pub.data["applied"])
                self.assertIn(hb.DEPLOY_PIPELINE_PATH, pub.data["upserts"])
                self.assertIn(hb.DIAGNOSE_PIPELINE_PATH, pub.data["upserts"])

                # Register incompatible runner (linux-x64) vs compatible field runner (windows-x64 + line=line-1)
                wrong_reg = hub_dom.hub_runner_register(
                    dev_cfg, "wrong-linux-node", platform="linux-x64", labels=["line=line-1"], apply=True
                )
                wrong_tok = wrong_reg.data["access_token"]

                prev_reg = hub_dom.hub_runner_register(
                    field_cfg,
                    "line1-win64",
                    platform="windows-x64",
                    labels=["line=line-1", "site=sz"],
                    save=True,
                    server=base_url,
                    token=hub_state.user_token,
                    apply=False,
                )
                self.assertFalse(prev_reg.data["applied"])

                # Save Hub auth on field_cfg so field-deploy can auto-download missing FieldPlugin.dll
                hub_dom.hub_auth(
                    field_cfg,
                    server=base_url,
                    token=hub_state.user_token,
                    default_project="vision-assets",
                    deps_repo="common-deps",
                    apply=True,
                )
                field_reg = hub_dom.hub_runner_register(
                    field_cfg,
                    "line1-win64",
                    platform="windows-x64",
                    labels=["line=line-1", "site=sz"],
                    save=True,
                    apply=True,
                )
                self.assertTrue(field_reg.data["applied"])
                self.assertTrue(field_reg.data["persisted_to_disk"])
                self.assertEqual(hub_dom.hub_runners(dev_cfg).data["count"], 2)

                # 1. Enqueue remote deploy Job (preview -> --apply)
                dep_prev = hub_dom.hub_deploy(dev_cfg, "line1-vision", apply=False)
                self.assertFalse(dep_prev.data["applied"])

                dep_job_res = hub_dom.hub_deploy(dev_cfg, "line1-vision", apply=True)
                dep_job_id = dep_job_res.data["job"]["id"]

                # Incompatible runner must NOT steal the job
                wrong_poll = hub_dom.hub_runner_run(wrong_cfg, server=base_url, runner_token=wrong_tok, once=True)
                self.assertFalse(wrong_poll.data["claimed"])

                # Matching field runner claims & executes deploy job!
                field_poll = hub_dom.hub_runner_run(field_cfg, once=True)
                self.assertTrue(field_poll.data["claimed"])
                self.assertEqual(
                    field_poll.data["state"],
                    "succeeded",
                    msg=f"poll={field_poll.data} logs={hub_state.logs.get(dep_job_id)}",
                )
                self.assertGreaterEqual(field_poll.data["artifacts_count"], 2)

                # Verify artifacts downloaded via hub job --wait --download-artifacts
                dl_deploy = root / "dl_deploy"
                job_info = hub_dom.hub_job(dev_cfg, dep_job_id, wait=True, download_artifacts=str(dl_deploy))
                self.assertEqual(job_info.data["job"]["state"], "succeeded")
                self.assertTrue((dl_deploy / "deploy_report" / "deploy_report.json").is_file())
                self.assertTrue((field_cfg.com_dll_dir / "FieldPlugin.dll").is_file())
                self.assertTrue(field_cfg.resolve_project_file("Line1_Proj").is_file())

                # 2. Seed an NG frame in field_cfg buffer and trigger remote-diagnose Job
                ng_img_src = root / "sample_ng.png"
                im = Image.new("RGB", (64, 48), (40, 20, 20))
                ImageDraw.Draw(im).text((6, 12), "NG", fill=(255, 80, 80))
                im.save(ng_img_src)
                buf_dom.buffer_ingest(field_cfg, "Line1_Proj", image=str(ng_img_src), status="ng", camera_id="cam_top")

                diag_job_res = hub_dom.hub_remote_diagnose(dev_cfg, "line1-vision", apply=True)
                diag_job_id = diag_job_res.data["job"]["id"]

                diag_run = hub_dom.hub_runner_run(field_cfg, once=True)
                self.assertEqual(diag_run.data["state"], "succeeded")

                dl_diag = root / "dl_diag"
                diag_info = hub_dom.hub_job(dev_cfg, diag_job_id, wait=True, download_artifacts=str(dl_diag))
                self.assertEqual(diag_info.data["job"]["state"], "succeeded")
                self.assertTrue((dl_diag / "diag_report" / "diagnose_report.json").is_file())
                self.assertTrue((dl_diag / "diag_report" / "ng_collage.png").is_file())
                report_json = json.loads((dl_diag / "diag_report" / "diagnose_report.json").read_text(encoding="utf-8"))
                self.assertEqual(report_json["buffer_summary"]["total_records"], 1)

                # Verify CLI hub jobs listing
                jobs_list = hub_dom.hub_jobs(dev_cfg, "line1-vision")
                self.assertEqual(jobs_list.data["count"], 2)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_tar_traversal_rejected_and_cancel_stops_step(self) -> None:
        # 1. Tar path traversal must be rejected before writing outside workspace
        with tempfile.TemporaryDirectory() as td:
            dest = Path(td) / "ws"
            dest.mkdir()
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w") as tf:
                info = tarfile.TarInfo(name="../escape.txt")
                data = b"bad"
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
            with self.assertRaises(ValidationError):
                hr._safe_extract_tar(buf.getvalue(), dest)

        # 2. Heartbeat receiving cancel_requested=True terminates running step & reports canceled
        srv, hub_state, base_url = _start_runner_stub_hub()
        try:
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                cfg = _make_cfg(root, "cancel_env")
                client = hc.HubClient(base_url, token=hub_state.user_token)
                runner = client.create_runner(name="cancel-runner", platform="windows-x64")

                # Commit a long-sleeping Python step pipeline
                sleep_pipe = {
                    "version": 1,
                    "platform": "windows-x64",
                    "steps": [
                        {
                            "executable": "python" if False else str(Path(__import__("sys").executable)),
                            "args": ["-c", "import time; time.sleep(30)"],
                            "timeout_seconds": 60,
                        }
                    ],
                }
                repo = client.create_repository("11111111-1111-4111-8111-111111111111", slug="cancel-repo", name="cancel-repo")
                rec = client.commit_changes(
                    repo["id"],
                    branch="refs/heads/main",
                    expected_head_oid=None,
                    message="add sleep pipeline",
                    changes=[{"op": "upsert", "path": ".hub/pipeline.json", "text": json.dumps(sleep_pipe)}],
                )
                job = client.create_job(repo["id"], commit_oid=rec[-1]["head_oid"])

                # Cancel the job shortly after runner starts executing
                def _cancel_soon() -> None:
                    time.sleep(0.8)
                    client.cancel_job(job["id"])

                threading.Thread(target=_cancel_soon, daemon=True).start()
                runner_client = hc.HubClient(base_url, token=runner["access_token"])
                res = hr.run_once(cfg, runner_client, heartbeat_seconds=0.3)
                self.assertTrue(res["claimed"])
                self.assertEqual(res["state"], "canceled")
                self.assertEqual(client.get_job(job["id"])["state"], "canceled")
        finally:
            srv.shutdown()
            srv.server_close()

    def test_schema15_release_env_deploy_health_check_and_rollback(self) -> None:
        srv, hub_state, base_url = _start_runner_stub_hub()
        try:
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                dev_cfg = _make_cfg(root, "dev_s15")
                field_cfg = _make_cfg(root, "field_s15")
                _build_project_with_plugin(dev_cfg, "S15_Proj", dll_bytes=b"MZ-S15-V1")

                hub_dom.hub_auth(
                    dev_cfg,
                    server=base_url,
                    token=hub_state.user_token,
                    default_project="vision-assets",
                    deps_repo="common-deps",
                    apply=True,
                )
                hub_dom.hub_auth(
                    field_cfg,
                    server=base_url,
                    token=hub_state.user_token,
                    default_project="vision-assets",
                    deps_repo="common-deps",
                    apply=True,
                )
                hub_dom.hub_deps_publish(dev_cfg, [str(dev_cfg.com_dll_dir / "FieldPlugin.dll")], apply=True)

                pub_v1 = hub_dom.hub_publish(
                    dev_cfg,
                    "S15_Proj",
                    repo="s15-repo",
                    create_repo=True,
                    target_platform="windows-x64",
                    target_labels=["line=line-1"],
                    apply=True,
                )
                self.assertIn(hb.DEPLOY_MANIFEST_PATH, pub_v1.data["upserts"])

                hub_dom.hub_runner_register(
                    field_cfg,
                    "s15-win64",
                    platform="windows-x64",
                    labels=["line=line-1"],
                    save=True,
                    apply=True,
                )

                # Build job v1 -> Release v1.0.0
                bjob1 = hub_dom.hub_deploy(dev_cfg, "s15-repo", pipeline_path=hb.PIPELINE_PATH, apply=True).data["job"]
                self.assertEqual(hub_dom.hub_runner_run(field_cfg, once=True).data["state"], "succeeded")
                rel1 = hub_dom.hub_release_publish(
                    dev_cfg, "s15-repo", build_job_id=bjob1["id"], version_label="v1.0.0", apply=True
                ).data["release"]

                # Create Environment line-1
                env = hub_dom.hub_env_create(
                    dev_cfg,
                    "line-1-prod",
                    name="产线1工控机",
                    platform="windows-x64",
                    labels=["line=line-1"],
                    apply=True,
                ).data["environment"]

                # Deploy v1.0.0 -> executes .hub/deploy.json steps + health_check!
                dep1 = hub_dom.hub_release_deploy(dev_cfg, env["id"], release_id=rel1["id"], apply=True).data["deployment"]
                run1 = hub_dom.hub_runner_run(field_cfg, once=True)
                self.assertEqual(run1.data["state"], "succeeded")
                dep1_done = hub_dom.hub_deployment(dev_cfg, dep1["id"]).data["deployment"]
                self.assertEqual(dep1_done["state"], "succeeded")

                # Publish v2 (same project, new memo) -> Release v2.0.0 -> Deploy -> Rollback back to v1.0.0
                memo_dom.memo_set(dev_cfg, project="S15_Proj", tag="tip", key="v2", text="v2 note")
                hub_dom.hub_publish(
                    dev_cfg, "S15_Proj", repo="s15-repo", target_platform="windows-x64", target_labels=["line=line-1"], apply=True
                )
                bjob2 = hub_dom.hub_deploy(dev_cfg, "s15-repo", pipeline_path=hb.PIPELINE_PATH, apply=True).data["job"]
                self.assertEqual(hub_dom.hub_runner_run(field_cfg, once=True).data["state"], "succeeded")
                rel2 = hub_dom.hub_release_publish(
                    dev_cfg, "s15-repo", build_job_id=bjob2["id"], version_label="v2.0.0", apply=True
                ).data["release"]
                dep2 = hub_dom.hub_release_deploy(dev_cfg, env["id"], release_id=rel2["id"], apply=True).data["deployment"]
                self.assertEqual(hub_dom.hub_runner_run(field_cfg, once=True).data["state"], "succeeded")

                # Rollback dep2 -> switches environment back to rel1
                rb = hub_dom.hub_deployment_rollback(dev_cfg, dep2["id"], apply=True).data["deployment"]
                self.assertEqual(rb["action"], "rollback")
                self.assertEqual(hub_dom.hub_runner_run(field_cfg, once=True).data["state"], "succeeded")
                envs_now = hub_dom.hub_envs(dev_cfg).data["environments"]
                self.assertEqual(envs_now[0]["current_release_id"], rel1["id"])

                # Verify runner reports HEALTH_CHECK_FAILED when health_check exits non-zero
                bad_deploy_manifest = {
                    "version": 1,
                    "steps": [{"executable": "vcli", "args": ["--version"], "timeout_seconds": 30}],
                    "health_check": {"executable": "vcli", "args": ["project", "validate", "NonExistent_Proj", "--json"], "timeout_seconds": 30},
                }
                client = hc.HubClient(base_url, token=hub_state.user_token)
                repo_obj = client.resolve_repository("s15-repo")
                bad_rec = client.commit_changes(
                    repo_obj["id"],
                    branch="refs/heads/main",
                    expected_head_oid=hub_state.branches[repo_obj["id"]]["refs/heads/main"],
                    message="bad health check",
                    changes=[{"op": "upsert", "path": hb.DEPLOY_MANIFEST_PATH, "text": json.dumps(bad_deploy_manifest)}],
                )
                rel3 = client.create_release(repo_obj["id"], build_job_id=bjob2["id"], version_label="v3.0.0-bad")
                # Point rel3 commit to bad_rec so deployment reads failing health_check
                hub_state.releases[rel3["id"]]["commit_oid"] = bad_rec[-1]["head_oid"]
                dep3 = hub_dom.hub_release_deploy(dev_cfg, env["id"], release_id=rel3["id"], apply=True).data["deployment"]
                run3 = hub_dom.hub_runner_run(field_cfg, once=True)
                self.assertEqual(run3.data["state"], "failed")
                self.assertEqual(run3.data["error_code"], "HEALTH_CHECK_FAILED")
                self.assertEqual(hub_dom.hub_envs(dev_cfg).data["environments"][0]["current_release_id"], rel1["id"])
        finally:
            srv.shutdown()
            srv.server_close()


    def test_machine_runner_targets_selected_local_instance(self) -> None:
        srv, hub_state, base_url = _start_runner_stub_hub()
        try:
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                cfg = _make_cfg(root, "machine")
                child_bin = root / "second" / "bin"
                child_project = child_bin / "Project"
                child_state = cfg.state_dir / "instances" / ("b" * 32)
                child_project.mkdir(parents=True)
                child_state.mkdir(parents=True)
                (cfg.state_dir / "ipc_client.json").write_text(json.dumps({
                    "bin_dir": str(cfg.bin_dir), "project_dir": str(cfg.project_dir),
                    "state_dir": str(cfg.state_dir), "locked_project": "Main",
                    "instances": [{
                        "id": "b" * 32, "name": "Second", "bin_dir": str(child_bin),
                        "project_dir": str(child_project), "state_dir": str(child_state),
                        "project": "SecondProject",
                    }],
                }), encoding="utf-8")
                client = hc.HubClient(base_url, token=hub_state.user_token)
                runner = client.create_runner(name="machine-runner", platform="windows-x64")
                script = (
                    "import os,sys;"
                    "assert os.environ['VISION_INSTANCE_ID']==sys.argv[1];"
                    "assert os.environ['VISION_BIN_DIR'].lower()==sys.argv[2].lower();"
                    "print('instance-ok')"
                )
                pipe = {
                    "version": 1, "platform": "windows-x64",
                    "steps": [{
                        "executable": sys.executable,
                        "args": ["-c", script, "b" * 32, str(child_bin)],
                        "timeout_seconds": 30,
                    }],
                    "instance": "b" * 32,
                }
                repo = client.create_repository(
                    "11111111-1111-4111-8111-111111111111",
                    slug="machine-repo", name="machine-repo",
                )
                rec = client.commit_changes(
                    repo["id"], branch="refs/heads/main", expected_head_oid=None,
                    message="add machine pipeline",
                    changes=[{"op": "upsert", "path": ".hub/pipeline.json", "text": json.dumps(pipe)}],
                )
                job = client.create_job(repo["id"], commit_oid=rec[-1]["head_oid"])
                res = hr.run_once(
                    cfg, hc.HubClient(base_url, token=runner["access_token"]),
                    default_instance="main",
                )
                self.assertTrue(res["claimed"], res)
                self.assertEqual(res["job_id"], job["id"])
                self.assertEqual(res["state"], "succeeded", res)
                self.assertEqual(res["instance_id"], "b" * 32)
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
