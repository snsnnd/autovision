"""Workspace command metadata, also used to generate the published CLI index.

This registry covers the independently registered Workspace domain only. Legacy
commands continue to be registered in cli.py.
"""

WORKSPACE_CATEGORIES = ("project", "dependencies", "machine_config", "evidence", "unknown")
DEFAULT_CATEGORIES = ("project", "dependencies", "machine_config")

WORKSPACE_COMMANDS = (
    {"action": "plan", "operation": "workspace.plan", "read_only": True, "supports_apply": False},
    {"action": "create", "operation": "workspace.create", "read_only": False, "supports_apply": True},
    {"action": "verify", "operation": "workspace.verify", "read_only": True, "supports_apply": False},
    {"action": "status", "operation": "workspace.status", "read_only": True, "supports_apply": False},
)


def workspace_index() -> dict:
    """Deterministic JSON-serializable index; tested against parser and docs."""
    return {"schema_version": 1, "domain": "workspace", "commands": list(WORKSPACE_COMMANDS),
            "categories": list(WORKSPACE_CATEGORIES), "default_categories": list(DEFAULT_CATEGORIES)}


def validate_workspace_parser(parsers: dict) -> None:
    """Fail fast on operation/apply drift instead of silently publishing it."""
    if set(parsers) != {item["action"] for item in WORKSPACE_COMMANDS}:
        raise ValueError("Workspace registry/parser action mismatch")
    for item in WORKSPACE_COMMANDS:
        parser = parsers[item["action"]]
        has_apply = "--apply" in parser._option_string_actions
        if parser.get_default("op") != item["operation"] or has_apply != item["supports_apply"]:
            raise ValueError(f"Workspace registry/parser mismatch: {item['action']}")
        source_command = item["action"] in {"plan", "create"}
        if any((flag in parser._option_string_actions) != source_command
               for flag in ("--source", "--inventory", "--category")):
            raise ValueError(f"Workspace source option mismatch: {item['action']}")
        if source_command and tuple(parser._option_string_actions["--category"].choices) != WORKSPACE_CATEGORIES:
            raise ValueError("Workspace category registry/parser mismatch")
