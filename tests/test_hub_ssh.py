"""Tests for `hub ssh` using a local fake Hub and mocked OpenSSH executables."""

from __future__ import annotations

import contextlib
import io
import json
import re
import tempfile
import threading
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from vision_cli import cli, hub_ssh as hssh
from vision_cli.config import RuntimeConfig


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
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.token = "user_tok_secret_123456"
        self.project_id = "11111111-1111-4111-8111-111111111111"
        self.project = {
            "id": self.project_id,
            "slug": "vision-assets",
            "name": "视觉工程资产库",
            "state": "active",
            "version": 1,
        }
        self.environments: dict[str, dict] = {
            "env-line1": {
                "id": "env-line1",
                "project_id": self.project_id,
                "slug": "line-1",
                "name": "产线 1",
                "state": "active",
                "version": 1,
                "target_platform": "windows-x64",
            },
            "env-nossh": {
                "id": "env-nossh",
                "project_id": self.project_id,
                "slug": "no-ssh",
                "name": "未配置 SSH",
                "state": "active",
                "version": 1,
                "target_platform": "windows-x64",
            },
            "env-disabled": {
                "id": "env-disabled",
                "project_id": self.project_id,
                "slug": "disabled",
                "name": "SSH 已禁用",
                "state": "active",
                "version": 1,
                "target_platform": "windows-x64",
            },
        }
        self.ssh_configs: dict[str, dict] = {
            "env-line1": {
                "environment_id": "env-line1",
                "enabled": True,
                "host": "10.0.0.5",
                "port": 2222,
                "username": "vision",
                "version": 3,
                "updated_by": {"kind": "user", "id": "admin"},
                "created_at": "2026-12-01T00:00:00Z",
                "updated_at": "2026-12-08T00:00:00Z",
            },
            "env-disabled": {
                "environment_id": "env-disabled",
                "enabled": False,
                "host": "10.0.0.6",
                "port": 22,
                "username": "vision",
                "version": 4,
                "updated_by": {"kind": "user", "id": "admin"},
                "created_at": "2026-12-01T00:00:00Z",
                "updated_at": "2026-12-08T00:00:00Z",
            },
        }
        # Certificate response connection fields deliberately differ from GET /ssh.
        self.certificate_host = "10.0.0.9"
        self.certificate_port = 2022
        self.certificate_username = "certuser"
        self.cert_requests: list[dict] = []
        self.requests: list[tuple[str, str]] = []
        self.grant_fail_status: int | None = None
        self.grant_fail_code: str | None = None

    def find_environment(self, ref: str) -> dict | None:
        if ref in self.environments:
            return self.environments[ref]
        for env in self.environments.values():
            if env.get("slug") == ref or env.get("name") == ref:
                return env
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
            self.end_headers()
            self.wfile.write(raw)

        def _err(self, code: int, hub_code: str, msg: str) -> None:
            self._send_json(code, {"error": {"code": hub_code, "message": msg, "details": {}}})

        def _check_auth(self) -> bool:
            auth = self.headers.get("Authorization", "")
            if auth == f"Bearer {state.token}":
                return True
            self._err(401, "UNAUTHENTICATED", "Missing or invalid token")
            return False

        def do_GET(self) -> None:
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path
            state.requests.append(("GET", path))

            if path in ("/health/live", "/health/ready"):
                self._send_json(200, {"status": "ready"})
                return
            if not self._check_auth():
                return

            if path == "/api/v1/me":
                self._send_json(200, {"id": "me", "username": "admin", "actor_type": "user"})
                return
            if path == "/api/v1/projects":
                self._send_json(200, {"items": [state.project], "next_cursor": None})
                return

            m = re.fullmatch(r"/api/v1/projects/([^/]+)", path)
            if m:
                if m.group(1) != state.project_id:
                    self._err(404, "NOT_FOUND", "Project not found")
                    return
                self._send_json(200, state.project)
                return

            m = re.fullmatch(r"/api/v1/projects/([^/]+)/environments", path)
            if m:
                if m.group(1) != state.project_id:
                    self._err(404, "NOT_FOUND", "Project not found")
                    return
                items = [e for e in state.environments.values() if e["project_id"] == m.group(1)]
                self._send_json(200, {"items": items, "next_cursor": None})
                return

            m = re.fullmatch(r"/api/v1/environments/([^/]+)/ssh", path)
            if m:
                ref = m.group(1)
                cfg = state.ssh_configs.get(ref)
                if not cfg:
                    env = state.find_environment(ref)
                    if env is not None:
                        self._err(404, "SSH_NOT_CONFIGURED", "SSH is not configured for this environment")
                    else:
                        self._err(404, "NOT_FOUND", "Environment not found")
                    return
                self._send_json(200, cfg)
                return

            m = re.fullmatch(r"/api/v1/environments/([^/]+)", path)
            if m:
                env = state.find_environment(m.group(1))
                if not env:
                    self._err(404, "NOT_FOUND", "Environment not found")
                    return
                self._send_json(200, env)
                return

            self._err(404, "NOT_FOUND", f"Unknown GET {path}")

        def do_POST(self) -> None:
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path
            state.requests.append(("POST", path))
            length = int(self.headers.get("Content-Length", "0") or "0")
            body = self.rfile.read(length) if length else b""
            if not self._check_auth():
                return

            m = re.fullmatch(r"/api/v1/environments/([^/]+)/ssh/certificates", path)
            if m:
                ref = m.group(1)
                payload = json.loads(body.decode("utf-8")) if body else {}
                with state.lock:
                    state.cert_requests.append({"ref": ref, **payload})
                if state.grant_fail_status is not None:
                    self._err(
                        state.grant_fail_status,
                        state.grant_fail_code or "INTERNAL",
                        "certificate authority unavailable",
                    )
                    return
                if not str(payload.get("public_key") or "").strip():
                    self._err(400, "SSH_PUBLIC_KEY_INVALID", "public_key is required")
                    return
                self._send_json(201, {
                    "id": "cert-1",
                    "environment_id": ref,
                    "serial": 42,
                    "key_id": "key-1",
                    "principal": "vision",
                    "public_key_fingerprint": "SHA256:abc123",
                    "certificate": "ssh-ed25519-cert-v01@openssh.com AAAATESTCERT vision-cli-hub-ssh",
                    "ca_public_key": "ssh-ed25519 AAAA-CA hub-ca",
                    "host": state.certificate_host,
                    "port": state.certificate_port,
                    "username": state.certificate_username,
                    "ttl_seconds": payload.get("ttl_seconds", 600),
                    "valid_after": 1770000000,
                    "valid_before": 1770000600,
                    "expires_at": "2026-12-09T00:10:00Z",
                    "created_at": "2026-12-09T00:00:00Z",
                })
                return

            self._err(404, "NOT_FOUND", f"Unknown POST {path}")

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    return srv, state, f"http://127.0.0.1:{srv.server_port}"


