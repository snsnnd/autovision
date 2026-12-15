"""Routing model and HTTP adapter tests: no host, processes, DLLs or sockets."""

from __future__ import annotations

import itertools
import json
import os
import sys
import threading
import unittest
from dataclasses import FrozenInstanceError
from pathlib import Path
from unittest.mock import MagicMock, patch

HARNESS_ROOT = Path(__file__).resolve().parents[1]
if str(HARNESS_ROOT) not in sys.path:
    sys.path.insert(0, str(HARNESS_ROOT))

from vision_cli import host_client as hc
from vision_cli.errors import RuntimeFailure, UsageError, ValidationError
from vision_cli.runtime_route import (
    Execution, RouteResolution, RoutedResult, RuntimeRoute, Target, Transport,
    current_route, normalize_route, use_route,
)


class RuntimeRouteTests(unittest.TestCase):
    def test_defaults_and_all_dimension_combinations(self) -> None:
        self.assertEqual(normalize_route().to_dict(), {
            "transport": "auto", "execution": "auto", "target": "auto",
        })
        for transport, execution, target in itertools.product(Transport, Execution, Target):
            with self.subTest(transport=transport, execution=execution, target=target):
                route = normalize_route(
                    transport=transport.value, execution=execution.value, target=target.value,
                )
                self.assertIs(route.transport, transport)
                self.assertIs(route.execution, execution)
                self.assertIs(route.target, target)
                self.assertEqual(RuntimeRoute(**json.loads(json.dumps(route.to_dict()))), route)

    def test_legacy_aliases(self) -> None:
        self.assertEqual(normalize_route(local=True), RuntimeRoute("auto", "direct", "auto"))
        self.assertEqual(normalize_route(via_daemon=True), RuntimeRoute("auto", "daemon", "auto"))
        self.assertEqual(
            normalize_route(local=True, transport="native", execution="direct", target="sandbox"),
            RuntimeRoute("native", "direct", "sandbox"),
        )
        # Execution aliases are orthogonal to transport and target.
        self.assertEqual(normalize_route(transport="http", via_daemon=True), RuntimeRoute("http", "daemon", "auto"))
        self.assertEqual(normalize_route(transport="http", local=True, target="host"), RuntimeRoute("http", "direct", "host"))

    def test_alias_conflicts_are_usage_errors(self) -> None:
        for options in (
            {"local": True, "via_daemon": True},
            {"local": True, "execution": "daemon"},
            {"local": True, "execution": "auto"},
            {"via_daemon": True, "execution": "direct"},
        ):
            with self.subTest(options=options), self.assertRaises(UsageError) as caught:
                normalize_route(**options)
            self.assertEqual(caught.exception.returncode, 2)

    def test_invalid_values_are_rejected_even_when_constructed_directly(self) -> None:
        for name, value in (
            ("transport", "tcp"), ("execution", "local"), ("target", "live"),
            ("transport", ""), ("execution", None), ("target", []),
        ):
            with self.subTest(name=name, value=value), self.assertRaises(UsageError):
                RuntimeRoute(**{name: value})
        for options in ({"local": "false"}, {"via_daemon": 1}):
            with self.subTest(options=options), self.assertRaises(UsageError):
                normalize_route(**options)

    def test_route_is_immutable(self) -> None:
        route = RuntimeRoute()
        with self.assertRaises(FrozenInstanceError):
            route.transport = Transport.HTTP
        snapshot = route.to_dict()
        snapshot["target"] = "sandbox"
        self.assertIs(route.target, Target.AUTO)

    def test_pending_and_selected_routes_have_json_safe_evidence(self) -> None:
        requested = RuntimeRoute()
        self.assertEqual(RouteResolution(requested).to_dict(), {
            "requested": requested.to_dict(), "actual": None,
            "fallback": False, "fallback_reason": None,
        })
        selected = RouteResolution(requested, RuntimeRoute("http", "direct", "host"))
        self.assertFalse(selected.fallback)
        self.assertEqual(json.loads(json.dumps(selected.to_dict()))["actual"]["transport"], "http")

    def test_auto_fallback_is_explicit_and_preserves_other_dimensions(self) -> None:
        requested = RuntimeRoute(execution="daemon", target="sandbox")
        actual = RuntimeRoute("http", "daemon", "sandbox")
        resolution = RouteResolution(requested, actual, "native backend unavailable")
        self.assertTrue(resolution.fallback)
        self.assertEqual(resolution.to_dict()["fallback_reason"], "native backend unavailable")
        result = RoutedResult({"answer": 1}, resolution)
        self.assertEqual(result.value, {"answer": 1})
        self.assertIs(result.routing, resolution)

    def test_invalid_route_evidence_is_rejected(self) -> None:
        for requested, actual, reason in (
            (RuntimeRoute(), RuntimeRoute(), None),  # actual cannot be auto
            (RuntimeRoute(), RuntimeRoute("http", "auto", "host"), None),
            (RuntimeRoute(), RuntimeRoute("http", "direct", "auto"), None),
            (RuntimeRoute(execution="direct"), RuntimeRoute("http", "daemon", "host"), None),
            (RuntimeRoute(target="host"), RuntimeRoute("http", "direct", "sandbox"), None),
            (RuntimeRoute("native"), RuntimeRoute("http", "direct", "host"), "unavailable"),
            (RuntimeRoute("http"), RuntimeRoute("http", "direct", "host"), "unavailable"),
            (RuntimeRoute(), None, "unavailable"),
            (RuntimeRoute(), RuntimeRoute("http", "direct", "host"), "  "),
            (RuntimeRoute(), RuntimeRoute("http", "direct", "host"), False),
            ({}, None, None),
            (RuntimeRoute(), {}, None),
        ):
            with self.subTest(requested=requested, actual=actual, reason=reason), self.assertRaises(UsageError):
                RouteResolution(requested, actual, reason)


