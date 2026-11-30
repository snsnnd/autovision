"""Declarative ProjectBlueprint compiler, auto-layout, and build-to-verify runner."""

from __future__ import annotations

import json
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence

from vision_cli import catalog
from vision_cli.config import RuntimeConfig
from vision_cli import xml_store as xs

from .evidence import EvidencePackageWriter
from .executor import CliExecutor
from .gate import ExecutionPolicy
from .layout import compute_canvas_layout, route_orthogonal_wires
from .verifiers import (
    BusinessOracle,
    HostVerifier,
    PixelAuditVerifier,
    ProjectVerifier,
    SnapshotVerifier,
    VerifyOutcome,
)


@dataclass(frozen=True)
class BlueprintTool:
    type: str
    alias: str | None = None
    from_project: str | None = None
    from_instance: str | None = None
    props: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class BlueprintNode:
    alias: str
    type: str
    from_project: str | None = None
    from_instance: str | None = None
    rect: str | None = None
    canvas: bool | None = None
    props: Mapping[str, Any] = field(default_factory=dict)
    links: Mapping[str, str] = field(default_factory=dict)
    tools: tuple[BlueprintTool, ...] = ()


@dataclass(frozen=True)
class BlueprintEdge:
    source: str  # "alias:slot" or "exact_name:slot"
    target: str  # "alias:slot" or "exact_name:slot"
    slot_type: str = "1"
    create: bool = True
    points: str | None = None


@dataclass(frozen=True)
class ProjectBlueprint:
    project: str
    default_from_project: str | None = None
    ensure_webapi: bool = True
    webapi_port: int = 8090
    overwrite: bool = False
    nodes: tuple[BlueprintNode, ...] = ()
    edges: tuple[BlueprintEdge, ...] = ()
    runtime_checks: Mapping[str, Any] = field(default_factory=dict)

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> "ProjectBlueprint":
        nodes = []
        for n in raw.get("nodes", []):
            tools = tuple(
                BlueprintTool(
                    type=t["type"],
                    alias=t.get("alias"),
                    from_project=t.get("from_project"),
                    from_instance=t.get("from_instance"),
                    props=dict(t.get("props") or {}),
                )
                for t in n.get("tools", [])
            )
            nodes.append(
                BlueprintNode(
                    alias=n["alias"],
                    type=n["type"],
                    from_project=n.get("from_project"),
                    from_instance=n.get("from_instance"),
                    rect=n.get("rect"),
                    canvas=n.get("canvas"),
                    props=dict(n.get("props") or {}),
                    links=dict(n.get("links") or {}),
                    tools=tools,
                )
            )
        edges = tuple(
            BlueprintEdge(
                source=e["source"],
                target=e["target"],
                slot_type=str(e.get("slot_type", "1")),
                create=bool(e.get("create", True)),
                points=e.get("points"),
            )
            for e in raw.get("edges", [])
        )
        return cls(
            project=raw["project"],
            default_from_project=raw.get("default_from_project"),
            ensure_webapi=bool(raw.get("ensure_webapi", True)),
            webapi_port=int(raw.get("webapi_port", 8090)),
            overwrite=bool(raw.get("overwrite", False)),
            nodes=tuple(nodes),
            edges=edges,
            runtime_checks=dict(raw.get("runtime_checks") or {}),
        )


@dataclass
class BuildOutcome:
    ok: bool
    project: str
    applied: bool
    instance_map: dict[str, str]
    static_verify: VerifyOutcome | None
    runtime_verify: dict[str, Any] | None
    evidence_dir: Path | None
    error: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "project": self.project,
            "applied": self.applied,
            "instance_map": dict(self.instance_map),
            "static_verify": self.static_verify.as_dict() if self.static_verify else None,
            "runtime_verify": self.runtime_verify,
            "evidence_dir": str(self.evidence_dir) if self.evidence_dir else None,
            "error": self.error,
        }