def _temp_ssh_dirs() -> set[Path]:
    return {
        p for p in Path(tempfile.gettempdir()).glob(f"{hssh.TEMP_DIR_PREFIX}*")
        if p.is_dir()
    }


class _FakeOpenSsh:
    """Patch executable lookup and process launch without touching real OpenSSH."""

    def __init__(self, test: unittest.TestCase, *, fail_keygen: bool = False, fail_ssh: bool = False) -> None:
        self.calls = {"keygen": [], "ssh": []}
        self.observed: dict = {}
        self.fail_keygen = fail_keygen
        self.fail_ssh = fail_ssh
        patcher = mock.patch.multiple(
            hssh,
            _which=self._which,
            _run=self._run,
        )
        patcher.start()
        test.addCleanup(patcher.stop)

    @staticmethod
    def _which(name: str) -> str | None:
        return name if name in ("ssh", "ssh-keygen") else None

    def _run(self, argv, **kwargs):
        argv = [str(v) for v in argv]
        if argv and argv[0] == "ssh-keygen":
            self.calls["keygen"].append(argv)
            if self.fail_keygen:
                return SimpleNamespace(returncode=1, stdout="", stderr="keygen boom")
            if "-y" in argv:
                return SimpleNamespace(returncode=0, stdout="ssh-ed25519 AAAAFAKEPUB provided\n", stderr="")
            key = Path(argv[argv.index("-f") + 1])
            key.write_text("-----BEGIN OPENSSH PRIVATE KEY-----\nfake\n-----END OPENSSH PRIVATE KEY-----\n", encoding="utf-8")
            Path(str(key) + ".pub").write_text("ssh-ed25519 AAAAFAKEPUB generated\n", encoding="utf-8")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        self.calls["ssh"].append(argv)
        key = Path(argv[argv.index("-i") + 1])
        cert = next((Path(v.split("=", 1)[1]) for v in argv if v.startswith("CertificateFile=")), None)
        self.observed["key_exists_during_ssh"] = key.is_file()
        self.observed["cert_exists_during_ssh"] = bool(cert and cert.is_file())
        self.observed["cert_text"] = cert.read_text(encoding="utf-8") if cert and cert.is_file() else None
        return SimpleNamespace(returncode=255 if self.fail_ssh else 0)


