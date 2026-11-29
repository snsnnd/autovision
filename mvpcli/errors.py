"""Typed failures used to preserve VisionCLI's documented exit codes."""


class RuntimeFailure(Exception):
    """A host, HTTP, process, or external-runtime failure (exit code 5)."""
