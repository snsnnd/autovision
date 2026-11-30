"""Unified spec-driven Harness for planning, building, advisory verification, monitoring, and sharing."""

from .acceptance import (
    AcceptanceSpec,
    SampleCase,
    SampleEvalSummary,
    SampleEvaluator,
    TunableParamSpec,
    build_advisory_report,
)
from .agents import (
    AgentAdapter,
    AgentRegistry,
    AgentResponse,
    ClaudeCodeAgent,
    OpenCodeAgent,
    PiAgent,
    inspect_agents,
    resolve_pi_bundle,
    save_agent_configs,
)
from .blueprint import BlueprintEdge, BlueprintNode, BlueprintTool, ProjectBlueprint, ProjectBuilder
from .compare import compare_projects
from .deployer import ProjectDeployer
from .evidence import EvidencePackageWriter
from .executor import CliExecutor, ExecutionResult, ExecutionStatus
from .gate import ExecutionPolicy, PolicyViolation
from .gateway import ToolGateway
from .guard import RecoveryAnchor, WriteGuard
from .loop import IterationRecord, LoopResult, VisionHarnessLoop
from .observability import analyze_project_observability, write_monitoring_files
from .observer import HarnessObserver
from .optimizer import OptimizationResult, ParameterOptimizer, TrialRecord
from .pipeline import (
    DEFAULT_ANALYZE_SYSTEM_PROMPT,
    DEFAULT_BLUEPRINT_PROMPT,
    DEFAULT_OPTIMIZER_PROMPT,
    DEFAULT_PIPELINE_STAGES,
    DEFAULT_PI_APPEND_PROMPT,
    DEFAULT_REPAIR_PROMPT,
    PROMPT_DEFINITIONS,
    format_prompt_template,
    load_harness_prompts,
    load_pipeline_config,
    prompt_catalog,
    save_harness_prompts,
    save_pipeline_config,
)
from .server import HarnessWebServer, RunManager, RunSession
from .share import build_project_brief_markdown, export_project_share_bundle, import_shared_project
from .state import Observation, StateContext, TruthValue
from .telemetry import check_public_internet, collect_and_push_telemetry
from .workspace import (
    analyze_workspace_with_agent,
    collect_project_images,
    detect_hot_reload,
    fast_project_summary,
    load_telemetry_settings,
    load_workspace,
    save_baseline,
    save_telemetry_settings,
    save_workspace,
)
from .verifiers import (
    BusinessOracle,
    HostVerifier,
    PixelAuditVerifier,
    ProjectVerifier,
    SnapshotVerifier,
    VerifyOutcome,
)

__all__ = [
    "AcceptanceSpec",
    "AgentAdapter",
    "AgentRegistry",
    "AgentResponse",
    "BlueprintEdge",
    "BlueprintNode",
    "BlueprintTool",
    "BusinessOracle",
    "ClaudeCodeAgent",
    "CliExecutor",
    "EvidencePackageWriter",
    "ExecutionPolicy",
    "ExecutionResult",
    "ExecutionStatus",
    "HarnessObserver",
    "HarnessWebServer",
    "HostVerifier",
    "IterationRecord",
    "LoopResult",
    "Observation",
    "OpenCodeAgent",
    "OptimizationResult",
    "ParameterOptimizer",
    "PiAgent",
    "PixelAuditVerifier",
    "PolicyViolation",
    "ProjectBlueprint",
    "ProjectBuilder",
    "ProjectDeployer",
    "ProjectVerifier",
    "RecoveryAnchor",
    "RunManager",
    "RunSession",
    "SampleCase",
    "SampleEvalSummary",
    "SampleEvaluator",
    "SnapshotVerifier",
    "StateContext",
    "ToolGateway",
    "TrialRecord",
    "TruthValue",
    "TunableParamSpec",
    "VerifyOutcome",
    "VisionHarnessLoop",
    "WriteGuard",
    "analyze_project_observability",
    "build_advisory_report",
    "build_project_brief_markdown",
    "compare_projects",
    "export_project_share_bundle",
    "import_shared_project",
    "write_monitoring_files",
]