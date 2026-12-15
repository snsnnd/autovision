"""Lightweight command-spec constants used by the CLI parser.

Importing this module must not pull in catalog scanning, daemon, host or any
other heavy domain.  The tuples are kept in sync with their owners by tests.
"""

from __future__ import annotations

from .command_registry import (
    get_command_spec,
    list_capabilities,
    list_command_specs,
    validate_parser_registry,
)

CATEGORIES: tuple[str, ...] = (
    "camera",
    "detector",
    "preprocess",
    "locate",
    "measure",
    "inspect",
    "script",
    "flow",
    "comm",
)

VALID_TASKS: tuple[str, ...] = ("build", "script", "tune", "collect", "debug", "field")
