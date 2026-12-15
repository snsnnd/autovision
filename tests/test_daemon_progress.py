"""Daemon progress streaming: thread-local channel, server file writer, client tail."""

from __future__ import annotations

import contextlib
import io
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from vision_cli import cli, progress_channel
from vision_cli.config import RuntimeConfig
from vision_cli.daemon import VcliDaemonServer
from vision_cli.domains import daemon as daemon_dom
from vision_cli.envelope import CommandResult
from vision_cli.errors import RuntimeFailure, UsageError


def _make_cfg(tmp: Path) -> RuntimeConfig:
    return RuntimeConfig.load(
        bin_dir=tmp / "bin",
        project_dir=tmp / "projects",
        state_dir=tmp / "state",
    )


class ProgressChannelTests(unittest.TestCase):
    def setUp(self) -> None:
        progress_channel.clear_writer()
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.cfg = _make_cfg(self.root)

    def tearDown(self) -> None:
        progress_channel.clear_writer()
        self._tmp.cleanup()

    def test_emit_routes_to_registered_writer_and_clears(self) -> None:
        lines: list[str] = []
        progress_channel.set_writer(lines.append)
        progress_channel.emit("alpha")
        progress_channel.emit("beta")
        self.assertEqual(lines, ["alpha", "beta"])

        progress_channel.clear_writer()
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            progress_channel.emit("fallback")
        self.assertIn("fallback", buf.getvalue())
        self.assertEqual(lines, ["alpha", "beta"])

    def test_emit_falls_back_to_stderr_without_writer(self) -> None:
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            progress_channel.emit("plain line")
        self.assertEqual(buf.getvalue().strip(), "plain line")

    def test_broken_writer_does_not_raise(self) -> None:
        def broken(_line: str) -> None:
            raise RuntimeError("display failed")

        progress_channel.set_writer(broken)
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            progress_channel.emit("still printed")
        self.assertIn("still printed", buf.getvalue())

    def test_validate_progress_file_accepts_only_progress_dir(self) -> None:
        root = progress_channel.progress_dir(self.cfg.state_dir)
        valid = root / "abc.jsonl"
        self.assertEqual(progress_channel.validate_progress_file(self.cfg.state_dir, valid), valid.resolve())

        with self.assertRaises(UsageError):
            progress_channel.validate_progress_file(self.cfg.state_dir, "relative.jsonl")
        with self.assertRaises(UsageError):
            progress_channel.validate_progress_file(self.cfg.state_dir, "")
        with self.assertRaises(UsageError):
            progress_channel.validate_progress_file(self.cfg.state_dir, root)
        with self.assertRaises(UsageError):
            progress_channel.validate_progress_file(
                self.cfg.state_dir, root / ".." / "escape.jsonl"
            )
        with self.assertRaises(UsageError):
            progress_channel.validate_progress_file(
                self.cfg.state_dir, self.root / "elsewhere.jsonl"
            )

    def test_file_writer_creates_parent_and_appends(self) -> None:
        path = progress_channel.progress_dir(self.cfg.state_dir) / "nested" / "run.jsonl"
        with progress_channel.open_file_writer(path) as writer:
            writer("first")
            writer("second")
        self.assertEqual(path.read_text(encoding="utf-8"), "first\nsecond\n")


