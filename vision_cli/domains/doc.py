"""Level-3 local documentation & CHM help search/page extraction (rule-cleaned, zero LLM summary)."""

from __future__ import annotations

import html
import re
from pathlib import Path
from typing import Any

from ..config import RuntimeConfig
from ..envelope import CommandResult
from ..errors import UsageError

_HELPNDOC_FOOTER_RE = re.compile(
    r"Created with the Personal Edition of HelpNDoc:.*$",
    re.IGNORECASE | re.DOTALL,
)
_TAG_RE = re.compile(r"<[^>]+>")


def _read_text_auto(path: Path) -> str:
    raw = path.read_bytes()
    for enc in ("utf-8-sig", "utf-8", "gb18030", "gbk"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def html_to_clean_text(raw_html: str, *, page_title: str | None = None) -> str:
    """Deterministically strip HTML/HelpNDoc chrome while preserving table rows and headings."""
    body = re.sub(r"<(script|style|head)[^>]*>[\s\S]*?</\1>", "", raw_html, flags=re.IGNORECASE)
    body = re.sub(r"</t[dh]\s*>", " | ", body, flags=re.IGNORECASE)
    body = re.sub(r"</tr\s*>", "\n", body, flags=re.IGNORECASE)
    body = re.sub(r"<br\s*/?>", "\n", body, flags=re.IGNORECASE)
    body = re.sub(r"</(?:p|div|li|h[1-6]|dt|dd)\s*>", "\n", body, flags=re.IGNORECASE)
    body = re.sub(r"<li\b[^>]*>", "- ", body, flags=re.IGNORECASE)
    plain = html.unescape(_TAG_RE.sub(" ", body))
    plain = _HELPNDOC_FOOTER_RE.sub("", plain)

    lines: list[str] = []
    for raw_ln in plain.splitlines():
        ln = re.sub(r"[ \t\r\f\v]+", " ", raw_ln).strip()
        if ln.endswith("|"):
            ln = ln[:-1].strip()
        ln = re.sub(r"\s*\|\s*", " | ", ln)
        if not ln:
            if lines and lines[-1] != "":
                lines.append("")
            continue
        if ln == "All Rights Reserved." or ln.startswith("Copyright "):
            continue
        lines.append(ln)

    while lines and not lines[0]:
        lines.pop(0)
    while lines and not lines[-1]:
        lines.pop()

    # Deduplicate HelpNDoc repeated heading+breadcrumb line at very top when identical
    if page_title and lines and lines[0].startswith(f"{page_title} {page_title}"):
        lines[0] = lines[0][len(page_title) + 1 :].strip()
    return "\n".join(lines)


_TOC_TOKEN_RE = re.compile(
    r"(<ul\b[^>]*>|</ul\s*>|<object\b[^>]*>[\s\S]*?</object>)",
    flags=re.IGNORECASE,
)


def _index_docs(cfg: RuntimeConfig, *, source: str = "all") -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    if source in ("all", "user"):
        for folder, label in (
            (cfg.bin_dir / "文档", "user"),
            (cfg.bin_dir / "tcc" / "TccTest", "user"),
        ):
            if not folder.is_dir():
                continue
            for md in sorted(folder.rglob("*.md")):
                entries.append({
                    "source": label,
                    "title": md.stem,
                    "rel_path": str(md.relative_to(cfg.bin_dir)),
                    "path": md,
                    "format": "markdown",
                    "children_refs": [],
                })

    if source in ("all", "chm"):
        chm_dir = cfg.bin_dir / "AgentToolkit" / "chm_out"
        toc = chm_dir / "toc.hhc"
        if toc.is_file():
            toc_txt = _read_text_auto(toc)
            seen: set[tuple[str, str]] = set()
            parent_stack: list[dict[str, Any] | None] = []
            last_entry: dict[str, Any] | None = None
            for tok_m in _TOC_TOKEN_RE.finditer(toc_txt):
                tok = tok_m.group(1)
                low = tok.lstrip().lower()
                if low.startswith("<ul"):
                    parent_stack.append(last_entry)
                    last_entry = None
                elif low.startswith("</ul"):
                    if parent_stack:
                        parent_stack.pop()
                    last_entry = None
                else:
                    name_m = re.search(r'<param\s+name="Name"\s+value="([^"]+)"', tok, flags=re.IGNORECASE)
                    loc_m = re.search(r'<param\s+name="Local"\s+value="([^"]+)"', tok, flags=re.IGNORECASE)
                    if not name_m or not loc_m:
                        continue
                    title, loc = html.unescape(name_m.group(1)).strip(), loc_m.group(1).strip()
                    page = (chm_dir / loc).resolve()
                    if not page.is_file() or (title, loc) in seen:
                        continue
                    seen.add((title, loc))
                    ent: dict[str, Any] = {
                        "source": "chm",
                        "title": title,
                        "rel_path": loc,
                        "path": page,
                        "format": "html",
                        "children_refs": [],
                    }
                    entries.append(ent)
                    if parent_stack and parent_stack[-1] is not None:
                        parent_stack[-1]["children_refs"].append(loc)
                    last_entry = ent
    return entries


def _render_single_entry(entry: dict[str, Any]) -> str:
    raw = _read_text_auto(entry["path"])
    if entry["format"] == "html":
        return html_to_clean_text(raw, page_title=entry["title"])
    return raw


def _render_entry(entry: dict[str, Any], *, by_rel: dict[str, dict[str, Any]] | None = None) -> str:
    body = _render_single_entry(entry)
    child_refs = entry.get("children_refs") or []
    if entry["format"] == "html" and child_refs and by_rel and len(body.splitlines()) <= 4:
        parts = [body] if body else []
        seen_locs = {entry["rel_path"]}
        for rel in child_refs:
            if rel in seen_locs or rel not in by_rel:
                continue
            seen_locs.add(rel)
            child = by_rel[rel]
            c_txt = _render_single_entry(child)
            if c_txt:
                parts.append(f"## {child['title']} ({rel})\n{c_txt}")
        return "\n\n".join(parts)
    return body


def doc_search(
    cfg: RuntimeConfig,
    query: str,
    *,
    source: str = "all",
    limit: int = 15,
) -> CommandResult:
    q = query.strip()
    if not q:
        raise UsageError("检索关键词不能为空")
    tokens = [t.lower() for t in re.split(r"\s+", q) if t]
    entries = _index_docs(cfg, source=source)

    scored: list[tuple[int, dict[str, Any]]] = []
    for ent in entries:
        title_l = ent["title"].lower()
        rel_l = ent["rel_path"].lower()
        if all(t in title_l for t in tokens):
            score = 100 if title_l == q.lower() else 60
            scored.append((score, ent))
        elif all(t in rel_l for t in tokens):
            scored.append((40, ent))

    if len(scored) < limit:
        seen_paths = {(e["title"], str(e["path"])) for _, e in scored}
        for ent in entries:
            key = (ent["title"], str(ent["path"]))
            if key in seen_paths:
                continue
            body_l = _render_entry(ent).lower()
            if all(t in body_l for t in tokens):
                scored.append((10, ent))
                seen_paths.add(key)

    scored.sort(key=lambda item: (-item[0], 0 if item[1]["source"] == "user" else 1, item[1]["title"]))
    hits = [
        {
            "source": e["source"],
            "title": e["title"],
            "ref": e["rel_path"],
            "score": sc,
        }
        for sc, e in scored[: max(1, limit)]
    ]
    lines = [f"[{h['source']}] {h['title']} ({h['ref']})" for h in hits]
    return CommandResult(
        data={"query": q, "source": source, "count": len(hits), "matches": hits},
        text="\n".join(lines) or f"(未命中文档: {q})",
    )


def doc_show(
    cfg: RuntimeConfig,
    target: str,
    *,
    source: str = "all",
    attr: str | None = None,
    max_chars: int = 4000,
    offset: int = 0,
    head: int = 0,
    tail: int = 0,
    full: bool = False,
) -> CommandResult:
    key = target.strip()
    if not key:
        raise UsageError("请提供文档标题、组件名或相对路径")
    if offset < 0:
        raise UsageError("--offset 不能为负数")
    if head < 0 or tail < 0 or max_chars < 0:
        raise UsageError("--head / --tail / --max-chars 不能为负数")
    if head > 0 and tail > 0:
        raise UsageError("--head 与 --tail 不能同时指定")
    entries = _index_docs(cfg, source=source)
    if not entries:
        raise UsageError(f"未在 {cfg.bin_dir} 下找到本地文档或 CHM 目录")

    key_l = key.lower()
    chosen = (
        next((e for e in entries if e["rel_path"].lower() == key_l or e["path"].name.lower() == key_l), None)
        or next((e for e in entries if e["title"].lower() == key_l), None)
        or next((e for e in entries if key_l in e["title"].lower()), None)
        or next((e for e in entries if key_l in e["rel_path"].lower()), None)
    )
    if chosen is None:
        raise UsageError(f"未找到匹配的文档页: {target}")

    by_rel = {e["rel_path"]: e for e in entries if e["source"] == chosen["source"]}
    content = _render_entry(chosen, by_rel=by_rel)
    if attr:
        attr_l = attr.strip().lower()
        filtered = [ln for ln in content.splitlines() if attr_l in ln.lower()]
        content = "\n".join(filtered) if filtered else f"(在 {chosen['title']} 中未匹配到含 {attr!r} 的行)"

    lines_all = content.splitlines()
    total_lines = len(lines_all)
    if head > 0:
        content = "\n".join(lines_all[:head])
    elif tail > 0:
        content = "\n".join(lines_all[-tail:])

    eff_max = 0 if full else max_chars
    total_chars = len(content)
    start = min(offset, total_chars)
    if eff_max > 0:
        end = min(start + eff_max, total_chars)
        shown_text = content[start:end]
        truncated = start > 0 or end < total_chars or (head > 0 and head < total_lines) or (tail > 0 and tail < total_lines)
        has_more = end < total_chars
        next_offset = end if has_more else None
    else:
        shown_text = content[start:]
        truncated = start > 0 or (head > 0 and head < total_lines) or (tail > 0 and tail < total_lines)
        has_more = False
        next_offset = None
    return CommandResult(
        data={
            "source": chosen["source"],
            "title": chosen["title"],
            "ref": chosen["rel_path"],
            "path": str(chosen["path"]),
            "attr_filter": attr,
            "offset": start,
            "returned_chars": len(shown_text),
            "total_chars": total_chars,
            "total_lines": total_lines,
            "truncated": truncated,
            "has_more": has_more,
            "next_offset": next_offset,
            "content": shown_text,
        },
        text=f"# [{chosen['source']}] {chosen['title']} ({chosen['rel_path']})\n\n{shown_text}",
    )
