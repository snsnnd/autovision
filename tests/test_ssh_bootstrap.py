"""Tests for ``vision_cli.ssh_bootstrap``.

All Windows probing/execution goes through an injected fake runner; these tests
never launch PowerShell, Windows Update, sshd, or a real UAC prompt.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from vision_cli import ssh_bootstrap as sb
from vision_cli.elevate import ElevationRequiredError
from vision_cli.errors import RuntimeFailure, UsageError


def _json_payload(payload: dict, begin: str, end: str) -> str:
    return f"noise-before\n{begin}\n{json.dumps(payload)}\n{end}\nnoise-after\n"


def _detection_payload(
    *,
    client_state: str | None = "Installed",
    server_state: str | None = "Installed",
    service_exists: bool = True,
    status: str | None = "Running",
    start_type: str | None = "Automatic",
    listening: bool = True,
    firewall_exists: bool = True,
    query_ok: bool = True,
) -> dict:
    return {
        "capabilities": {
            "client": {
                "name": sb.OPENSSH_CLIENT_CAPABILITY,
                "state": client_state,
                "query_ok": query_ok,
                "error": None,
            },
            "server": {
                "name": sb.OPENSSH_SERVER_CAPABILITY,
                "state": server_state,
                "query_ok": query_ok,
                "error": None,
            },
        },
        "service": {
            "name": "sshd",
            "exists": service_exists,
            "status": status,
            "start_type": start_type,
            "query_ok": query_ok,
            "error": None,
        },
        "port": {
            "port": sb.SSH_PORT,
            "listening": listening,
            "count": 1 if listening else 0,
            "query_ok": query_ok,
            "error": None,
        },
        "firewall": {
            "rule_name": sb.FIREWALL_RULE_NAME,
            "exists": firewall_exists,
            "enabled": "True",
            "direction": "Inbound",
            "action": "Allow",
            "local_port": "22",
            "query_ok": query_ok,
            "error": None,
        },
    }


def _detected_snapshot(
    *,
    client_installed: bool = False,
    client_ready: bool = False,
    server_installed: bool = False,
    service_running: bool = False,
    service_automatic: bool = False,
    firewall_exists: bool = False,
) -> dict:
    return {
        "supported": True,
        "platform": "windows",
        "ok": True,
        "elevated": False,
        "client_ready": client_ready,
        "client_installed": client_installed,
        "server_installed": server_installed,
        "server_ready": service_running,
        "capabilities": {
            "client": {"installed": client_installed, "state": None, "query_ok": True},
            "server": {"installed": server_installed, "state": None, "query_ok": True},
        },
        "service": {
            "exists": server_installed or service_running,
            "running": service_running,
            "automatic": service_automatic,
            "query_ok": True,
            "status": "Running" if service_running else "Stopped",
            "start_type": "Automatic" if service_automatic else "Manual",
        },
        "port": {"port": sb.SSH_PORT, "listening": False, "query_ok": True},
        "firewall": {"rule_name": sb.FIREWALL_RULE_NAME, "exists": firewall_exists, "query_ok": True},
        "executables": {},
        "warnings": [],
        "probe": {"ok": True},
    }


def _membership_payload(
    *,
    user: str = "PC\\operator",
    user_sid: str = "S-1-5-21-1",
    in_administrators: bool = False,
    query_ok: bool = True,
    members: list[str] | None = None,
    error: str | None = None,
) -> dict:
    return {
        "group": "Administrators",
        "query_ok": query_ok,
        "error": error,
        "user": user,
        "user_sid": user_sid,
        "in_administrators": in_administrators,
        "elevated_token": False,
        "members": members if members is not None else ["PC\\admin"],
    }


class FakeRunner:
    """Deterministic runner: answers probes, records mutating calls."""

    def __init__(
        self,
        *,
        detection: dict | None = None,
        membership: dict | None = None,
        fail_when: str | None = None,
    ) -> None:
        self.calls: list[list[str]] = []
        self.detection = detection or _detection_payload()
        self.membership = membership or _membership_payload()
        self.fail_when = fail_when

    def __call__(self, argv, *, timeout=None):
        tokens = [str(token) for token in argv]
        self.calls.append(tokens)
        script = tokens[-1]
        if sb._ADMIN_JSON_BEGIN in script:
            return SimpleNamespace(
                returncode=0,
                stdout=_json_payload(self.membership, sb._ADMIN_JSON_BEGIN, sb._ADMIN_JSON_END),
                stderr="",
            )
        if sb._JSON_BEGIN in script:
            return SimpleNamespace(
                returncode=0,
                stdout=_json_payload(self.detection, sb._JSON_BEGIN, sb._JSON_END),
                stderr="",
            )
        if self.fail_when and self.fail_when in script:
            return SimpleNamespace(returncode=1, stdout="", stderr="simulated failure")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    def mutating_calls(self) -> list[list[str]]:
        return [
            call
            for call in self.calls
            if sb._JSON_BEGIN not in call[-1] and sb._ADMIN_JSON_BEGIN not in call[-1]
        ]


class DetectTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_detect_is_structured_and_never_mutates(self) -> None:
        runner = FakeRunner(
            detection=_detection_payload(
                client_state="NotPresent",
                server_state="NotPresent",
                service_exists=False,
                status=None,
                start_type=None,
                listening=False,
                firewall_exists=False,
            )
        )
        with mock.patch.object(sb, "is_admin", return_value=False):
            result = sb.detect(
                runner=runner,
                which=lambda name: None,
                system32_dir=Path(self.tmp.name) / "missing-system32",
            )

        self.assertTrue(result["supported"])
        self.assertEqual(result["platform"], "windows")
        self.assertEqual(result["capabilities"]["client"]["state"], "NotPresent")
        self.assertFalse(result["capabilities"]["client"]["installed"])
        self.assertFalse(result["service"]["exists"])
        self.assertFalse(result["port"]["listening"])
        self.assertFalse(result["firewall"]["exists"])
        self.assertFalse(result["client_ready"])
        self.assertFalse(result["server_installed"])
        self.assertFalse(result["elevated"])
        self.assertTrue(any("管理员" in item for item in result["warnings"]))

        self.assertEqual(len(runner.calls), 1)
        script = runner.calls[0][-1]
        for probe in ("Get-WindowsCapability", "Get-Service", "Get-NetTCPConnection", "Get-NetFirewallRule"):
            self.assertIn(probe, script)
        for mutator in ("Add-WindowsCapability", "Start-Service", "New-NetFirewallRule", "Add-LocalGroupMember"):
            self.assertNotIn(mutator, script)

    def test_detect_returns_unsupported_on_non_windows(self) -> None:
        with mock.patch.object(sb.os, "name", "posix"):
            result = sb.detect(runner=FakeRunner())
        self.assertFalse(result["supported"])
        self.assertFalse(result["ok"])
        self.assertIn("仅 Windows", " ".join(result["warnings"]))


class PreviewPlanTests(unittest.TestCase):
    def test_preview_generates_client_commands_without_running_them(self) -> None:
        runner = FakeRunner()
        plan = sb.plan_install(
            detection=_detected_snapshot(),
            components=("client",),
            runner=runner,
        )

        self.assertTrue(plan["preview"])
        self.assertFalse(plan["apply"])
        self.assertEqual(runner.calls, [])
        self.assertFalse(plan["changes_admin_membership"])
        self.assertEqual(plan["components"], ["client"])
        self.assertEqual(len(plan["commands"]), 1)
        script = plan["commands"][0][-1]
        self.assertIn("Add-WindowsCapability -Online -Name 'OpenSSH.Client~~~~0.0.1.0'", script)
        self.assertNotIn("OpenSSH.Server", script)
        self.assertNotIn("sshd", script)
        self.assertIn("install_client", [action["id"] for action in plan["actions"]])

    def test_default_components_are_client_only(self) -> None:
        plan = sb.plan_install(detection=_detected_snapshot(), runner=FakeRunner())
        self.assertEqual(plan["components"], ["client"])
        self.assertNotIn("install_server", [action["id"] for action in plan["actions"]])

    def test_components_accepts_a_single_string(self) -> None:
        plan = sb.plan_install(
            detection=_detected_snapshot(),
            components="server",
            runner=FakeRunner(),
        )
        self.assertEqual(plan["components"], ["server"])
        self.assertEqual(
            [action["id"] for action in plan["actions"]],
            ["install_server", "set_service_startup", "start_service", "firewall_rule"],
        )

    def test_components_accepts_both_alias(self) -> None:
        plan = sb.plan_install(
            detection=_detected_snapshot(),
            components="both",
            runner=FakeRunner(),
        )
        self.assertEqual(plan["components"], ["client", "server"])

    def test_server_plan_includes_service_and_firewall_commands(self) -> None:
        plan = sb.plan_install(
            detection=_detected_snapshot(),
            components=("client", "server"),
            runner=FakeRunner(),
        )

        ids = [action["id"] for action in plan["actions"]]
        self.assertEqual(
            ids,
            ["install_client", "install_server", "set_service_startup", "start_service", "firewall_rule"],
        )
        scripts = [call[-1] for call in plan["commands"]]
        self.assertTrue(any("OpenSSH.Server~~~~0.0.1.0" in script for script in scripts))
        self.assertTrue(any("Set-Service -Name 'sshd' -StartupType Automatic" in script for script in scripts))
        self.assertTrue(any("Start-Service -Name 'sshd'" in script for script in scripts))
        firewall = next(script for script in scripts if "New-NetFirewallRule" in script)
        self.assertIn("-LocalPort 22", firewall)
        self.assertIn(f"-Name '{sb.FIREWALL_RULE_NAME}'", firewall)

    def test_unknown_component_is_rejected(self) -> None:
        with self.assertRaises(UsageError):
            sb.plan_install(detection=_detected_snapshot(), components=("bogus",), runner=FakeRunner())

    def test_invalid_port_is_rejected(self) -> None:
        with self.assertRaises(UsageError):
            sb.plan_install(detection=_detected_snapshot(), runner=FakeRunner(), port=0)


class ApplyTests(unittest.TestCase):
    def setUp(self) -> None:
        patcher = mock.patch.object(sb, "is_admin", return_value=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_apply_requires_elevation_and_runs_nothing(self) -> None:
        runner = FakeRunner()
        with mock.patch.object(sb, "is_admin", return_value=False):
            with self.assertRaises(ElevationRequiredError):
                sb.plan_install(apply=True, detection=_detected_snapshot(), runner=runner)

        self.assertEqual(runner.calls, [])

    def test_apply_builds_exact_idempotent_command_sequence(self) -> None:
        runner = FakeRunner()
        result = sb.plan_install(
            apply=True,
            components=("client", "server"),
            detection=_detected_snapshot(),
            runner=runner,
            verify=False,
        )

        expected_scripts = [
            "Add-WindowsCapability -Online -Name 'OpenSSH.Client~~~~0.0.1.0' -ErrorAction Stop | Out-Null",
            "Add-WindowsCapability -Online -Name 'OpenSSH.Server~~~~0.0.1.0' -ErrorAction Stop | Out-Null",
            "Set-Service -Name 'sshd' -StartupType Automatic -ErrorAction Stop",
            "$svc = Get-Service -Name 'sshd' -ErrorAction Stop; if ($svc.Status -ne 'Running') { Start-Service -Name 'sshd' -ErrorAction Stop }",
        ]
        self.assertEqual([call[-1] for call in runner.calls[:4]], expected_scripts)
        self.assertIn("New-NetFirewallRule", runner.calls[4][-1])
        self.assertIn("-LocalPort 22", runner.calls[4][-1])

        self.assertTrue(result["applied"])
        self.assertTrue(result["changed"])
        self.assertEqual(
            [entry["id"] for entry in result["executed"]],
            ["install_client", "install_server", "set_service_startup", "start_service", "firewall_rule"],
        )
        self.assertTrue(result["elevation"]["elevated"])
        self.assertIsNone(result["verification"])

    def test_apply_is_noop_when_already_installed(self) -> None:
        runner = FakeRunner()
        detection = _detected_snapshot(
            client_installed=True,
            client_ready=True,
            server_installed=True,
            service_running=True,
            service_automatic=True,
            firewall_exists=True,
        )
        # No admin override: an idempotent no-op must not need UAC.
        with mock.patch.object(sb, "is_admin", return_value=False):
            result = sb.plan_install(
                apply=True,
                components=("client", "server"),
                detection=detection,
                runner=runner,
                verify=False,
            )

        self.assertEqual(runner.calls, [])
        self.assertEqual(result["commands"], [])
        self.assertTrue(result["applied"])
        self.assertFalse(result["changed"])
        self.assertEqual(result["executed"], [])
        self.assertEqual(
            result["skipped"],
            ["install_client", "install_server", "set_service_startup", "start_service", "firewall_rule"],
        )

    def test_apply_failure_surfaces_action_and_partial_state(self) -> None:
        runner = FakeRunner(fail_when="Add-WindowsCapability -Online -Name 'OpenSSH.Client~~~~0.0.1.0'")
        with self.assertRaises(RuntimeFailure) as raised:
            sb.plan_install(
                apply=True,
                components=("client",),
                detection=_detected_snapshot(),
                runner=runner,
                    verify=False,
            )

        error = raised.exception
        self.assertEqual(error.code, "SSH_BOOTSTRAP_APPLY_FAILED")
        self.assertEqual(error.details["action"], "install_client")
        self.assertEqual(error.details["exit_code"], 1)
        self.assertIn("simulated failure", error.details["stderr_tail"])
        self.assertTrue(error.partial)


class AdminMembershipTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patcher = mock.patch.object(sb, "is_admin", return_value=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_admin_membership_is_read_only(self) -> None:
        runner = FakeRunner(
            membership=_membership_payload(
                in_administrators=False,
                members=["PC\\admin", "PC\\auditor"],
            )
        )
        result = sb.admin_membership(runner=runner)

        self.assertTrue(result["query_ok"])
        self.assertFalse(result["in_administrators"])
        self.assertEqual(result["member_count"], 2)
        self.assertEqual(result["members"], ["PC\\admin", "PC\\auditor"])
        self.assertFalse(result["changes_made"])
        self.assertEqual(len(runner.calls), 1)
        self.assertIn("Get-LocalGroupMember", runner.calls[0][-1])
        self.assertNotIn("Add-LocalGroupMember", runner.calls[0][-1])

    def test_grant_refused_without_explicit_flag(self) -> None:
        runner = FakeRunner()
        with self.assertRaises(UsageError) as raised:
            sb.grant_admin_membership("PC\\alice", runner=runner)
        self.assertEqual(raised.exception.code, "SSH_BOOTSTRAP_ADMIN_GRANT_REFUSED")
        self.assertEqual(runner.calls, [])

    def test_grant_refused_non_interactive(self) -> None:
        runner = FakeRunner()
        with self.assertRaises(UsageError) as raised:
            sb.grant_admin_membership(
                "PC\\alice",
                grant_admin=True,
                confirm_token=sb.admin_grant_confirmation_token("PC\\alice"),
                interactive=False,
                runner=runner,
                audit_log=Path(self.tmp.name) / "audit.jsonl",
            )
        self.assertEqual(raised.exception.code, "SSH_BOOTSTRAP_ADMIN_GRANT_NON_INTERACTIVE")
        self.assertEqual(runner.calls, [])

    def test_grant_requires_exact_confirmation_token(self) -> None:
        runner = FakeRunner()
        with self.assertRaises(UsageError) as raised:
            sb.grant_admin_membership(
                "PC\\alice",
                grant_admin=True,
                confirm_token="yes",
                interactive=True,
                runner=runner,
                audit_log=Path(self.tmp.name) / "audit.jsonl",
                membership=_membership_payload(in_administrators=False),
                )
        self.assertEqual(raised.exception.code, "SSH_BOOTSTRAP_ADMIN_GRANT_CONFIRMATION_REQUIRED")
        self.assertEqual(runner.calls, [])

    def test_grant_rejects_unsafe_usernames(self) -> None:
        for bad in ("alice'; Remove-Item C:\\x", "alice\nadmin", "$(whoami)", "-alice"):
            with self.subTest(bad=bad):
                with self.assertRaises(UsageError):
                    sb.grant_admin_membership(
                        bad,
                        grant_admin=True,
                        confirm_token=sb.admin_grant_confirmation_token(bad),
                        interactive=True,
                        runner=FakeRunner(),
                        audit_log=Path(self.tmp.name) / "audit.jsonl",
                    )

    def test_grant_uses_add_local_group_member_and_audits_without_secrets(self) -> None:
        runner = FakeRunner()
        audit_path = Path(self.tmp.name) / "ssh_bootstrap" / "admin_grants.jsonl"
        token = sb.admin_grant_confirmation_token("PC\\alice")

        result = sb.grant_admin_membership(
            "PC\\alice",
            grant_admin=True,
            confirm_token=token,
            interactive=True,
            runner=runner,
            audit_log=audit_path,
            membership=_membership_payload(in_administrators=False, user="PC\\operator"),
        )

        self.assertTrue(result["changed"])
        self.assertFalse(result["already_member"])
        self.assertTrue(result["changes_admin_membership"])
        self.assertEqual(len(runner.calls), 1)
        script = runner.calls[0][-1]
        self.assertIn("Add-LocalGroupMember -Group 'Administrators' -Member 'PC\\alice'", script)

        self.assertTrue(audit_path.is_file())
        raw = audit_path.read_text(encoding="utf-8")
        records = [json.loads(line) for line in raw.splitlines() if line.strip()]
        self.assertEqual([record["outcome"] for record in records], ["requested", "applied"])
        self.assertTrue(all(record["target_user"] == "PC\\alice" for record in records))
        self.assertTrue(all(record["token_verified"] is True for record in records))
        self.assertNotIn(token, raw)
        self.assertNotIn("GRANT-ADMIN:", raw)

    def test_grant_is_idempotent_for_existing_administrator(self) -> None:
        runner = FakeRunner()
        audit_path = Path(self.tmp.name) / "audit.jsonl"
        result = sb.grant_admin_membership(
            "PC\\alice",
            grant_admin=True,
            confirm_token=sb.admin_grant_confirmation_token("PC\\alice"),
            interactive=True,
            runner=runner,
            audit_log=audit_path,
            membership=_membership_payload(in_administrators=True),
        )

        self.assertFalse(result["changed"])
        self.assertTrue(result["already_member"])
        self.assertEqual(runner.calls, [])
        records = [json.loads(line) for line in audit_path.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(records[-1]["outcome"], "already_member")
        self.assertFalse(records[-1]["changes_admin_membership"])

    def test_grant_refuses_when_membership_cannot_be_verified(self) -> None:
        runner = FakeRunner()
        with self.assertRaises(RuntimeFailure) as raised:
            sb.grant_admin_membership(
                "PC\\alice",
                grant_admin=True,
                confirm_token=sb.admin_grant_confirmation_token("PC\\alice"),
                interactive=True,
                runner=runner,
                audit_log=Path(self.tmp.name) / "audit.jsonl",
                membership=_membership_payload(query_ok=False, error="access denied"),
                )
        self.assertEqual(raised.exception.code, "SSH_BOOTSTRAP_ADMIN_GRANT_UNVERIFIED")
        self.assertEqual(runner.calls, [])


class InstallerProfileTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patcher = mock.patch.object(sb, "is_admin", return_value=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def _all_installed() -> dict:
        return _detected_snapshot(
            client_installed=True,
            client_ready=True,
            server_installed=True,
            service_running=True,
            service_automatic=True,
            firewall_exists=True,
        )

    def test_default_does_not_grant_admin(self) -> None:
        runner = FakeRunner()
        result = sb.installer_profile(detection=self._all_installed(), runner=runner)

        self.assertTrue(result["installer_profile"])
        self.assertFalse(result["admin_membership"]["requested"])
        self.assertFalse(result["admin_membership"]["granted"])
        self.assertFalse(result["admin_membership"]["changes_admin_membership"])
        self.assertFalse(result["admin_changed"])
        self.assertFalse(result["changed"])
        self.assertEqual(runner.calls, [])
        self.assertIn("Administrators", result["uac_note"])

    def test_grant_without_token_is_refused_before_install(self) -> None:
        runner = FakeRunner()
        with self.assertRaises(UsageError) as raised:
            sb.installer_profile(
                grant_admin=True,
                admin_user="PC\\alice",
                confirm_token=None,
                detection=self._all_installed(),
                runner=runner,
            )
        self.assertEqual(
            raised.exception.code,
            "SSH_BOOTSTRAP_ADMIN_GRANT_CONFIRMATION_REQUIRED",
        )
        self.assertEqual(runner.calls, [])

    def test_grant_requires_explicit_admin_user(self) -> None:
        runner = FakeRunner()
        with self.assertRaises(UsageError) as raised:
            sb.installer_profile(
                grant_admin=True,
                admin_user=None,
                confirm_token="GRANT-ADMIN:",
                detection=self._all_installed(),
                runner=runner,
            )
        self.assertEqual(
            raised.exception.code,
            "SSH_BOOTSTRAP_ADMIN_GRANT_USER_REQUIRED",
        )
        self.assertEqual(runner.calls, [])

    def test_preview_with_token_reports_would_grant_without_changing_anything(self) -> None:
        runner = FakeRunner()
        result = sb.installer_profile(
            grant_admin=True,
            admin_user="PC\\alice",
            confirm_token=sb.admin_grant_confirmation_token("PC\\alice"),
            detection=self._all_installed(),
            runner=runner,
            audit_log=Path(self.tmp.name) / "audit.jsonl",
        )
        block = result["admin_membership"]
        self.assertTrue(block["requested"])
        self.assertTrue(block["would_grant"])
        self.assertFalse(block["granted"])
        self.assertFalse(result["admin_changed"])
        self.assertFalse(result["changed"])
        self.assertEqual(runner.calls, [])
        self.assertIn("UAC", result["uac_note"])

    def test_apply_with_token_calls_audited_grant(self) -> None:
        audit_path = Path(self.tmp.name) / "audit.jsonl"
        runner = FakeRunner()
        token = sb.admin_grant_confirmation_token("PC\\alice")
        result = sb.installer_profile(
            apply=True,
            grant_admin=True,
            admin_user="PC\\alice",
            confirm_token=token,
            audit_log=audit_path,
            detection=self._all_installed(),
            runner=runner,
            verify=False,
        )

        block = result["admin_membership"]
        self.assertTrue(block["requested"])
        self.assertTrue(block["granted"])
        self.assertTrue(block["changes_admin_membership"])
        self.assertTrue(result["admin_changed"])
        self.assertTrue(result["changed"])
        mutating = runner.mutating_calls()
        self.assertEqual(len(mutating), 1)
        self.assertIn(
            "Add-LocalGroupMember -Group 'Administrators' -Member 'PC\\alice'",
            mutating[0][-1],
        )

        raw = audit_path.read_text(encoding="utf-8")
        self.assertIn('"outcome": "applied"', raw)
        self.assertNotIn(token, raw)
        self.assertNotIn("PRIVATE KEY", raw)

    def test_apply_when_already_administrator_is_noop(self) -> None:
        audit_path = Path(self.tmp.name) / "audit.jsonl"
        runner = FakeRunner(membership=_membership_payload(in_administrators=True))
        result = sb.installer_profile(
            apply=True,
            grant_admin=True,
            admin_user="PC\\alice",
            confirm_token=sb.admin_grant_confirmation_token("PC\\alice"),
            audit_log=audit_path,
            detection=self._all_installed(),
            runner=runner,
            verify=False,
        )

        self.assertFalse(result["admin_changed"])
        self.assertFalse(result["changed"])
        self.assertTrue(result["admin_membership"]["already_member"])
        self.assertFalse(result["admin_membership"]["granted"])
        self.assertEqual(runner.mutating_calls(), [])

    def test_installer_output_contains_no_secrets(self) -> None:
        result = sb.installer_profile(
            grant_admin=True,
            admin_user="PC\\alice",
            confirm_token=sb.admin_grant_confirmation_token("PC\\alice"),
            detection=self._all_installed(),
            runner=FakeRunner(),
            audit_log=Path(self.tmp.name) / "audit.jsonl",
        )
        blob = json.dumps(result, ensure_ascii=False)
        for forbidden in ("PRIVATE KEY", "BEGIN OPENSSH", "password", "passphrase"):
            self.assertNotIn(forbidden, blob)
        self.assertFalse(result["admin_membership"]["granted"])


REPO_ROOT = Path(__file__).resolve().parents[1]


class PowerShellPreviewTests(unittest.TestCase):
    """Read-only smoke tests for the two PowerShell entry points.

    Only preview paths are exercised live. Apply paths that would install
    capabilities, copy packages, register tasks, or modify Administrators are
    covered by the mocked Python tests and manual smoke steps in the docs.
    """

    @classmethod
    def setUpClass(cls) -> None:
        cls.ps = shutil.which("powershell.exe") if os.name == "nt" else None
        if not cls.ps:
            raise unittest.SkipTest("Windows PowerShell not available")

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def _run(self, script_name: str, *args: object) -> subprocess.CompletedProcess[str]:
        script = REPO_ROOT / "tools" / script_name
        cmd = [
            str(self.ps),
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(script),
            *[str(arg) for arg in args],
        ]
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=180,
        )

    def _json(self, result: subprocess.CompletedProcess[str]) -> dict:
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_bootstrap_preview_excludes_admin_by_default(self) -> None:
        data = self._json(self._run("ssh_bootstrap.ps1", "-Preview", "-SkipSlowProbes"))
        self.assertTrue(data["ok"])
        self.assertFalse(any("Add-LocalGroupMember" in command for command in data["commands"]))
        self.assertFalse(data["changes_admin_membership"])
        blob = json.dumps(data, ensure_ascii=False)
        for forbidden in ("PRIVATE KEY", "BEGIN OPENSSH", "password", "passphrase"):
            self.assertNotIn(forbidden, blob)

    def test_bootstrap_preview_includes_admin_only_with_explicit_grant(self) -> None:
        audit = self.root / "admin_grants.jsonl"
        data = self._json(
            self._run(
                "ssh_bootstrap.ps1",
                "-Preview",
                "-SkipSlowProbes",
                "-GrantAdmin",
                "-AdminUser",
                "VCLI_TEST_NOT_A_MEMBER",
                "-AuditLog",
                audit,
            )
        )
        self.assertTrue(data["ok"])
        self.assertTrue(any("Add-LocalGroupMember" in command for command in data["commands"]))
        self.assertTrue(data["admin_membership"]["requested"])
        self.assertFalse(data["admin_membership"]["granted"])
        self.assertFalse(data["changes_admin_membership"])
        self.assertFalse(audit.exists())

    def _make_source(self) -> Path:
        source = self.root / "pkg"
        (source / "_internal").mkdir(parents=True)
        (source / "vcli.exe").write_bytes(b"")
        return source

    def test_installer_preview_lists_steps_without_side_effects(self) -> None:
        source = self._make_source()
        target = self.root / "target"
        state = self.root / "state"
        data = self._json(
            self._run(
                "install_client.ps1",
                "-Preview",
                "-SkipSlowProbes",
                "-SourceDir",
                source,
                "-TargetDir",
                target,
                "-StateDir",
                state,
            )
        )
        self.assertTrue(data["ok"])
        self.assertTrue(data["preview"])
        self.assertEqual(
            [step["id"] for step in data["steps"]],
            ["ssh_bootstrap", "copy_package", "verify_version", "daemon_autostart", "daemon_health"],
        )
        self.assertTrue(any("daemon install-autostart" in command for command in data["commands"]))
        self.assertFalse(any("Add-LocalGroupMember" in command for command in data["commands"]))
        self.assertFalse(data["admin_membership"]["requested"])
        self.assertFalse(target.exists())
        self.assertFalse(state.exists())

    def test_installer_preview_admin_command_requires_grant_switch(self) -> None:
        source = self._make_source()
        target = self.root / "target"
        state = self.root / "state"
        audit = self.root / "admin_grants.jsonl"

        base = self._json(
            self._run(
                "install_client.ps1",
                "-Preview",
                "-SkipSlowProbes",
                "-SourceDir",
                source,
                "-TargetDir",
                target,
                "-StateDir",
                state,
            )
        )
        granted = self._json(
            self._run(
                "install_client.ps1",
                "-Preview",
                "-SkipSlowProbes",
                "-SourceDir",
                source,
                "-TargetDir",
                target,
                "-StateDir",
                state,
                "-GrantAdmin",
                "-AdminUser",
                "VCLI_TEST_NOT_A_MEMBER",
                "-AdminAuditLog",
                audit,
            )
        )

        self.assertFalse(any("Add-LocalGroupMember" in command for command in base["commands"]))
        self.assertFalse(
            any(
                "Add-LocalGroupMember" in command
                for command in base.get("ssh_bootstrap", {}).get("commands", [])
            )
        )
        self.assertTrue(
            any(
                "Add-LocalGroupMember" in command
                for command in granted.get("ssh_bootstrap", {}).get("commands", [])
            )
        )
        self.assertTrue(granted["admin_membership"]["requested"])
        self.assertFalse(granted["admin_membership"]["granted"])
        self.assertFalse(granted["changes_admin_membership"])
        self.assertFalse(audit.exists())


class NoSecretTests(unittest.TestCase):
    def test_plan_and_detection_outputs_contain_no_key_or_password_material(self) -> None:
        plan = sb.plan_install(
            components=("client", "server"),
            detection=_detected_snapshot(),
            runner=FakeRunner(),
        )
        blob = json.dumps(plan, ensure_ascii=False)
        for forbidden in ("PRIVATE KEY", "BEGIN OPENSSH", "password", "Password", "passphrase"):
            self.assertNotIn(forbidden, blob)
        self.assertFalse(plan["changes_admin_membership"])
        self.assertEqual(plan["admin_membership_policy"], "read_only_by_default")


if __name__ == "__main__":
    unittest.main()