class ProjectBuilder:
    """Compile a declarative ProjectBlueprint, apply via CLI, and verify statically/live."""

    def __init__(
        self,
        harness_root: str | Path,
        *,
        policy: ExecutionPolicy | None = None,
        bin_dir: str | Path | None = None,
        project_dir: str | Path | None = None,
        state_dir: str | Path | None = None,
    ) -> None:
        self.cfg = RuntimeConfig.load(bin_dir=bin_dir, project_dir=project_dir, state_dir=state_dir)
        self.harness_root = Path(harness_root).resolve()
        self.policy = policy
        self.executor = CliExecutor(
            self.harness_root,
            policy=policy,
            bin_dir=self.cfg.bin_dir,
            project_dir=self.cfg.project_dir,
            state_dir=self.cfg.state_dir,
        )

    def compile_plan(self, blueprint: ProjectBlueprint) -> tuple[dict[str, Any], dict[str, str]]:
        """Resolve templates, allocate unique IDs, compute DAG layout, and emit a sync plan."""
        target_path = self.cfg.resolve_project_file(blueprint.project)
        if target_path.exists() and not blueprint.overwrite:
            raise FileExistsError(f"目标工程已存在且 overwrite=False: {target_path}")

        cat = catalog.scan_catalog(self.cfg)
        used_ids: set[int] = set()
        alias_to_name: dict[str, str] = {}
        node_sources: dict[str, str] = {}

        def alloc_name(comp_type: str, alias: str) -> str:
            idx = 1
            while idx in used_ids:
                idx += 1
            used_ids.add(idx)
            name = f"{comp_type}-{idx}"
            alias_to_name[alias] = name
            return name

        # Reserve ID for WebApi if needed
        if blueprint.ensure_webapi:
            alloc_name("WebApi服务", "__webapi__")

        for node in blueprint.nodes:
            alloc_name(node.type, node.alias)
            src_proj = node.from_project or blueprint.default_from_project
            if not src_proj:
                templates = cat.get(node.type, {}).get("templates") or []
                if not templates:
                    raise ValueError(f"找不到组件类型 {node.type} 的模板工程")
                src_proj = sorted(t["project"] for t in templates)[0]
            node_sources[node.alias] = src_proj
            for t_idx, tool in enumerate(node.tools):
                t_alias = tool.alias or f"{node.alias}.tool{t_idx}"
                alloc_name(tool.type, t_alias)

        # Compute auto-layout for canvas nodes (and any wired nodes needing auto wire points)
        wired_aliases = {e.source.split(":", 1)[0] for e in blueprint.edges if not e.points} | {
            e.target.split(":", 1)[0] for e in blueprint.edges if not e.points
        }
        layout_aliases = [n.alias for n in blueprint.nodes if n.canvas is not False or n.alias in wired_aliases]
        dag_edges: list[tuple[str, str]] = []
        wire_tuples: list[tuple[str, str, str, str]] = []
        for edge in blueprint.edges:
            sa, ss = edge.source.split(":", 1)
            da, ds = edge.target.split(":", 1)
            dag_edges.append((sa, da))
            if not edge.points:
                wire_tuples.append((sa, ss, da, ds))

        explicit_rects = {n.alias: n.rect for n in blueprint.nodes if n.rect}
        boxes = compute_canvas_layout(layout_aliases, dag_edges, explicit_rects=explicit_rects)
        auto_wires = route_orthogonal_wires(boxes, wire_tuples) if wire_tuples else []

        # Find a line-factory donor project
        line_from_project = blueprint.default_from_project
        if not line_from_project:
            for p in sorted(self.cfg.project_dir.glob("*.xml")):
                try:
                    if '<Component name="槽位连接线"' in xs.read_text(p):
                        line_from_project = p.stem
                        break
                except Exception:
                    continue

        components_plan = []
        tools_plan = []
        links_plan = []
        for node in blueprint.nodes:
            inst_name = alias_to_name[node.alias]
            rect = boxes[node.alias].rect_str() if node.alias in boxes else node.rect
            components_plan.append({
                "type": node.type,
                "as": inst_name,
                "from_project": node_sources[node.alias],
                "from_instance": node.from_instance,
                "canvas": node.canvas,
                "rect": rect,
                "props": dict(node.props),
            })
            for prop_name, link_src in node.links.items():
                src_comp, src_prop = link_src.split(".", 1)
                resolved_src = alias_to_name.get(src_comp, src_comp)
                links_plan.append({"component": inst_name, "property": prop_name, "source": f"{resolved_src}.{src_prop}"})

            for t_idx, tool in enumerate(node.tools):
                t_alias = tool.alias or f"{node.alias}.tool{t_idx}"
                t_src_proj = tool.from_project or node_sources[node.alias]
                tools_plan.append({
                    "detector": inst_name,
                    "type": tool.type,
                    "as": alias_to_name[t_alias],
                    "from_project": t_src_proj,
                    "from_instance": tool.from_instance,
                    "props": dict(tool.props),
                })

        # Group edges by source_slot and auto-expand synthesizer slots like 检测结果接收槽位1..N
        slots_plan: list[dict[str, Any]] = []
        added_slots: set[tuple[str, str]] = set()
        node_types = {n.alias: n.type for n in blueprint.nodes}
        for edge in blueprint.edges:
            da, ds = edge.target.split(":", 1)
            if node_types.get(da) == "检测结果综合" and ds.startswith("检测结果接收槽位") and ds != "检测结果接收槽位0":
                inst = alias_to_name.get(da, da)
                if (inst, ds) not in added_slots:
                    added_slots.add((inst, ds))
                    slots_plan.append({"component": inst, "from_slot": "检测结果接收槽位0", "as": ds})

        grouped_routes: dict[tuple[str, str, bool], list[tuple[str, str]]] = {}
        auto_iter = iter(auto_wires)
        for edge in blueprint.edges:
            sa, ss = edge.source.split(":", 1)
            da, ds = edge.target.split(":", 1)
            src_ep = f"{alias_to_name.get(sa, sa)}:{ss}"
            dst_ep = f"{alias_to_name.get(da, da)}:{ds}"
            pts = edge.points if edge.points is not None else next(auto_iter)
            grouped_routes.setdefault((src_ep, edge.slot_type, edge.create), []).append((dst_ep, pts))

        routes_plan = [
            {
                "source": src_ep,
                "targets": [t for t, _ in items],
                "create": create_flag,
                "line": True,
                "slot_type": slot_type,
                "points": [p for _, p in items],
                "from_project": line_from_project,
            }
            for (src_ep, slot_type, create_flag), items in grouped_routes.items()
        ]

        plan = {
            "create_blank": True,
            "ensure_webapi": blueprint.ensure_webapi,
            "webapi_port": blueprint.webapi_port,
            "components": components_plan,
            "slots": slots_plan,
            "tools": tools_plan,
            "links": links_plan,
            "routes": routes_plan,
        }
        return plan, alias_to_name

    def build(
        self,
        blueprint: ProjectBlueprint,
        *,
        apply: bool = False,
        evidence_dir: str | Path | None = None,
    ) -> BuildOutcome:
        target_path = self.cfg.resolve_project_file(blueprint.project)
        plan, alias_map = self.compile_plan(blueprint)

        if apply and target_path.exists() and blueprint.overwrite:
            xs.assert_no_holders()
            xs.backup_file(target_path, self.cfg.backup_dir, f"overwrite_{target_path.stem}")
            target_path.unlink()

        with tempfile.NamedTemporaryFile("w", suffix=".json", encoding="utf-8", delete=False) as tmp:
            json.dump(plan, tmp, ensure_ascii=False, indent=2)
            plan_path = Path(tmp.name)

        try:
            args = ["project", "sync", blueprint.project, "--plan", str(plan_path)]
            if apply:
                args.append("--apply")
            sync_res = self.executor.run(args)
        finally:
            plan_path.unlink(missing_ok=True)

        if not sync_res.ok:
            outcome = BuildOutcome(
                ok=False,
                project=blueprint.project,
                applied=False,
                instance_map=alias_map,
                static_verify=None,
                runtime_verify=None,
                evidence_dir=None,
                error=sync_res.error or "project sync failed",
            )
            return self._maybe_package(blueprint, plan, outcome, evidence_dir)

        static_verify = None
        if apply:
            static_verify = ProjectVerifier(self.executor).verify(blueprint.project)
            if not static_verify.passed:
                outcome = BuildOutcome(
                    ok=False,
                    project=blueprint.project,
                    applied=True,
                    instance_map=alias_map,
                    static_verify=static_verify,
                    runtime_verify=None,
                    evidence_dir=None,
                    error=static_verify.summary,
                )
                return self._maybe_package(blueprint, plan, outcome, evidence_dir)

        runtime_verify: dict[str, Any] | None = None
        rt_cfg = blueprint.runtime_checks
        artifacts: list[Path] = []
        if apply and rt_cfg.get("start_host"):
            runtime_verify, artifacts = self._run_live_checks(blueprint, alias_map, rt_cfg)
            if not runtime_verify.get("ok"):
                outcome = BuildOutcome(
                    ok=False,
                    project=blueprint.project,
                    applied=True,
                    instance_map=alias_map,
                    static_verify=static_verify,
                    runtime_verify=runtime_verify,
                    evidence_dir=None,
                    error=runtime_verify.get("error") or "live verification failed",
                )
                return self._maybe_package(blueprint, plan, outcome, evidence_dir, artifacts=artifacts)

        outcome = BuildOutcome(
            ok=True,
            project=blueprint.project,
            applied=apply,
            instance_map=alias_map,
            static_verify=static_verify,
            runtime_verify=runtime_verify,
            evidence_dir=None,
        )
        return self._maybe_package(blueprint, plan, outcome, evidence_dir, artifacts=artifacts)

    def _run_live_checks(
        self,
        blueprint: ProjectBlueprint,
        alias_map: Mapping[str, str],
        rt_cfg: Mapping[str, Any],
    ) -> tuple[dict[str, Any], list[Path]]:
        window_mode = str(rt_cfg.get("window_mode", "minimized"))
        run_flag = bool(rt_cfg.get("run", True))
        start_res = self.executor.run(
            ["host", "start", "--project", blueprint.project, "--window", window_mode, *(["--run"] if run_flag else [])],
            timeout_s=90.0,
            background_possible=True,
        )
        if not start_res.ok:
            return {"ok": False, "start": start_res.as_dict(), "error": start_res.error}, []

        artifacts: list[Path] = []
        try:
            hv = HostVerifier(self.executor).verify(blueprint.project)
            if not hv.passed:
                return {"ok": False, "host_verify": hv.as_dict(), "error": hv.summary}, []

            snap_results = []
            for idx, snap_spec in enumerate(rt_cfg.get("snapshots", [])):
                raw_comp = snap_spec["component"]
                comp = alias_map.get(raw_comp, raw_comp)
                raw_sync = snap_spec.get("sync_component")
                sync_comp = alias_map.get(raw_sync, raw_sync) if raw_sync else None
                out_path = self.cfg.state_dir / "snaps" / f"{blueprint.project}_build_{idx}.jpg"
                sv = SnapshotVerifier(self.executor).capture(
                    comp,
                    attrs=tuple(snap_spec.get("attrs", ())),
                    image=snap_spec.get("image"),
                    out=out_path,
                    wait=float(snap_spec.get("wait", 1.5)),
                    sync_component=sync_comp,
                    expected_attrs=snap_spec.get("expected_attrs"),
                )
                entry: dict[str, Any] = {"snapshot": sv.as_dict()}
                if not sv.passed:
                    entry["ok"] = False
                    snap_results.append(entry)
                    return {"ok": False, "host_verify": hv.as_dict(), "snapshots": snap_results, "error": sv.summary}, artifacts

                img_meta = sv.data.get("image")
                if isinstance(img_meta, Mapping) and img_meta.get("path"):
                    artifacts.append(Path(img_meta["path"]))
                    px = PixelAuditVerifier.audit(img_meta, snap_spec.get("pixel_expectations"))
                    entry["pixel_audit"] = px.as_dict()
                    if not px.passed:
                        entry["ok"] = False
                        snap_results.append(entry)
                        return {"ok": False, "host_verify": hv.as_dict(), "snapshots": snap_results, "error": px.summary}, artifacts

                if snap_spec.get("business_oracle"):
                    bo = BusinessOracle.evaluate(sv.data.get("attrs") or {}, snap_spec["business_oracle"])
                    entry["business_oracle"] = bo.as_dict()
                    if not bo.passed:
                        entry["ok"] = False
                        snap_results.append(entry)
                        return {"ok": False, "host_verify": hv.as_dict(), "snapshots": snap_results, "error": bo.summary}, artifacts

                entry["ok"] = True
                snap_results.append(entry)

            return {"ok": True, "host_verify": hv.as_dict(), "snapshots": snap_results}, artifacts
        finally:
            self.executor.run(["host", "stop", "--discard"], timeout_s=20.0)

    def _maybe_package(
        self,
        blueprint: ProjectBlueprint,
        plan: Mapping[str, Any],
        outcome: BuildOutcome,
        evidence_dir: str | Path | None,
        *,
        artifacts: Sequence[Path] = (),
    ) -> BuildOutcome:
        if evidence_dir is None:
            return outcome
        pkg = EvidencePackageWriter().write(
            evidence_dir,
            outcome.as_dict(),
            artifacts=artifacts,
            extra={"blueprint": blueprint.__dict__, "compiled_plan": plan},
        )
        outcome.evidence_dir = pkg
        return outcome