class HubSshTests(unittest.TestCase):
    def _cli(self, cfg: RuntimeConfig, url: str, token: str, *args: str) -> tuple[int, str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = cli.main([
                "--state-dir", str(cfg.state_dir),
                "--bin-dir", str(cfg.bin_dir),
                "--project-dir", str(cfg.project_dir),
                "--local",
                "hub", "ssh", *args,
                "--server", url,
                "--token", token,
                "--json",
            ])
        return rc, out.getvalue()

    def test_success_uses_certificate_response_fields_and_new_body(self) -> None:
        srv, state, url = _start_stub_hub()
        try:
            with tempfile.TemporaryDirectory() as td:
                cfg = _make_isolated_cfg(Path(td), "dev")
                fake = _FakeOpenSsh(self)
                before = _temp_ssh_dirs()

                # --user matches GET /ssh username; --port is superseded by the
                # certificate response port.
                rc, raw = self._cli(
                    cfg, url, state.token,
                    "line-1", "--user", "vision", "--port", "2200", "--ttl", "600",
                )
                self.assertEqual(rc, 0, raw)
                data = json.loads(raw)["data"]

                self.assertTrue(data["executed"])
                self.assertTrue(data["certificate_issued"])
                self.assertEqual(data["resolution"], "environment")
                self.assertEqual(data["ssh_identifier"], "env-line1")
                # Certificate response is authoritative.
                self.assertEqual((data["host"], data["port"], data["user"]), ("10.0.0.9", 2022, "certuser"))
                self.assertEqual(data["environment_config"]["username"], "vision")
                self.assertEqual(data["identity_source"], "generated")

                self.assertEqual(len(fake.calls["ssh"]), 1)
                argv = fake.calls["ssh"][0]
                self.assertEqual(argv[0], "ssh")
                self.assertEqual(argv[argv.index("-i") + 1], data["identity_path"])
                cert_arg = next(v for v in argv if v.startswith("CertificateFile="))
                self.assertEqual(cert_arg, f"CertificateFile={data['certificate']['path']}")
                self.assertIn("IdentitiesOnly=yes", argv)
                self.assertEqual(argv[argv.index("-p") + 1], "2022")
                self.assertEqual(argv[-1], "certuser@10.0.0.9")

                self.assertTrue(fake.observed["key_exists_during_ssh"])
                self.assertTrue(fake.observed["cert_exists_during_ssh"])
                self.assertIn("AAAATESTCERT", fake.observed["cert_text"])

                # POST /ssh/certificates body has exactly public_key + ttl_seconds.
                self.assertEqual(len(state.cert_requests), 1)
                req = state.cert_requests[0]
                self.assertEqual(req["ref"], "env-line1")
                self.assertEqual(set(req) - {"ref"}, {"public_key", "ttl_seconds"})
                self.assertEqual(req["ttl_seconds"], 600)
                self.assertIn("AAAAFAKEPUB", req["public_key"])

                cert = data["certificate"]
                self.assertEqual(cert["id"], "cert-1")
                self.assertEqual(cert["environment_id"], "env-line1")
                self.assertEqual(cert["serial"], 42)
                self.assertEqual(cert["key_id"], "key-1")
                self.assertEqual(cert["principal"], "vision")
                self.assertEqual(cert["public_key_fingerprint"], "SHA256:abc123")
                self.assertEqual(cert["ca_public_key"], "ssh-ed25519 AAAA-CA hub-ca")
                self.assertEqual(cert["valid_after"], 1770000000)
                self.assertEqual(cert["valid_before"], 1770000600)
                self.assertEqual(cert["expires_at"], "2026-12-09T00:10:00Z")
                self.assertEqual(cert["created_at"], "2026-12-09T00:00:00Z")

                self.assertEqual(_temp_ssh_dirs(), before)
                self.assertFalse(Path(data["identity_path"]).exists())
                self.assertFalse(Path(data["certificate"]["path"]).exists())
        finally:
            srv.shutdown()
            srv.server_close()

    def test_user_mismatch_with_environment_config_is_structured(self) -> None:
        srv, state, url = _start_stub_hub()
        try:
            with tempfile.TemporaryDirectory() as td:
                cfg = _make_isolated_cfg(Path(td), "dev")
                fake = _FakeOpenSsh(self)
                before = _temp_ssh_dirs()
                rc, raw = self._cli(cfg, url, state.token, "line-1", "--user", "dev")
                payload = json.loads(raw)
                self.assertEqual(rc, 2, raw)
                self.assertEqual(payload["code"], "SSH_USER_MISMATCH")
                self.assertEqual(payload["data"]["configured_username"], "vision")
                self.assertEqual(payload["data"]["requested_user"], "dev")
                self.assertEqual(fake.calls["keygen"], [])
                self.assertEqual(state.cert_requests, [])
                self.assertEqual(_temp_ssh_dirs(), before)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_not_configured_and_disabled_preserve_server_codes(self) -> None:
        srv, state, url = _start_stub_hub()
        try:
            with tempfile.TemporaryDirectory() as td:
                cfg = _make_isolated_cfg(Path(td), "dev")
                before = _temp_ssh_dirs()

                rc, raw = self._cli(cfg, url, state.token, "no-ssh")
                payload = json.loads(raw)
                self.assertEqual(rc, 5, raw)
                self.assertEqual(payload["code"], "HUB_SSH_NOT_CONFIGURED")
                self.assertEqual(payload["data"]["server_code"], "SSH_NOT_CONFIGURED")
                self.assertEqual(_temp_ssh_dirs(), before)

                rc, raw = self._cli(cfg, url, state.token, "disabled")
                payload = json.loads(raw)
                self.assertEqual(rc, 5, raw)
                self.assertEqual(payload["code"], "HUB_SSH_NOT_CONFIGURED")
                self.assertEqual(payload["data"]["server_code"], "SSH_CONFIG_DISABLED")
                self.assertEqual(_temp_ssh_dirs(), before)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_certificate_failures_are_structured_and_clean_temp_files(self) -> None:
        srv, state, url = _start_stub_hub()
        try:
            with tempfile.TemporaryDirectory() as td:
                cfg = _make_isolated_cfg(Path(td), "dev")
                _FakeOpenSsh(self)
                before = _temp_ssh_dirs()

                state.grant_fail_status = 503
                state.grant_fail_code = "SSH_CA_UNAVAILABLE"
                rc, raw = self._cli(cfg, url, state.token, "line-1")
                payload = json.loads(raw)
                self.assertEqual(rc, 5, raw)
                self.assertEqual(payload["code"], "HUB_SSH_GRANT_FAILED")
                self.assertEqual(payload["data"]["server_code"], "SSH_CA_UNAVAILABLE")
                self.assertEqual(_temp_ssh_dirs(), before)

                state.grant_fail_status = 400
                state.grant_fail_code = "SSH_PUBLIC_KEY_INVALID"
                rc, raw = self._cli(cfg, url, state.token, "line-1")
                payload = json.loads(raw)
                self.assertEqual(rc, 5, raw)
                self.assertEqual(payload["code"], "HUB_SSH_GRANT_FAILED")
                self.assertEqual(payload["data"]["server_code"], "SSH_PUBLIC_KEY_INVALID")
                self.assertEqual(_temp_ssh_dirs(), before)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_print_is_side_effect_free_and_uses_command_template(self) -> None:
        srv, state, url = _start_stub_hub()
        try:
            with tempfile.TemporaryDirectory() as td:
                cfg = _make_isolated_cfg(Path(td), "dev")
                fake = _FakeOpenSsh(self)
                before = _temp_ssh_dirs()
                rc, raw = self._cli(cfg, url, state.token, "line-1", "--print")
                self.assertEqual(rc, 0, raw)
                data = json.loads(raw)["data"]
                self.assertFalse(data["executed"])
                self.assertTrue(data["print_only"])
                self.assertFalse(data["dry_run"])
                self.assertFalse(data["certificate_issued"])
                self.assertIsNone(data["certificate"])
                # GET /ssh values are the plan; no certificate response exists.
                self.assertEqual((data["host"], data["port"], data["user"]), ("10.0.0.5", 2222, "vision"))
                self.assertEqual(fake.calls["ssh"], [])
                self.assertEqual(fake.calls["keygen"], [])
                self.assertEqual(state.cert_requests, [])
                self.assertFalse(any(
                    method == "POST" and path.endswith("/ssh/certificates")
                    for method, path in state.requests
                ))
                text = data["ssh_command_text"]
                self.assertIn("ssh", text)
                self.assertIn("<temp_key>", text)
                self.assertIn("CertificateFile=<temp_cert>", text)
                self.assertIn("vision@10.0.0.5", text)
                self.assertIn("IdentitiesOnly=yes", text)
                self.assertEqual(_temp_ssh_dirs(), before)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_dry_run_is_side_effect_free_and_reports_plan(self) -> None:
        srv, state, url = _start_stub_hub()
        try:
            with tempfile.TemporaryDirectory() as td:
                cfg = _make_isolated_cfg(Path(td), "dev")
                fake = _FakeOpenSsh(self)
                before = _temp_ssh_dirs()
                rc, raw = self._cli(cfg, url, state.token, "line-1", "--dry-run")
                self.assertEqual(rc, 0, raw)
                data = json.loads(raw)["data"]
                self.assertFalse(data["executed"])
                self.assertFalse(data["print_only"])
                self.assertTrue(data["dry_run"])
                self.assertTrue(data["planned"])
                self.assertFalse(data["certificate_issued"])
                self.assertIsNone(data["certificate"])
                self.assertEqual((data["host"], data["port"], data["user"]), ("10.0.0.5", 2222, "vision"))
                self.assertIn("<temp_key>", data["ssh_command_text"])
                self.assertIn("CertificateFile=<temp_cert>", data["ssh_command_text"])
                self.assertEqual(fake.calls["ssh"], [])
                self.assertEqual(fake.calls["keygen"], [])
                self.assertEqual(state.cert_requests, [])
                self.assertFalse(any(
                    method == "POST" and path.endswith("/ssh/certificates")
                    for method, path in state.requests
                ))
                self.assertEqual(_temp_ssh_dirs(), before)

                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    rc2 = cli.main([
                        "--state-dir", str(cfg.state_dir),
                        "--bin-dir", str(cfg.bin_dir),
                        "--project-dir", str(cfg.project_dir),
                        "--local",
                        "hub", "ssh", "line-1", "--dry-run",
                        "--server", url, "--token", state.token,
                    ])
                self.assertEqual(rc2, 0)
                self.assertIn("vision@10.0.0.5:2222", out.getvalue())
                self.assertIn("不调用 /ssh/certificates", out.getvalue())
                self.assertIn("<temp_key>", out.getvalue())
                self.assertEqual(state.cert_requests, [])
        finally:
            srv.shutdown()
            srv.server_close()

    def test_keygen_failure_and_ssh_exec_failure_are_structured(self) -> None:
        srv, state, url = _start_stub_hub()
        try:
            with tempfile.TemporaryDirectory() as td:
                cfg = _make_isolated_cfg(Path(td), "dev")
                before = _temp_ssh_dirs()
                _FakeOpenSsh(self, fail_keygen=True)
                rc, raw = self._cli(cfg, url, state.token, "line-1")
                payload = json.loads(raw)
                self.assertEqual(rc, 5, raw)
                self.assertEqual(payload["code"], "SSH_KEYGEN_FAILED")
                self.assertEqual(_temp_ssh_dirs(), before)
                self.assertEqual(state.cert_requests, [])

            with tempfile.TemporaryDirectory() as td:
                cfg = _make_isolated_cfg(Path(td), "dev2")
                before = _temp_ssh_dirs()
                _FakeOpenSsh(self, fail_ssh=True)
                rc, raw = self._cli(cfg, url, state.token, "line-1")
                payload = json.loads(raw)
                self.assertEqual(rc, 5, raw)
                self.assertEqual(payload["code"], "SSH_EXEC_FAILED")
                self.assertEqual(payload["data"]["exit_code"], 255)
                self.assertEqual(_temp_ssh_dirs(), before)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_missing_environment_falls_back_to_host_without_certificate(self) -> None:
        srv, state, url = _start_stub_hub()
        try:
            with tempfile.TemporaryDirectory() as td:
                cfg = _make_isolated_cfg(Path(td), "dev")
                fake = _FakeOpenSsh(self)
                before = _temp_ssh_dirs()
                # Use --print first to inspect the fallback command without ssh.
                rc, raw = self._cli(
                    cfg, url, state.token, "ghost-host",
                    "--user", "field", "--port", "2201", "--print",
                )
                self.assertEqual(rc, 0, raw)
                data = json.loads(raw)["data"]
                self.assertEqual(data["resolution"], "host_fallback")
                self.assertIsNone(data["environment"])
                self.assertTrue(data["resolution_error"])
                self.assertFalse(data["certificate_issued"])
                self.assertIsNone(data["certificate"])
                self.assertEqual((data["host"], data["port"], data["user"]), ("ghost-host", 2201, "field"))
                text = data["ssh_command_text"]
                self.assertIn("field@ghost-host", text)
                self.assertIn("<temp_key>", text)
                self.assertNotIn("CertificateFile=", text)
                self.assertEqual(fake.calls["ssh"], [])
                self.assertEqual(fake.calls["keygen"], [])
                self.assertEqual(state.cert_requests, [])
                self.assertFalse(any(path == "/api/v1/environments/ghost-host/ssh" for _, path in state.requests))
                self.assertEqual(_temp_ssh_dirs(), before)

                # Executing the fallback uses native ssh without a certificate.
                rc, raw = self._cli(
                    cfg, url, state.token, "ghost-host",
                    "--user", "field", "--port", "2201",
                )
                self.assertEqual(rc, 0, raw)
                argv = fake.calls["ssh"][0]
                self.assertEqual(argv[argv.index("-p") + 1], "2201")
                self.assertEqual(argv[-1], "field@ghost-host")
                self.assertFalse(any(v.startswith("CertificateFile=") for v in argv))
                self.assertEqual(_temp_ssh_dirs(), before)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_identity_option_reuses_existing_key(self) -> None:
        srv, state, url = _start_stub_hub()
        try:
            with tempfile.TemporaryDirectory() as td:
                cfg = _make_isolated_cfg(Path(td), "dev")
                identity = Path(td) / "id_ed25519"
                identity.write_text("-----BEGIN OPENSSH PRIVATE KEY-----\nfake\n-----END OPENSSH PRIVATE KEY-----\n", encoding="utf-8")
                Path(str(identity) + ".pub").write_text("ssh-ed25519 AAAAFAKEPUB identity\n", encoding="utf-8")
                fake = _FakeOpenSsh(self)
                before = _temp_ssh_dirs()
                rc, raw = self._cli(cfg, url, state.token, "line-1", "--identity", str(identity))
                self.assertEqual(rc, 0, raw)
                data = json.loads(raw)["data"]
                self.assertEqual(data["identity_source"], "provided")
                self.assertEqual(data["identity_path"], str(identity.resolve()))
                self.assertEqual(fake.calls["keygen"], [])
                self.assertEqual(state.cert_requests[0]["public_key"], "ssh-ed25519 AAAAFAKEPUB identity")
                self.assertNotIn("principals", state.cert_requests[0])
                self.assertTrue(identity.is_file())
                self.assertEqual(_temp_ssh_dirs(), before)
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
