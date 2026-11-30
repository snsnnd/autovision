"""Slim progressive-disclosure MCP server (only 2 read-only tools: vcli_skill & vcli_read)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Mapping

from .gate import ExecutionPolicy
from .gateway import ToolGateway

TOOLS: list[dict[str, Any]] = [
    {
        "name": "vcli_skill",
        "description": (
            "Progressive-disclosure skill and dynamic capability loader. "
            "Use action='list' for Level-1 CLI overview, action='show' with topic "
            "(algorithms|project-build|host-runtime|acceptance-optimize) for Level-2 details, "
            "or action='context' (with optional project) for live machine/project capabilities."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["list", "show", "context"]},
                "topic": {"type": "string"},
                "project": {"type": "string"},
            },
            "required": ["action"],
            "additionalProperties": False,
        },
    },
    {
        "name": "vcli_read",
        "description": (
            "Execute any read-only python -m vision_cli command using an argv array (without 'vcli' prefix), "
            "enforced by ExecutionPolicy.read_only. Examples: "
            "['algo','list','--category','locate'], ['algo','info','颜色统计工具'], "
            "['project','info','cli_gray_round2_20261127'], ['comp','info','proj','comp'], "
            "['route','list','proj'], ['project','diff','a','b']."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "argv": {
                    "type": "array",
                    "items": {"type": "string"},
                    "minItems": 1,
                    "maxItems": 20,
                }
            },
            "required": ["argv"],
            "additionalProperties": False,
        },
    },
]


def _call_to_argv(name: str, args: Mapping[str, Any]) -> list[str]:
    if name == "vcli_skill":
        action = str(args.get("action", "list"))
        if action == "list":
            return ["skill", "list"]
        if action == "show":
            topic = args.get("topic")
            if not topic:
                raise ValueError("action='show' requires topic")
            return ["skill", "show", str(topic)]
        if action == "context":
            argv = ["skill", "context"]
            if args.get("project"):
                argv.extend(["--project", str(args["project"])])
            return argv
        raise ValueError(f"unsupported vcli_skill action: {action}")
    if name == "vcli_read":
        raw_argv = args.get("argv")
        if not isinstance(raw_argv, list) or not raw_argv or any(not isinstance(x, str) or not x for x in raw_argv):
            raise ValueError("argv must be a non-empty list of strings")
        return list(raw_argv)
    raise ValueError(f"unknown MCP tool: {name}")


class VisionMcpServer:
    """Handle MCP JSON-RPC 2.0 requests using a strict read-only ToolGateway."""

    def __init__(self, gateway: ToolGateway) -> None:
        self.gateway = gateway

    def handle_request(self, req: Mapping[str, Any]) -> dict[str, Any] | None:
        req_id = req.get("id")
        method = req.get("method")
        params = req.get("params") or {}

        if method == "notifications/initialized" or req_id is None:
            return None
        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "vision-harness", "version": "0.2.0"},
                },
            }
        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}
        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}
        if method == "tools/call":
            tool_name = str(params.get("name", ""))
            tool_args = params.get("arguments") or {}
            try:
                argv = _call_to_argv(tool_name, tool_args)
                res = self.gateway.invoke(argv)
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False)}],
                        "isError": not res.get("allowed", False),
                    },
                }
            except Exception as exc:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": f"tool error: {exc}"}],
                        "isError": True,
                    },
                }
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }


def serve_stdio(server: VisionMcpServer) -> int:
    for line in sys.stdin:
        raw = line.strip()
        if not raw:
            continue
        try:
            req = json.loads(raw)
        except ValueError as exc:
            resp = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(exc)}}
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
            continue
        reply = server.handle_request(req)
        if reply is not None:
            sys.stdout.write(json.dumps(reply, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only VisionHarness progressive MCP stdio server")
    parser.add_argument("--harness-root", default=str(Path(__file__).resolve().parents[1]))
    parser.add_argument("--bin-dir")
    parser.add_argument("--project-dir")
    parser.add_argument("--state-dir")
    parser.add_argument("--allowed-project", action="append", default=[])
    args = parser.parse_args(argv)

    gateway = ToolGateway.for_policy(
        args.harness_root,
        ExecutionPolicy.read_only(allowed_projects=tuple(args.allowed_project)),
        bin_dir=args.bin_dir,
        project_dir=args.project_dir,
        state_dir=args.state_dir,
    )
    return serve_stdio(VisionMcpServer(gateway))


if __name__ == "__main__":
    raise SystemExit(main())
