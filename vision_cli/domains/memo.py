"""Semantic experience notes & project pitfalls (`memo`)."""

from __future__ import annotations

from .. import memo_store as ms
from ..config import RuntimeConfig
from ..envelope import CommandResult, read_stdin_text


def memo_set(
    cfg: RuntimeConfig,
    *,
    text: str,
    project: str | None = None,
    tag: str = "tip",
    scope: str | None = None,
    target: str | None = None,
    trigger_ops: list[str] | None = None,
    key: str | None = None,
    pinned: bool = False,
    author: str = "user",
    memo_id: str | None = None,
) -> CommandResult:
    """Save or update a semantic experience note (`--text -` reads UTF-8 from stdin)."""
    body = read_stdin_text("memo 内容") if text.strip() == "-" else text
    res = ms.set_memo(
        cfg,
        text=body,
        project=project,
        tag=tag,
        scope=scope,
        target=target,
        trigger_ops=trigger_ops,
        key=key,
        pinned=pinned,
        author=author,
        memo_id=memo_id,
    )
    m = res["memo"]
    p_lbl = m.get("project") or "global"
    s_lbl = m.get("scope") or ("global" if m.get("project") is None else "project")
    t_lbl = f"@{m['target']}" if m.get("target") else ""
    verb = "已更新" if res["action"] == "updated" else "已记录"
    return CommandResult(
        data=res,
        text=f"{verb}经验笔记 [{m['memo_id']}] ({p_lbl}/{s_lbl}{t_lbl}/{m['tag']}): {m['text']}",
    )


def memo_list(
    cfg: RuntimeConfig,
    *,
    project: str | None = None,
    tag: str | None = None,
    scope: str | None = None,
    search: str | None = None,
    pinned_only: bool = False,
    no_global: bool = False,
    limit: int = 50,
) -> CommandResult:
    rows = ms.list_memos(
        cfg,
        project=project,
        tag=tag,
        scope=scope,
        search=search,
        pinned_only=pinned_only,
        include_global=not no_global,
        limit=limit,
    )
    lines = []
    for r in rows:
        pin = "*" if r.get("pinned") else " "
        proj_lbl = r.get("project") or "global"
        sc_lbl = r.get("scope") or ("global" if r.get("project") is None else "project")
        tgt_part = f"@{r['target']}" if r.get("target") else ""
        key_part = f" key={r['key']}" if r.get("key") else ""
        lines.append(f"{pin} {r['memo_id']} [{proj_lbl}/{sc_lbl}{tgt_part}/{r['tag']}{key_part}] {r['text']}")
    return CommandResult(
        data={"memos_file": str(ms.memos_path(cfg)), "count": len(rows), "memos": rows},
        text="\n".join(lines) or "(暂无经验笔记)",
    )


def memo_show(cfg: RuntimeConfig, identifier: str, *, project: str | None = None) -> CommandResult:
    m = ms.get_memo(cfg, identifier, project=project)
    scope = m.get("project") or "global"
    lines = [
        f"Memo {m['memo_id']} [{scope}/{m['tag']}] pinned={m.get('pinned', False)}",
        f"  key={m.get('key') or '-'} author={m.get('author') or '-'} updated={m.get('updated_at')}",
        f"  {m['text']}",
    ]
    return CommandResult(data={"memo": m}, text="\n".join(lines))


def memo_del(
    cfg: RuntimeConfig,
    identifier: str,
    *,
    project: str | None = None,
    apply: bool = False,
) -> CommandResult:
    res = ms.delete_memo(cfg, identifier, project=project, apply=apply)
    m = res["memo"]
    action = "已删除" if res["applied"] else "预览删除"
    return CommandResult(data=res, text=f"{action}经验笔记 [{m['memo_id']}]: {m['text']}")


def memo_triggers_show(cfg: RuntimeConfig, *, project: str | None = None) -> CommandResult:
    """Show default and customized macro/meso/micro memo auto-surfacing trigger patterns."""
    info = ms.get_effective_trigger_rules(cfg, project=project)
    rules = info["effective_rules"]
    lines = [f"Memo 自动透出触发规则 (scope={info['project'] or 'global'}):"]
    for layer in ("macro", "meso", "micro"):
        lines.append(f"  {layer:6s}: {', '.join(rules.get(layer) or []) or '(已禁用)'}")
    return CommandResult(data=info, text="\n".join(lines))


def memo_triggers_set(
    cfg: RuntimeConfig,
    *,
    project: str | None = None,
    macro: str | None = None,
    meso: str | None = None,
    micro: str | None = None,
    spec_json: str | None = None,
    reset: bool = False,
    apply: bool = False,
) -> CommandResult:
    """Customize or reset macro/meso/micro trigger patterns (preview unless --apply)."""
    def _split(raw: str | None) -> list[str] | None:
        if raw is None:
            return None
        return [x.strip() for x in raw.split(",") if x.strip()]

    res = ms.set_trigger_rules(
        cfg,
        project=project,
        macro_ops=_split(macro),
        meso_ops=_split(meso),
        micro_ops=_split(micro),
        spec_json=spec_json,
        reset=reset,
        apply=apply,
    )
    rules = res["effective_rules"]
    lines = [
        f"Memo 触发器配置({'已保存' if res['applied'] else '预览'}) [{res['project']}]:"
    ]
    for layer in ("macro", "meso", "micro"):
        lines.append(f"  {layer:6s}: {', '.join(rules.get(layer) or []) or '(已禁用)'}")
    return CommandResult(data=res, text="\n".join(lines))