class RoutedHttpClientTests(unittest.TestCase):
    def test_request_preserves_payload_status_and_call_options(self) -> None:
        payload = {"attrNames": ["component.attr"]}
        response = {"attrVals": ["value"]}
        for transport in ("auto", "http"):
            with self.subTest(transport=transport), patch.object(hc, "post_json", return_value=(201, response)) as post:
                result = hc.post_json_routed(
                    "http://stub/mvp/get-attributes", payload,
                    route=RuntimeRoute(transport), timeout=7.0, expect_json=False,
                )
                post.assert_called_once_with(
                    "http://stub/mvp/get-attributes", payload, timeout=7.0, expect_json=False,
                )
                self.assertEqual(result.value[0], 201)
                self.assertIs(result.value[1], response)
                self.assertEqual(response, {"attrVals": ["value"]})
                self.assertEqual(result.routing.requested.transport.value, transport)
                self.assertIs(result.routing.actual.transport, Transport.HTTP)
                self.assertEqual(result.routing.fallback, transport == "auto")
                if transport == "auto":
                    self.assertTrue(result.routing.fallback_reason)

    def test_discovery_delegates_exe_scoped_options(self) -> None:
        exe = Path("isolated/MVPlatform.exe")
        with patch.object(hc, "discover_base", return_value="http://stub/mvp/") as discover:
            result = hc.discover_base_routed(exe, port=12345, timeout=0.4)
            discover.assert_called_once_with(exe, url=None, port=12345, timeout=0.4)
            self.assertEqual(result.value, "http://stub/mvp/")
            self.assertEqual(result.routing.actual, RuntimeRoute("http", "direct", "host"))

    def test_explicit_url_retains_non_probing_legacy_behavior(self) -> None:
        with patch.object(hc, "listening_ports_for_exe") as ports, patch.object(hc, "post_json") as post:
            result = hc.discover_base_routed(Path("isolated/MVPlatform.exe"), url="http://stub/mvp")
            self.assertEqual(result.value, "http://stub/mvp/")
            ports.assert_not_called()
            post.assert_not_called()
            # Old API remains a str, not a routed result.
            self.assertIsInstance(hc.discover_base(Path("unused"), url="http://stub/mvp"), str)

    def test_unsupported_routes_fail_before_discovery_or_request(self) -> None:
        for route in (
            RuntimeRoute("native"), RuntimeRoute(execution="daemon"),
            RuntimeRoute(target="sandbox"), RuntimeRoute("native", "daemon", "sandbox"),
        ):
            with self.subTest(route=route), patch.object(hc, "post_json") as post, patch.object(hc, "discover_base") as discover:
                for call in (
                    lambda: hc.post_json_routed("http://stub/mvp/test", {}, route=route),
                    lambda: hc.discover_base_routed(Path("isolated/MVPlatform.exe"), route=route),
                ):
                    with self.assertRaises(RuntimeFailure) as caught:
                        call()
                    evidence = caught.exception.details["routing"]
                    self.assertEqual(evidence["requested"], route.to_dict())
                    self.assertIsNone(evidence["actual"])
                    self.assertFalse(evidence["fallback"])
                post.assert_not_called()
                discover.assert_not_called()

    def test_request_failure_preserves_error_semantics_and_reports_attempt(self) -> None:
        error = ValidationError("readback mismatch", details={"writes": ["a"]}, partial=True)
        with patch.object(hc, "post_json", side_effect=error) as post:
            with self.assertRaises(ValidationError) as caught:
                hc.post_json_routed("http://stub/mvp/test", {}, route=RuntimeRoute("http"))
            post.assert_called_once()
        self.assertIs(caught.exception, error)
        self.assertEqual(error.returncode, 4)
        self.assertTrue(error.partial)
        self.assertEqual(error.details["writes"], ["a"])
        self.assertEqual(error.details["routing"]["actual"]["transport"], "http")
        self.assertFalse(error.details["routing"]["fallback"])

    def test_discovery_failure_reports_selected_backend_without_retry(self) -> None:
        error = RuntimeFailure("no listening ports")
        with patch.object(hc, "discover_base", side_effect=error) as discover:
            with self.assertRaises(RuntimeFailure) as caught:
                hc.discover_base_routed(Path("isolated/MVPlatform.exe"))
            discover.assert_called_once()
        self.assertIs(caught.exception, error)
        self.assertEqual(error.returncode, 5)
        self.assertEqual(error.details["routing"]["requested"]["transport"], "auto")
        self.assertEqual(error.details["routing"]["actual"]["transport"], "http")
        self.assertTrue(error.details["routing"]["fallback"])
        self.assertTrue(error.details["routing"]["fallback_reason"])