class ServerProgressValidationTests(unittest.TestCase):
    def setUp(self) -> None:
        progress_channel.clear_writer()
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.cfg = _make_cfg(self.root)

    def tearDown(self) -> None:
        progress_channel.clear_writer()
        self._tmp.cleanup()

    def test_execute_cli_rejects_progress_file_outside_progress_dir(self) -> None:
        server = VcliDaemonServer(self.cfg, write_state_file=False)
        with self.assertRaises(UsageError):
            server.execute_cli(
                ["buffer", "projects"],
                progress_file=str(self.root / "elsewhere.jsonl"),
            )
        with self.assertRaises(UsageError):
            server.execute_cli(["buffer", "projects"], progress_file="relative.jsonl")
        # Rejected requests never touch the per-request writer.
        self.assertIsNone(progress_channel.get_writer())

    def test_execute_cli_writes_progress_lines_and_clears_writer(self) -> None:
        server = VcliDaemonServer(self.cfg, write_state_file=False)
        progress_file = progress_channel.progress_dir(self.cfg.state_dir) / "req.jsonl"
        argv = [
            "--state-dir", str(self.cfg.state_dir),
            "algo", "live-tune",
            "--project", "demo",
            "--component", "Tool-1",
            "--space", '{"阈值":[1,2]}',
            "--objective", '{"metric":"x","goal":"minimize"}',
            "--confirm-live",
            "--progress",
        ]
        with (
            mock.patch(
                "vision_cli.domains.algo._resolve_component_tune_context",
                return_value={
                    "project": "demo",
                    "component": "Tool-1",
                    "algo": "斑点分析工具",
                    "links": {},
                    "roi": None,
                    "baseline_params": {},
                },
            ),
            mock.patch(
                "vision_cli.tuning_live._verify_live_project",
                side_effect=RuntimeFailure("host unavailable"),
            ),
        ):
            res = server.execute_cli(argv, progress_file=progress_file)

        self.assertNotEqual(res["envelope"]["returncode"], 0)
        self.assertIn("project check", progress_file.read_text(encoding="utf-8"))
        self.assertIsNone(progress_channel.get_writer())


class DaemonExecProgressTests(unittest.TestCase):
    def setUp(self) -> None:
        progress_channel.clear_writer()
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.cfg = _make_cfg(self.root)

    def tearDown(self) -> None:
        progress_channel.clear_writer()
        self._tmp.cleanup()

    def test_daemon_exec_tails_progress_and_preserves_result(self) -> None:
        progress_file = progress_channel.progress_dir(self.cfg.state_dir) / "req.jsonl"
        captured: dict[str, object] = {}

        def fake_http(cfg, path, *, method="GET", payload=None, timeout=10.0):
            captured["payload"] = dict(payload or {})
            target = Path(payload["progress_file"])
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("stage one\nstage two\npartial-tail", encoding="utf-8")
            time.sleep(0.15)
            return {
                "envelope": {
                    "returncode": 3,
                    "phase": "runtime",
                    "data": {"value": 42},
                    "error": "boom",
                    "partial": True,
                },
                "text": "hello",
            }

        buf = io.StringIO()
        with mock.patch.object(daemon_dom, "daemon_http_call", side_effect=fake_http):
            with contextlib.redirect_stderr(buf):
                result = daemon_dom.daemon_exec(
                    self.cfg, ["algo", "live-tune", "--progress"], progress_file=progress_file
                )

        self.assertEqual(captured["payload"]["progress_file"], str(progress_file))
        self.assertEqual(result.returncode, 3)
        self.assertEqual(result.phase, "runtime")
        self.assertEqual(result.data, {"value": 42})
        self.assertEqual(result.text, "hello")
        self.assertEqual(result.error, "boom")
        self.assertTrue(result.partial)
        stderr = buf.getvalue()
        self.assertIn("stage one", stderr)
        self.assertIn("stage two", stderr)
        self.assertIn("partial-tail", stderr)
        self.assertFalse(progress_file.exists(), "progress file should be cleaned up")

    def test_daemon_exec_without_progress_file_sends_no_field(self) -> None:
        captured: dict[str, object] = {}

        def fake_http(cfg, path, *, method="GET", payload=None, timeout=10.0):
            captured["payload"] = dict(payload or {})
            return {"envelope": {"returncode": 0, "data": {}}, "text": ""}

        with mock.patch.object(daemon_dom, "daemon_http_call", side_effect=fake_http):
            daemon_dom.daemon_exec(self.cfg, ["buffer", "projects"])

        self.assertNotIn("progress_file", captured["payload"])

    def test_daemon_exec_cleans_file_even_when_rpc_fails(self) -> None:
        progress_file = progress_channel.progress_dir(self.cfg.state_dir) / "fail.jsonl"

        def fake_http(cfg, path, *, method="GET", payload=None, timeout=10.0):
            target = Path(payload["progress_file"])
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("before crash\n", encoding="utf-8")
            raise RuntimeFailure("daemon went away")

        buf = io.StringIO()
        with mock.patch.object(daemon_dom, "daemon_http_call", side_effect=fake_http):
            with contextlib.redirect_stderr(buf):
                with self.assertRaises(RuntimeFailure):
                    daemon_dom.daemon_exec(
                        self.cfg, ["algo", "live-tune", "--progress"], progress_file=progress_file
                    )

        self.assertIn("before crash", buf.getvalue())
        self.assertFalse(progress_file.exists())


