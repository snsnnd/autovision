"""Generate command indexes from the static command registry.

The registry is pure declaration metadata: this script never builds the CLI
parser and never imports domain modules, so it stays lightweight and safe to
run in docs/CI contexts. The same registry data renders both the CLI reference
and the agent-facing Skill topic. By default it only prints; pass ``--write``
to update the generated files, optionally narrowed with ``--target``.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from vision_cli import command_registry  # noqa: E402  (path bootstrap above)

DEFAULT_OUTPUT = ROOT / "docs" / "cli" / "commands.generated.md"
DEFAULT_SKILL_OUTPUT = ROOT / "skills" / "vcli" / "topics" / "commands.md"
AUTO_HEADER = "自动生成，请勿手工编辑"


def _cli_header() -> str:
    return (
        "# Vision CLI 命令索引（自动生成）\n"
        "\n"
        f"> 由 `vision_cli/command_registry.py` 的 `COMMAND_REGISTRY` {AUTO_HEADER}。\n"
        "> 重新生成：`python scripts/generate_command_index.py --write --target all`\n"
        "\n"
    )


def _skill_header() -> str:
    count = len(command_registry.COMMAND_REGISTRY)
    return (
        "# Vision CLI Skill 命令索引（自动生成）\n"
        "\n"
        f"> 由 `vision_cli/command_registry.py` 的 `COMMAND_REGISTRY` {AUTO_HEADER}。\n"
        "> 重新生成：`python scripts/generate_command_index.py --write --target all`\n"
        f"> 共 {count} 个 operation；这里只保留 Command/Operation/Effect/Summary，"
        "完整 capability 请用 `python -m vision_cli skill list --commands --json` 按需过滤。\n"
        "\n"
    )


def _escape_cell(value: str) -> str:
    return value.replace("|", r"\|").replace("\n", " ").strip()


def render_cli_document() -> str:
    """Return the deterministic generated CLI Markdown for the whole registry."""
    return _cli_header() + command_registry.command_index()


def render_skill_document() -> str:
    """Return the deterministic generated Skill topic (summary only, no capability JSON)."""
    lines = [
        "| Command | Operation | Effect | Summary |",
        "|---|---|---|---|",
    ]
    for spec in command_registry.list_command_specs():
        lines.append(
            f"| `{' '.join(spec.command)}` | `{spec.operation}` | "
            f"`{spec.effect_tier}` | {_escape_cell(spec.summary)} |"
        )
    return _skill_header() + "\n".join(lines) + "\n"


def render_document() -> str:
    """Backward-compatible alias for the CLI document."""
    return render_cli_document()


_RENDERERS = {
    "cli": (render_cli_document, DEFAULT_OUTPUT),
    "skill": (render_skill_document, DEFAULT_SKILL_OUTPUT),
}


def _selected_targets(target: str) -> tuple[str, ...]:
    return ("cli", "skill") if target == "all" else (target,)


def _resolve_output(path: Path) -> Path:
    return path if path.is_absolute() else ROOT / path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="从静态 command registry 生成命令索引（默认只打印，不写盘）。"
    )
    parser.add_argument(
        "--write", action="store_true",
        help="写入生成文件（默认只打印）",
    )
    parser.add_argument(
        "--target", choices=("cli", "skill", "all"), default="all",
        help="生成目标：CLI 文档、Skill topic 或两者（默认 all）",
    )
    parser.add_argument(
        "--output", type=Path, default=DEFAULT_OUTPUT,
        help="CLI 生成文件路径（仅与 --write 联用）",
    )
    parser.add_argument(
        "--skill-output", type=Path, default=DEFAULT_SKILL_OUTPUT,
        help="Skill topic 生成文件路径（仅与 --write 联用）",
    )
    args = parser.parse_args(argv)

    # Piped output is consumed as UTF-8 (tests/CI); keep a real terminal's locale.
    if not sys.stdout.isatty() and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    outputs = {"cli": args.output, "skill": args.skill_output}
    if args.write:
        for name in _selected_targets(args.target):
            render, _default = _RENDERERS[name]
            output = _resolve_output(outputs[name])
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text(render(), encoding="utf-8", newline="\n")
            sys.stdout.write(f"wrote {output}\n")
    else:
        for name in _selected_targets(args.target):
            render, _default = _RENDERERS[name]
            sys.stdout.write(render())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