class RouteContextTests(unittest.TestCase):
    def test_default_route_is_auto(self) -> None:
        self.assertEqual(current_route(), RuntimeRoute())

    def test_nested_context_restores_previous_route(self) -> None:
        outer = RuntimeRoute("http")
        inner = RuntimeRoute("native", "direct", "host")
        with use_route(outer):
            self.assertIs(current_route(), outer)
            with use_route(inner):
                self.assertIs(current_route(), inner)
            self.assertIs(current_route(), outer)
        self.assertEqual(current_route(), RuntimeRoute())

    def test_context_is_restored_after_exception(self) -> None:
        route = RuntimeRoute("native")
        with self.assertRaises(RuntimeError):
            with use_route(route):
                self.assertIs(current_route(), route)
                raise RuntimeError("boom")
        self.assertEqual(current_route(), RuntimeRoute())

    def test_threads_do_not_share_the_route(self) -> None:
        main_route = RuntimeRoute("http")
        worker_route = RuntimeRoute("native", "direct", "host")
        seen: dict[str, RuntimeRoute] = {}
        inside = threading.Event()
        release = threading.Event()

        def worker() -> None:
            seen["initial"] = current_route()
            with use_route(worker_route):
                seen["bound"] = current_route()
                inside.set()
                release.wait(2.0)
            seen["after"] = current_route()

        with use_route(main_route):
            thread = threading.Thread(target=worker)
            thread.start()
            self.assertTrue(inside.wait(2.0))
            self.assertIs(current_route(), main_route)
            release.set()
            thread.join(2.0)
            self.assertFalse(thread.is_alive())
            self.assertIs(current_route(), main_route)

        self.assertEqual(seen["initial"], RuntimeRoute())
        self.assertIs(seen["bound"], worker_route)
        self.assertEqual(seen["after"], RuntimeRoute())

    def test_invalid_context_value_is_a_usage_error(self) -> None:
        with self.assertRaises(UsageError):
            with use_route("native"):  # type: ignore[arg-type]
                pass