class CliDispatchProgressTests(unittest.TestCase):
    LIVE_ARGS = [
        "algo", "live-tune",
        "--project", "demo",
        "--component", "Tool-1",
        "--space", "{}",
        "--objective", '{"metric":"x","goal":"minimize"}',
        "--progress",
    ]

    def setUp(self) -> None:
        progress_channel.clear_writer()
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.cfg = _make_cfg(self.root)

    def tearDown(self) -> None:
        progress_channel.clear_writer()
        self._tmp.cleanup()

    def _base(self) -> list[str]:
        return ["--state-dir", str(self.cfg.state_dir), "--json", *self.LIVE_ARGS]

    def test_progress_does_not_force_local_when_daemon_available(self) -> None:
        with (
            mock.patch("vision_cli.daemon.connect_for_auto_dispatch", return_value=({}, {})),
            mock.patch.object(
                daemon_dom,
                "daemon_exec",
                return_value=CommandResult(data={"routed": "daemon"}),
            ) as exec_mock,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            rc = cli.main(self._base())

        self.assertEqual(rc, 0)
        exec_mock.assert_called_once()
        args, kwargs = exec_mock.call_args
        self.assertIn("--progress", args[1])
        progress_file = kwargs["progress_file"]
        self.assertIsNotNone(progress_file)
        progress_file = Path(progress_file)
        self.assertEqual(progress_file.parent, progress_channel.progress_dir(self.cfg.state_dir))
        self.assertEqual(progress_file.suffix, ".jsonl")

    def test_explicit_local_wins_and_routes_progress_through_channel(self) -> None:
        seen: dict[str, object] = {}

        def fake_live_tune(cfg, **kwargs):
            seen.update(kwargs)
            kwargs["progress"]("local-stage")
            return CommandResult(data={"routed": "local"})

        buf = io.StringIO()
        with (
            mock.patch("vision_cli.daemon.connect_for_auto_dispatch", return_value=({}, {})),
            mock.patch.object(daemon_dom, "daemon_exec") as exec_mock,
            mock.patch("vision_cli.tuning_live.algo_live_tune", side_effect=fake_live_tune),
            contextlib.redirect_stderr(buf),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            rc = cli.main(["--state-dir", str(self.cfg.state_dir), "--json", "--local", *self.LIVE_ARGS])

        self.assertEqual(rc, 0)
        exec_mock.assert_not_called()
        self.assertIs(seen["progress"], progress_channel.emit)
        self.assertIn("local-stage", buf.getvalue())

    def test_explicit_via_daemon_uses_progress_file(self) -> None:
        with (
            mock.patch.object(
                daemon_dom,
                "daemon_exec",
                return_value=CommandResult(data={"routed": "daemon"}),
            ) as exec_mock,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            rc = cli.main(["--state-dir", str(self.cfg.state_dir), "--json", "--via-daemon", *self.LIVE_ARGS])

        self.assertEqual(rc, 0)
        kwargs = exec_mock.call_args.kwargs
        self.assertIsNotNone(kwargs["progress_file"])
        self.assertIn("--progress", exec_mock.call_args.args[1])


if __name__ == "__main__":
    unittest.main()
