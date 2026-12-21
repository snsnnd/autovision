"""Drop-in plugin system: discovery, validation, safety gates, runtimes and Edge API."""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import textwrap
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from client.bridge import start_bridge_server
from client.desktop_app import resolve_dist_dir
from vision_cli import plugins
from vision_cli.cli import main as cli_main
from vision_cli.elevate import ElevationRequiredError


def _json_write(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _make_demo_plugin(root: Path, *, plugin_id: str = "demo") -> Path:
    plugin_dir = root / plugin_id
    plugin_dir.mkdir(parents=True, exist_ok=True)
    _json_write(plugin_dir / "plugin.json", {
        "schema_version": 1,
        "id": plugin_id,
        "name": "Demo Tools",
        "version": "1.2.3",
        "description": "test plugin",
        "category": "测试",
        "runtime": {"type": "python", "entry": "main.py"},
        "actions": [
            {
                "id": "echo",
                "name": "Echo",
                "handler": "echo",
                "params": {
                    "type": "object",
                    "properties": {
                        "text": {"type": "string"},
                        "secret": {"type": "string", "sensitive": True},
                        "repeat": {"type": "integer", "default": 1, "minimum": 1, "maximum": 5},
                    },
                    "required": ["text"],
                },
            },
            {
                "id": "set-flag",
                "name": "Set flag",
                "handler": "set_flag",
                "mutating": True,
                "params": {"type": "object", "properties": {}},
            },
            {
                "id": "set-unknown",
                "name": "Set unknown",
                "handler": "set_unknown",
                "mutating": True,
                "params": {"type": "object", "properties": {}},
            },
            {
                "id": "admin-check",
                "name": "Admin check",
                "handler": "admin_check",
                "admin": True,
                "params": {"type": "object", "properties": {}},
            },
        ],
    })
    (plugin_dir / "main.py").write_text(textwrap.dedent(
        """
        from pathlib import Path

        def echo(ctx, params):
            text = str(params["text"])
            repeat = int(params["repeat"])
            return {"data": {"text": text, "repeat": repeat, "is_admin": ctx.is_admin},
                    "text": "\\n".join([text] * repeat)}

        def set_flag(ctx, params):
            marker = Path(ctx.state_dir) / "flag.txt"
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text("changed", encoding="utf-8")
            return {"data": {"marker": str(marker)}, "text": "flag set",
                    "write_state": "verified", "effect_tier": "applied_to_system"}

        def set_unknown(ctx, params):
            return {"data": {"done": True}, "text": "done"}

        def admin_check(ctx, params):
            return {"data": {"is_admin": ctx.is_admin}}
        """
    ).lstrip(), encoding="utf-8")
    return plugin_dir


class PluginSystemTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.plugin_root = self.root / "plugins"
        self.plugin_root.mkdir()
        self.state_dir = self.root / "state"
        self.bin_dir = self.root / "bin"
        self.project_dir = self.root / "Project"
        self.env = patch.dict(os.environ, {
            "VCLI_PLUGIN_DIRS": str(self.plugin_root),
            "VCLI_PLUGIN_DISABLE_DEFAULTS": "1",
            "VCLI_NO_AUTO_DAEMON": "1",
        })
        self.env.start()

    def tearDown(self) -> None:
        self.env.stop()
        self.tmp.cleanup()

    def _invoke(self, *args: str) -> tuple[int, dict]:
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            rc = cli_main([
                *args,
                "--state-dir", str(self.state_dir),
                "--bin-dir", str(self.bin_dir),
                "--project-dir", str(self.project_dir),
            ])
        text = output.getvalue().strip()
        payload = json.loads(text) if text else {}
        return rc, payload

    def test_discover_list_show_validate_and_python_run(self) -> None:
        _make_demo_plugin(self.plugin_root)

        rc, listed = self._invoke("plugin", "list", "--json")
        self.assertEqual(rc, 0, listed)
        self.assertTrue(listed["ok"])
        self.assertEqual(listed["write_state"], "unchanged")
        ids = [p["id"] for p in listed["data"]["plugins"]]
        self.assertIn("demo", ids)
        actions = {a["id"] for p in listed["data"]["plugins"] if p["id"] == "demo" for a in p["actions"]}
        self.assertEqual(actions, {"demo.echo", "demo.set-flag", "demo.set-unknown", "demo.admin-check"})

        rc, shown = self._invoke("plugin", "show", "demo.echo", "--json")
        self.assertEqual(rc, 0, shown)
        self.assertEqual(shown["data"]["action"]["id"], "demo.echo")
        self.assertIn("text", shown["data"]["action"]["params"]["properties"])

        rc, validated = self._invoke("plugin", "validate", "--json")
        self.assertEqual(rc, 0, validated)
        self.assertTrue(validated["data"]["valid"])
        self.assertEqual(validated["data"]["plugin_count"], 1)

        rc, ran = self._invoke(
            "plugin", "run", "demo.echo", "--param", "text=hi", "--param", "repeat=2", "--json"
        )
        self.assertEqual(rc, 0, ran)
        self.assertEqual(ran["write_state"], "unchanged")
        self.assertEqual(ran["data"]["text"], "hi")
        self.assertEqual(ran["data"]["repeat"], 2)
        self.assertEqual(ran["data"]["plugin"]["action"], "demo.echo")
        self.assertFalse(ran["data"]["applied"])

        rc, ran_json = self._invoke(
            "plugin", "run", "demo.echo", "--params-json", '{"text":"from-json","repeat":3}', "--json"
        )
        self.assertEqual(rc, 0, ran_json)
        self.assertEqual(ran_json["data"]["repeat"], 3)

    def test_mutating_action_requires_apply_and_reports_write_state(self) -> None:
        _make_demo_plugin(self.plugin_root)
        marker = self.state_dir / "flag.txt"
        rc, rejected = self._invoke("plugin", "run", "demo.set-flag", "--json")
        self.assertEqual(rc, 2, rejected)
        self.assertFalse(rejected["ok"])
        self.assertEqual(rejected["write_state"], "rejected")
        self.assertIn("--apply", rejected["error"])
        self.assertFalse(marker.exists(), "handler must not run without --apply")

        rc, applied = self._invoke("plugin", "run", "demo.set-flag", "--apply", "--json")
        self.assertEqual(rc, 0, applied)
        self.assertEqual(applied["write_state"], "verified")
        self.assertTrue(marker.is_file())
        self.assertTrue(applied["data"]["applied"])
        self.assertEqual(applied["data"]["effect_tier"], "applied_to_system")

        rc, unknown = self._invoke("plugin", "run", "demo.set-unknown", "--apply", "--json")
        self.assertEqual(rc, 0, unknown)
        self.assertEqual(unknown["write_state"], "unknown")

    def test_missing_required_invalid_order_and_unknown_params_fail_before_handler(self) -> None:
        _make_demo_plugin(self.plugin_root)
        cases = [
            ("plugin", "run", "demo.echo", "--params-json", "{}", "--json"),
            ("plugin", "run", "demo.echo", "--param", "text=x", "--param", "repeat=0", "--json"),
            ("plugin", "run", "demo.echo", "--param", "text=x", "--param", "repeat=abc", "--json"),
            ("plugin", "run", "demo.echo", "--param", "text=x", "--param", "extra=1", "--json"),
        ]
        for args in cases:
            with self.subTest(args=args):
                rc, payload = self._invoke(*args)
                self.assertEqual(rc, 2, payload)
                self.assertFalse(payload["ok"])
                self.assertEqual(payload["write_state"], "rejected")

    def test_invalid_manifest_and_handler_validation_do_not_execute_plugin_code(self) -> None:
        _make_demo_plugin(self.plugin_root)
        broken = self.plugin_root / "broken"
        broken.mkdir()
        (broken / "plugin.json").write_text("{ not json", encoding="utf-8")

        bad_handler = self.plugin_root / "bad-handler"
        bad_handler.mkdir()
        _json_write(bad_handler / "plugin.json", {
            "schema_version": 1,
            "id": "bad-handler",
            "runtime": {"type": "python", "entry": "main.py"},
            "actions": [{"id": "run", "handler": "missing_fn"}],
        })
        marker = self.root / "imported.txt"
        (bad_handler / "main.py").write_text(
            f"from pathlib import Path\nPath(r'{marker}').write_text('imported')\n", encoding="utf-8"
        )

        rc, listed = self._invoke("plugin", "list", "--json")
        self.assertEqual(rc, 0, listed)
        self.assertIn("demo", [p["id"] for p in listed["data"]["plugins"]])
        errors = [e["error"] for e in listed["data"]["errors"]]
        self.assertTrue(any("JSON" in error for error in errors), errors)

        rc, validated = self._invoke("plugin", "validate", "--json")
        self.assertEqual(rc, 1, validated)
        self.assertFalse(validated["data"]["valid"])
        joined = " ".join(e["error"] for e in validated["data"]["errors"])
        self.assertIn("missing_fn", joined)
        self.assertFalse(marker.exists(), "validation must not import/execute plugin code")

    def test_command_runtime_plugin_receives_json_stdin(self) -> None:
        plugin_dir = self.plugin_root / "cmd"
        plugin_dir.mkdir()
        _json_write(plugin_dir / "plugin.json", {
            "schema_version": 1,
            "id": "cmd",
            "runtime": {"type": "command", "command": ["{python}", "runner.py"]},
            "actions": [
                {
                    "id": "echo",
                    "mutating": False,
                    "timeout_seconds": 10,
                    "params": {
                        "type": "object",
                        "properties": {"value": {"type": "string", "default": "x"}},
                    },
                },
                {
                    "id": "sleep",
                    "mutating": False,
                    "timeout_seconds": 0.2,
                    "params": {"type": "object", "properties": {}},
                    "command": ["{python}", "sleep.py"],
                },
            ],
        })
        (plugin_dir / "runner.py").write_text(textwrap.dedent(
            """
            import json, sys
            payload = json.load(sys.stdin)
            print(json.dumps({
                "data": {
                    "seen": payload["params"].get("value"),
                    "action": payload["action_id"],
                    "apply": payload["apply"],
                    "has_state_dir": bool(payload["context"].get("state_dir")),
                },
                "text": "cmd ok",
            }))
            """
        ).lstrip(), encoding="utf-8")
        (plugin_dir / "sleep.py").write_text("import time\ntime.sleep(3)\n", encoding="utf-8")

        rc, payload = self._invoke("plugin", "run", "cmd.echo", "--param", "value=abc", "--json")
        self.assertEqual(rc, 0, payload)
        self.assertEqual(payload["data"]["seen"], "abc")
        self.assertEqual(payload["data"]["action"], "cmd.echo")
        self.assertFalse(payload["data"]["apply"])
        self.assertTrue(payload["data"]["has_state_dir"])

        rc, timed_out = self._invoke("plugin", "run", "cmd.sleep", "--json")
        self.assertEqual(rc, 5, timed_out)
        self.assertFalse(timed_out["ok"])
        self.assertIn("超时", timed_out["error"])

    def test_admin_action_requires_elevation_and_repo_example_runs(self) -> None:
        _make_demo_plugin(self.plugin_root)
        from vision_cli.config import RuntimeConfig

        cfg = RuntimeConfig.load(
            bin_dir=self.bin_dir, project_dir=self.project_dir, state_dir=self.state_dir
        )
        with patch.object(plugins, "is_admin", return_value=False):
            with self.assertRaises(ElevationRequiredError):
                plugins.run_action(cfg, "demo.admin-check")
        with patch.object(plugins, "is_admin", return_value=True):
            result = plugins.run_action(cfg, "demo.admin-check")
            self.assertEqual(result.returncode, 0)
            self.assertTrue(result.data["is_admin"])

        repo_plugin = ROOT / "plugins" / "system-info"
        with patch.dict(os.environ, {"VCLI_PLUGIN_DIRS": str(repo_plugin.parent)}):
            with patch.object(plugins, "is_admin", return_value=False):
                result = plugins.run_action(cfg, "system-info.info", {"detail": True})
        self.assertEqual(result.returncode, 0, result)
        self.assertIn("hostname", result.data)

    def test_edge_bridge_plugin_endpoints(self) -> None:
        _make_demo_plugin(self.plugin_root)
        with patch.dict(os.environ, {
            "VISION_STATE_DIR": str(self.state_dir),
            "VISION_BIN_DIR": str(self.bin_dir),
        }):
            server, _state, port = start_bridge_server(resolve_dist_dir(), desktop_shell=True)
            base = f"http://127.0.0.1:{port}"
            try:
                with urllib.request.urlopen(base + "/api/ipc/plugins", timeout=5) as response:
                    listed = json.load(response)
                self.assertTrue(listed["ok"], listed)
                self.assertIn("demo", [p["id"] for p in listed["data"]["plugins"]])

                def post(path: str, body: dict):
                    request = urllib.request.Request(
                        base + path,
                        headers={"Content-Type": "application/json"},
                        data=json.dumps(body).encode("utf-8"),
                    )
                    with urllib.request.urlopen(request, timeout=5) as response:
                        return json.load(response)

                ran = post("/api/ipc/plugins/run", {
                    "action": "demo.echo", "params": {"text": "edge", "repeat": 2}, "apply": False,
                })
                self.assertTrue(ran["ok"], ran)
                self.assertEqual(ran["data"]["repeat"], 2)
                self.assertIn("_summary", ran["data"])
                with urllib.request.urlopen(base + "/api/ipc/plugins/history?limit=5", timeout=5) as response:
                    history = json.load(response)
                self.assertTrue(history["ok"], history)
                self.assertEqual(history["data"]["runs"][0]["action"], "demo.echo")

                marker = self.state_dir / "flag.txt"
                with self.assertRaises(urllib.error.HTTPError) as rejected:
                    post("/api/ipc/plugins/run", {"action": "demo.set-flag", "params": {}, "apply": False})
                self.assertEqual(rejected.exception.code, 400)
                self.assertFalse(marker.exists())

                applied = post("/api/ipc/plugins/run", {"action": "demo.set-flag", "params": {}, "apply": True})
                self.assertTrue(applied["ok"], applied)
                self.assertEqual(applied["data"]["write_state"], "verified")
                self.assertTrue(marker.is_file())

                with self.assertRaises(urllib.error.HTTPError) as missing:
                    post("/api/ipc/plugins/run", {"action": "no.such", "params": {}})
                self.assertEqual(missing.exception.code, 400)
            finally:
                server.shutdown()
                server.server_close()


    def test_presentation_window_history_and_external_launch(self) -> None:
        from vision_cli import plugin_market
        from vision_cli.config import RuntimeConfig

        _make_demo_plugin(self.plugin_root)
        cfg = RuntimeConfig.load(
            bin_dir=self.bin_dir, project_dir=self.project_dir, state_dir=self.state_dir
        )
        ran = plugins.run_action(
            cfg, "demo.echo", {"text": "secret-test", "secret": "top-secret", "repeat": 1}
        )
        self.assertEqual(ran.returncode, 0)
        runs = plugins.list_plugin_runs(cfg, limit=5)
        self.assertEqual(runs[0]["action"], "demo.echo")
        self.assertEqual(runs[0]["write_state"], "unchanged")
        self.assertEqual(runs[0]["params"]["secret"], "***")
        self.assertEqual(runs[0]["params"]["text"], "secret-test")
        self.assertTrue(runs[0]["run_id"].startswith("pr_"))
        self.assertIn("run_id", ran.data)

        launcher = self.plugin_root / "launcher"
        launcher.mkdir()
        _json_write(launcher / "plugin.json", {
            "schema_version": 1,
            "id": "launcher",
            "name": "Launcher",
            "version": "1.0.0",
            "runtime": {
                "type": "command",
                "command": [
                    "{python}", "-c",
                    "import os; p=os.path.join(r'{state_dir}','launched.txt'); "
                    "open(p,'w',encoding='utf-8').write(os.environ.get('VCLI_PLUGIN_PARAMS',''))",
                ],
            },
            "actions": [
                {
                    "id": "open",
                    "name": "Open window",
                    "params": {"type": "object", "properties": {"value": {"type": "string", "default": "x"}}},
                    "presentation": {"window": "external", "button_label": "打开独立窗口"},
                },
                {
                    "id": "detached",
                    "name": "Detached window",
                    "params": {"type": "object", "properties": {}},
                    "presentation": {"window": "detached", "result_kind": "log", "width": 920, "height": 640},
                },
            ],
        })
        listed = plugins.list_plugins(cfg)
        launcher_info = next(p for p in listed["plugins"] if p["id"] == "launcher")
        actions = {a["id"]: a for a in launcher_info["actions"]}
        self.assertEqual(actions["launcher.open"]["presentation"]["window"], "external")
        self.assertEqual(actions["launcher.detached"]["presentation"]["result_kind"], "log")
        self.assertEqual(actions["launcher.detached"]["presentation"]["width"], 920)
        self.assertIn("package_sha256", launcher_info)

        rc, launched = self._invoke("plugin", "run", "launcher.open", "--param", "value=abc", "--json")
        self.assertEqual(rc, 0, launched)
        self.assertTrue(launched["data"]["detached"])
        self.assertGreater(int(launched["data"]["pid"]), 0)
        marker = self.state_dir / "launched.txt"
        for _ in range(60):
            if marker.is_file() and marker.read_text(encoding="utf-8"):
                break
            import time
            time.sleep(0.05)
        self.assertTrue(marker.is_file(), "external plugin process did not start")
        self.assertEqual(json.loads(marker.read_text(encoding="utf-8"))["value"], "abc")

        # External windows require a command runtime; detached windows are allowed
        # for Python actions too.
        bad_dir = self.plugin_root / "bad-window"
        bad_dir.mkdir()
        _json_write(bad_dir / "plugin.json", {
            "schema_version": 1,
            "id": "bad-window",
            "version": "1.0.0",
            "runtime": {"type": "python", "entry": "main.py"},
            "actions": [{
                "id": "open", "handler": "open", "params": {},
                "presentation": {"window": "external"},
            }],
        })
        (bad_dir / "main.py").write_text("def open(ctx, params):\n    return {}\n", encoding="utf-8")
        bad_list = plugins.list_plugins(cfg)
        self.assertTrue(any("external" in e["error"] for e in bad_list["errors"]), bad_list["errors"])

    def test_market_pack_install_update_uninstall_with_fake_hub(self) -> None:
        import hashlib
        import zipfile

        from vision_cli import hub_client as hc
        from vision_cli import plugin_market
        from vision_cli.config import RuntimeConfig

        plugin_dir = _make_demo_plugin(self.plugin_root)
        metadata, package = plugin_market.pack_plugin_directory(plugin_dir)
        self.assertEqual(metadata["id"], "demo")
        with zipfile.ZipFile(io.BytesIO(package)) as archive:
            names = archive.namelist()
            self.assertIn("demo/plugin.json", names)
            self.assertIn("demo/main.py", names)
        sha1 = hashlib.sha256(package).hexdigest()

        v2_dir = self.root / "demo-v2"
        v2_dir.mkdir()
        _json_write(v2_dir / "plugin.json", {
            "schema_version": 1,
            "id": "demo",
            "name": "Demo Tools",
            "version": "1.3.0",
            "runtime": {"type": "python", "entry": "main.py"},
            "actions": [{"id": "echo", "handler": "echo", "params": {"type": "object", "properties": {}}}],
        })
        (v2_dir / "main.py").write_text("def echo(ctx, params):\n    return {}\n", encoding="utf-8")
        _, package2 = plugin_market.pack_plugin_directory(v2_dir)
        sha2 = hashlib.sha256(package2).hexdigest()

        class FakeHub:
            server_url = "http://hub.test"
            def __init__(self):
                self.version = "1.2.3"
                self.published = []
                self.downloads = 0
            def _version_obj(self):
                package_bytes = package if self.version == "1.2.3" else package2
                return {
                    "id": "ver-" + self.version,
                    "plugin_id": "demo",
                    "version": self.version,
                    "sha256": hashlib.sha256(package_bytes).hexdigest(),
                    "size": len(package_bytes),
                    "status": "active",
                    "manifest": json.loads(zipfile.ZipFile(io.BytesIO(package_bytes)).read("demo/plugin.json")),
                }
            def list_plugin_market(self, **kwargs):
                return {"items": [{
                    "id": "demo", "name": "Demo Tools", "latest_version": self.version,
                    "category": "测试", "description": "test plugin",
                    "manifest": self._version_obj()["manifest"],
                }], "next_cursor": None}
            def get_market_plugin(self, plugin_id):
                return {"id": plugin_id, "latest_version": self.version,
                        "versions": [self._version_obj()]}
            def get_market_plugin_version(self, plugin_id, version):
                self.version = version
                return self._version_obj()
            def download_plugin_package(self, plugin_id, version, expected_sha256=None):
                self.downloads += 1
                raw = package if version == "1.2.3" else package2
                if expected_sha256 != hashlib.sha256(raw).hexdigest():
                    raise AssertionError("checksum mismatch")
                return raw
            def publish_plugin_package(self, raw):
                self.published.append(raw)
                return {"id": "demo", "latest_version": "1.2.3", "latest_sha256": sha1}

        fake = FakeHub()
        dest = self.root / "market_plugins"
        with patch.object(hc.HubClient, "from_config", return_value=fake), \
                patch.object(hc, "load_hub_settings", return_value=hc.HubSettings(
                    server_url="http://hub.test", token="tok", token_type="user")):
            rc, market = self._invoke("plugin", "market", "--query", "demo", "--json")
            self.assertEqual(rc, 0, market)
            self.assertEqual(market["data"]["items"][0]["id"], "demo")

            rc, preview = self._invoke("plugin", "publish", str(plugin_dir), "--json")
            self.assertEqual(rc, 0, preview)
            self.assertEqual(preview["write_state"], "unchanged")
            self.assertFalse(preview["data"]["applied"])
            self.assertEqual(fake.published, [])

            rc, published = self._invoke("plugin", "publish", str(plugin_dir), "--apply", "--json")
            self.assertEqual(rc, 0, published)
            self.assertEqual(published["write_state"], "verified")
            self.assertEqual(len(fake.published), 1)
            self.assertEqual(hashlib.sha256(fake.published[0]).hexdigest(), sha1)

            rc, install_preview = self._invoke(
                "plugin", "install", "demo", "--dest", str(dest), "--json"
            )
            self.assertEqual(rc, 0, install_preview)
            self.assertEqual(install_preview["write_state"], "unchanged")
            self.assertFalse((dest / "demo").exists())

            rc, installed = self._invoke(
                "plugin", "install", "demo", "--dest", str(dest), "--apply", "--json"
            )
            self.assertEqual(rc, 0, installed)
            self.assertEqual(installed["write_state"], "verified")
            self.assertTrue((dest / "demo" / "plugin.json").is_file())
            self.assertTrue((dest / "demo" / ".installed.json").is_file())
            self.assertEqual(fake.downloads, 1)
            meta = json.loads((dest / "demo" / ".installed.json").read_text(encoding="utf-8"))
            self.assertEqual(meta["version"], "1.2.3")
            self.assertEqual(meta["hub_server"], "http://hub.test")

            # Same version again returns unchanged/no-op and does not redownload.
            rc, again = self._invoke(
                "plugin", "install", "demo", "--dest", str(dest), "--apply", "--json"
            )
            self.assertEqual(rc, 0, again)
            self.assertEqual(again["write_state"], "unchanged")
            self.assertEqual(fake.downloads, 1)

            # A different version without --replace/update is rejected before writing.
            fake.version = "1.3.0"
            rc, conflict = self._invoke(
                "plugin", "install", "demo", "--dest", str(dest), "--apply", "--json"
            )
            self.assertEqual(rc, 3, conflict)
            self.assertEqual(conflict["write_state"], "rejected")

            rc, updated = self._invoke(
                "plugin", "update", "demo", "--dest", str(dest), "--apply", "--json"
            )
            self.assertEqual(rc, 0, updated)
            self.assertEqual(updated["write_state"], "verified")
            meta = json.loads((dest / "demo" / ".installed.json").read_text(encoding="utf-8"))
            self.assertEqual(meta["version"], "1.3.0")
            self.assertEqual(meta["sha256"], sha2)

            rc, uninstall_preview = self._invoke(
                "plugin", "uninstall", "demo", "--dest", str(dest), "--json"
            )
            self.assertEqual(rc, 0, uninstall_preview)
            self.assertTrue((dest / "demo").is_dir())
            rc, uninstalled = self._invoke(
                "plugin", "uninstall", "demo", "--dest", str(dest), "--apply", "--json"
            )
            self.assertEqual(rc, 0, uninstalled)
            self.assertEqual(uninstalled["write_state"], "verified")
            self.assertFalse((dest / "demo").exists())

        # Malicious ZIP path traversal is rejected by the installer.
        bad_zip = io.BytesIO()
        with zipfile.ZipFile(bad_zip, "w") as archive:
            archive.writestr("demo/plugin.json", json.dumps({
                "schema_version": 1, "id": "demo", "version": "1.0.0",
                "runtime": {"type": "python", "entry": "main.py"},
                "actions": [{"id": "x", "handler": "x"}],
            }))
            archive.writestr("demo/../../evil.txt", "bad")
        with self.assertRaises(Exception):
            plugin_market.install_package_bytes(
                bad_zip.getvalue(), {"id": "demo", "version": "1.0.0"},
                dest_root=self.root / "bad_dest", replace=False,
            )
        self.assertFalse((self.root / "evil.txt").exists())


    def test_edge_market_browser_install_and_runner_install_helper(self) -> None:
        import hashlib

        from vision_cli import hub_client as hc
        from vision_cli import hub_runner, plugin_market
        from vision_cli.config import RuntimeConfig

        plugin_dir = _make_demo_plugin(self.plugin_root)
        metadata, package = plugin_market.pack_plugin_directory(plugin_dir)
        sha = hashlib.sha256(package).hexdigest()
        item = {
            "id": "demo", "name": "Demo Tools", "description": "test plugin", "category": "测试",
            "author": "tester", "latest_version": "1.2.3", "latest_sha256": sha,
            "latest_size": len(package),
            "manifest": plugins.read_plugin_directory(plugin_dir).to_public_dict(),
            "versions": [{
                "id": "11111111-1111-4111-8111-111111111111", "plugin_id": "demo",
                "version": "1.2.3", "sha256": sha, "size": len(package),
                "filename": "demo-1.2.3.zip", "status": "active",
                "publisher_id": "22222222-2222-4222-8222-222222222222",
                "published_at": "2026-12-21T00:00:00Z",
                "manifest": plugins.read_plugin_directory(plugin_dir).to_public_dict(),
            }],
        }
        page = {"items": [item], "next_cursor": None}
        edge_state = self.root / "edge_market" / "state"
        with patch.dict(os.environ, {
            "VISION_STATE_DIR": str(edge_state),
            "VISION_BIN_DIR": str(self.bin_dir),
        }), patch.object(hc.HubClient, "list_runner_plugins", return_value=page), \
                patch.object(hc.HubClient, "download_runner_plugin_package", return_value=package):
            server, state, port = start_bridge_server(resolve_dist_dir(), desktop_shell=True)
            state.hub_server_override = "http://hub.test"
            state.runner_token_override = "hub_runner_test"
            state.runner_device_id = "33333333-3333-4333-8333-333333333333"
            base = f"http://127.0.0.1:{port}"
            try:
                with urllib.request.urlopen(base + "/api/ipc/plugins/market?q=demo", timeout=5) as response:
                    market = json.load(response)
                self.assertTrue(market["ok"], market)
                self.assertEqual(market["data"]["items"][0]["id"], "demo")
                self.assertEqual(market["data"]["hub_server"], "http://hub.test")
                request = urllib.request.Request(
                    base + "/api/ipc/plugins/market/install",
                    headers={"Content-Type": "application/json"},
                    data=json.dumps({"id": "demo", "version": "1.2.3"}).encode("utf-8"),
                    method="POST",
                )
                with urllib.request.urlopen(request, timeout=10) as response:
                    installed = json.load(response)
                self.assertTrue(installed["ok"], installed)
                self.assertTrue(installed["data"]["changed"])
                installed_dir = self.root / "edge_market" / "plugins" / "demo"
                self.assertTrue((installed_dir / "plugin.json").is_file())
                self.assertTrue((installed_dir / ".installed.json").is_file())
            finally:
                server.shutdown()
                server.server_close()

        # Runner background helper claims a Hub install request, installs the
        # package into the shared plugin directory and reports success.
        cfg = RuntimeConfig.load(
            bin_dir=self.bin_dir, project_dir=self.project_dir,
            state_dir=self.root / "runner_under" / "state",
        )
        calls: list[dict] = []

        class FakeRunnerClient:
            server_url = "http://hub.test"
            def claim_plugin_install_request(self):
                return {"id": "44444444-4444-4444-8444-444444444444",
                        "plugin_id": "demo", "version": "1.2.3"}
            def download_runner_plugin_package(self, plugin_id, version):
                self.assert_ok(plugin_id == "demo" and version == "1.2.3")
                return package
            def finish_plugin_install_request(self, request_id, **kwargs):
                calls.append({"request_id": request_id, **kwargs})
                return {"id": request_id, **kwargs}
            @staticmethod
            def assert_ok(condition):
                if not condition:
                    raise AssertionError("unexpected download arguments")

        self.assertTrue(hub_runner._process_pending_plugin_install(cfg, FakeRunnerClient()))
        self.assertTrue((self.root / "runner_under" / "plugins" / "demo" / "plugin.json").is_file())
        self.assertEqual(len(calls), 1)
        self.assertTrue(calls[0]["ok"])
        self.assertEqual(calls[0]["installed_version"], "1.2.3")

        class FailingRunnerClient(FakeRunnerClient):
            def claim_plugin_install_request(self):
                return {"id": "55555555-5555-4555-8555-555555555555",
                        "plugin_id": "demo", "version": "1.2.3"}
            def download_runner_plugin_package(self, plugin_id, version):
                raise RuntimeError("network broken")

        self.assertFalse(hub_runner._process_pending_plugin_install(cfg, FailingRunnerClient()))
        self.assertEqual(calls[-1]["request_id"], "55555555-5555-4555-8555-555555555555")
        self.assertFalse(calls[-1]["ok"])
        self.assertIn("network broken", calls[-1]["error"])

if __name__ == "__main__":
    unittest.main()