class RoutedDiscoveryBaseTests(unittest.TestCase):
    """discover_base route contracts; every probe/socket call is mocked."""

    EXE = Path("isolated/MVPlatform.exe")
    OK = (200, {"compNames": ["组件管理器"]})

    def test_explicit_native_success_records_actual_route(self) -> None:
        health = {"native_online": True}
        with (
            patch.object(hc.nc, "native_health", return_value=health),
            patch.object(hc, "listening_ports_for_exe") as ports,
            patch.object(hc, "post_json") as post,
        ):
            base = hc.discover_base(self.EXE, cfg=object(), route=RuntimeRoute("native"), timeout=0.1)
        self.assertEqual(base, "native://127.0.0.1:18066")
        self.assertEqual(base.evidence["routing"]["actual"], {
            "transport": "native", "execution": "direct", "target": "host",
        })
        self.assertFalse(base.evidence["routing"]["fallback"])
        ports.assert_not_called()
        post.assert_not_called()

    def test_explicit_native_never_falls_back_to_http(self) -> None:
        health = {"native_online": False, "error": {"code": "MVP_TREE_FAILED"}}
        with (
            patch.object(hc.nc, "native_health", return_value=health) as probe,
            patch.object(hc, "listening_ports_for_exe", return_value=[8080]) as ports,
            patch.object(hc, "post_json") as post,
        ):
            with self.assertRaises(RuntimeFailure) as caught:
                hc.discover_base(self.EXE, cfg=object(), route=RuntimeRoute("native"), timeout=0.1)
        probe.assert_called_once()
        ports.assert_not_called()
        post.assert_not_called()
        routing = caught.exception.details["routing"]
        self.assertEqual(routing["requested"]["transport"], "native")
        self.assertIsNone(routing["actual"])
        self.assertFalse(routing["fallback"])

    def test_explicit_native_context_is_used_when_route_is_omitted(self) -> None:
        with (
            patch.object(hc.nc, "native_health", return_value={"native_online": False}),
            patch.object(hc, "post_json") as post,
        ):
            with use_route(RuntimeRoute("native")):
                with self.assertRaises(RuntimeFailure):
                    hc.discover_base(self.EXE, cfg=object(), timeout=0.1)
        post.assert_not_called()

    def test_explicit_http_skips_native_probe(self) -> None:
        with (
            patch.object(hc.nc, "native_health") as probe,
            patch.object(hc, "listening_ports_for_exe", return_value=[8080]),
            patch.object(hc, "post_json", return_value=self.OK),
        ):
            base = hc.discover_base(self.EXE, cfg=object(), route=RuntimeRoute("http"), timeout=0.1)
        probe.assert_not_called()
        self.assertEqual(base, "http://127.0.0.1:8080/mvp/")
        routing = base.evidence["routing"]
        self.assertEqual(routing["actual"]["transport"], "http")
        self.assertFalse(routing["fallback"])
        self.assertIsNone(routing["fallback_reason"])

    def test_auto_fallback_carries_explicit_reason(self) -> None:
        health = {"native_online": False, "error": {"code": "MVP_TREE_FAILED"}}
        with (
            patch.dict(os.environ, {"VCLI_NO_NATIVE": ""}, clear=False),
            patch.object(hc.nc, "native_health", return_value=health),
            patch.object(hc, "listening_ports_for_exe", return_value=[8080]),
            patch.object(hc, "post_json", return_value=self.OK),
        ):
            base = hc.discover_base(self.EXE, cfg=object(), timeout=0.1)
        evidence = base.evidence
        self.assertTrue(evidence["fallback"])
        self.assertEqual(evidence["fallback_reason"], "native_probe_failed")
        self.assertEqual(evidence["requested_transport"], "native")
        self.assertEqual(evidence["actual_transport"], "http")
        routing = evidence["routing"]
        self.assertEqual(routing["requested"]["transport"], "auto")
        self.assertEqual(routing["actual"]["transport"], "http")
        self.assertTrue(routing["fallback"])
        self.assertEqual(routing["fallback_reason"], "native_probe_failed")

    def test_auto_native_success_is_not_a_fallback(self) -> None:
        with (
            patch.dict(os.environ, {"VCLI_NO_NATIVE": ""}, clear=False),
            patch.object(hc.nc, "native_health", return_value={"native_online": True}),
            patch.object(hc, "listening_ports_for_exe") as ports,
            patch.object(hc, "post_json") as post,
        ):
            base = hc.discover_base(self.EXE, cfg=object(), timeout=0.1)
        self.assertEqual(base, "native://127.0.0.1:18066")
        self.assertFalse(base.evidence["routing"]["fallback"])
        self.assertIsNone(base.evidence["routing"]["fallback_reason"])
        # Port enumeration is pre-existing behavior; no HTTP request is made.
        ports.assert_called_once()
        post.assert_not_called()

    def test_sandbox_target_fails_before_any_io(self) -> None:
        for transport in ("auto", "http", "native"):
            with (
                self.subTest(transport=transport),
                patch.object(hc.nc, "native_health") as probe,
                patch.object(hc, "listening_ports_for_exe") as ports,
                patch.object(hc, "post_json") as post,
                patch.object(hc, "normalize_url") as normalize,
            ):
                with self.assertRaises(RuntimeFailure) as caught:
                    hc.discover_base(
                        self.EXE, cfg=object(),
                        route=RuntimeRoute(transport=transport, target="sandbox"),
                    )
            probe.assert_not_called()
            ports.assert_not_called()
            post.assert_not_called()
            normalize.assert_not_called()
            routing = caught.exception.details["routing"]
            self.assertEqual(routing["requested"]["target"], "sandbox")
            self.assertIsNone(routing["actual"])

    def test_execution_dimension_is_evidence_only(self) -> None:
        for execution in ("direct", "daemon"):
            with (
                self.subTest(execution=execution),
                patch.object(hc.nc, "native_health") as probe,
                patch.object(hc, "listening_ports_for_exe", return_value=[8080]),
                patch.object(hc, "post_json", return_value=self.OK),
            ):
                base = hc.discover_base(
                    self.EXE, cfg=object(),
                    route=RuntimeRoute("http", execution=execution, target="host"),
                )
            probe.assert_not_called()
            routing = base.evidence["routing"]
            self.assertEqual(routing["actual"]["execution"], execution)
            self.assertFalse(routing["fallback"])

    def test_explicit_http_rejects_native_url_before_probe(self) -> None:
        with (
            patch.object(hc.nc, "native_health") as probe,
            patch.object(hc.nc, "native_tcp_alive") as tcp,
        ):
            with self.assertRaises(RuntimeFailure) as caught:
                hc.discover_base(
                    self.EXE, cfg=object(), url="native://127.0.0.1:18066",
                    route=RuntimeRoute("http"),
                )
        probe.assert_not_called()
        tcp.assert_not_called()
        self.assertIsNone(caught.exception.details["routing"]["actual"])


