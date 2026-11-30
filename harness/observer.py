"""Fresh, non-caching observers built on CliExecutor."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .executor import CliExecutor, ExecutionResult
from .state import Observation, StateContext


@dataclass
class HarnessObserver:
    """Query live host, project, or runtime attributes without caching truth."""

    executor: CliExecutor

    def observe_host(self, *, project: str | None = None, target: str = "mvp") -> tuple[StateContext, list[ExecutionResult]]:
        results: list[ExecutionResult] = []
        obs: dict[str, Observation] = {}

        st = self.executor.run(["host", "status", "--target", target])
        results.append(st)
        if st.ok:
            obs["host.running"] = Observation("host.running", bool(st.data.get("running")), "host.status")
            obs["host.pids"] = Observation("host.pids", st.data.get("pids", []), "host.status")
        else:
            obs["host.running"] = Observation("host.running", None, "host.status", details={"error": st.error})

        verify_args = ["host", "verify", "--target", target]
        if project:
            verify_args.extend(["--project", project])
        hv = self.executor.run(verify_args)
        results.append(hv)
        if hv.data:
            checks = {c.get("name"): c for c in hv.data.get("checks", []) if isinstance(c, dict)}
            obs["host.identity_verified"] = Observation(
                "host.identity_verified",
                bool(checks.get("project_identity", {}).get("ok")) and bool(checks.get("process", {}).get("ok")),
                "host.verify",
                details={"project": hv.data.get("project"), "state": hv.data.get("state")},
            )
            obs["webapi.online"] = Observation("webapi.online", bool(checks.get("webapi", {}).get("ok")), "host.verify")
            obs["component_tree.present"] = Observation(
                "component_tree.present",
                bool(hv.data.get("components")),
                "host.verify",
                details={"count": len(hv.data.get("components") or [])},
            )
        else:
            for key in ("host.identity_verified", "webapi.online", "component_tree.present"):
                obs[key] = Observation(key, None, "host.verify", details={"error": hv.error})
        return StateContext(obs), results

    def observe_attribute(self, qualified_attr: str) -> tuple[StateContext, list[ExecutionResult]]:
        if "." not in qualified_attr:
            raise ValueError(f"attribute must be component.attr: {qualified_attr}")
        comp, attr = qualified_attr.split(".", 1)
        results: list[ExecutionResult] = []
        obs: dict[str, Observation] = {}

        info_res = self.executor.run(["attr", "info", comp])
        results.append(info_res)
        if info_res.ok:
            rows = {r["name"]: r for r in info_res.data.get("attributes", []) if isinstance(r, dict) and "name" in r}
            meta = rows.get(attr)
            obs[f"attr.{qualified_attr}.exists"] = Observation(f"attr.{qualified_attr}.exists", meta is not None, "attr.info")
            if meta is not None:
                obs[f"attr.{qualified_attr}.type"] = Observation(f"attr.{qualified_attr}.type", meta.get("type"), "attr.info")
                obs[f"attr.{qualified_attr}.range"] = Observation(f"attr.{qualified_attr}.range", meta.get("range"), "attr.info")
        else:
            obs[f"attr.{qualified_attr}.exists"] = Observation(f"attr.{qualified_attr}.exists", None, "attr.info", details={"error": info_res.error})

        get_res = self.executor.run(["attr", "get", qualified_attr])
        results.append(get_res)
        if get_res.ok and qualified_attr in (get_res.data.get("values") or {}):
            val = get_res.data["values"][qualified_attr]
            obs[f"attr.{qualified_attr}.value"] = Observation(f"attr.{qualified_attr}.value", val, "attr.get")
        else:
            obs[f"attr.{qualified_attr}.value"] = Observation(f"attr.{qualified_attr}.value", None, "attr.get", details={"error": get_res.error})
        return StateContext(obs), results