class RouteAwareHttpEntryTests(unittest.TestCase):
    def test_post_json_explicit_native_fails_before_network(self) -> None:
        with patch("urllib.request.urlopen") as opener:
            with self.assertRaises(RuntimeFailure) as caught:
                hc.post_json("http://inert/mvp/test", {}, route=RuntimeRoute("native"))
        opener.assert_not_called()
        routing = caught.exception.details["routing"]
        self.assertEqual(routing["requested"]["transport"], "native")
        self.assertIsNone(routing["actual"])

    def test_post_json_uses_context_route(self) -> None:
        with use_route(RuntimeRoute("native")), patch("urllib.request.urlopen") as opener:
            with self.assertRaises(RuntimeFailure):
                hc.post_json("http://inert/mvp/test", {})
        opener.assert_not_called()

    def test_post_json_http_and_auto_still_reach_network_entry(self) -> None:
        response = MagicMock()
        response.read.return_value = b'{"ok": true}'
        response.status = 200
        opened = MagicMock()
        opened.__enter__.return_value = response
        for route in (RuntimeRoute("http"), RuntimeRoute()):
            with (
                self.subTest(route=route),
                patch("urllib.request.urlopen", return_value=opened) as opener,
            ):
                status, data = hc.post_json("http://inert/mvp/test", {"a": 1}, route=route)
            self.assertEqual(status, 200)
            self.assertEqual(data, {"ok": True})
            opener.assert_called_once()


class NativeClientRouteTests(unittest.TestCase):
    def test_run_bridge_explicit_http_fails_before_process_work(self) -> None:
        from vision_cli import native_client as nc

        with (
            patch.object(nc, "find_native_bridge") as find,
            patch.object(nc, "RuntimeConfig") as cfg_cls,
        ):
            with self.assertRaises(RuntimeFailure) as caught:
                nc.run_bridge(None, ["tree"], route=RuntimeRoute("http"))
        find.assert_not_called()
        cfg_cls.load.assert_not_called()
        self.assertEqual(caught.exception.details["routing"]["requested"]["transport"], "http")
        self.assertFalse(caught.exception.details["fallback"])

    def test_native_health_explicit_http_skips_tcp_probe(self) -> None:
        from vision_cli import native_client as nc

        with (
            patch.object(nc, "native_tcp_alive") as tcp,
            patch.object(nc, "find_native_bridge") as find,
            patch.object(nc, "RuntimeConfig") as cfg_cls,
        ):
            with self.assertRaises(RuntimeFailure):
                nc.native_health(None, route=RuntimeRoute("http"))
        tcp.assert_not_called()
        find.assert_not_called()
        cfg_cls.load.assert_not_called()


if __name__ == "__main__":
    unittest.main()
