"""Persistent semantic experience notes (`<state_dir>/memos/memos.json`)."""

from __future__ import annotations

import fnmatch
import json
import threading
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Mapping

from .config import RuntimeConfig
from .errors import UsageError

VALID_TAGS = ("warning", "param", "hardware", "tip", "todo", "decision")
VALID_SCOPES = ("global", "project", "structure", "comp", "script", "attr")
_SCOPE_ALIASES = {
    "macro": "project",
    "meso": "structure",
    "micro": "attr",
    "tool": "comp",
    "param": "attr",
    "route": "structure",
}
_MEMO_LOCK = threading.Lock()


def _validate_scope(scope: str | None, *, project: str | None, tag: str, target: str | None) -> str:
    if scope is None or not str(scope).strip():
        if not project:
            return "global"
        if target:
            t = target.strip()
            if t.lower().endswith((".c", ".h")):
                return "script"
            if "." in t or tag == "param":
                return "attr"
            return "comp"
        if tag == "param":
            return "attr"
        return "project"
    clean = _SCOPE_ALIASES.get(scope.strip().lower(), scope.strip().lower())
    if clean not in VALID_SCOPES:
        raise UsageError(f"非法 memo scope={scope!r}，可选: {', '.join(VALID_SCOPES)}")
    return clean


def memos_path(cfg: RuntimeConfig) -> Path:
    return cfg.state_dir / "memos" / "memos.json"


def triggers_path(cfg: RuntimeConfig) -> Path:
    return cfg.state_dir / "memos" / "triggers.json"


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _norm_project(project: str | None) -> str | None:
    if project is None:
        return None
    clean = str(project).strip()
    if not clean:
        return None
    if clean.lower().endswith(".xml"):
        clean = clean[:-4]
    return clean


def _validate_tag(tag: str) -> str:
    clean = (tag or "tip").strip().lower()
    if clean not in VALID_TAGS:
        raise UsageError(f"非法 memo 标签 {tag!r}，可选: {', '.join(VALID_TAGS)}")
    return clean


def _read_memos_unlocked(cfg: RuntimeConfig) -> list[dict[str, Any]]:
    path = memos_path(cfg)
    if not path.is_file():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return []
    if isinstance(raw, dict) and isinstance(raw.get("memos"), list):
        return [dict(m) for m in raw["memos"] if isinstance(m, Mapping)]
    if isinstance(raw, list):
        return [dict(m) for m in raw if isinstance(m, Mapping)]
    return []


def _write_memos_unlocked(cfg: RuntimeConfig, memos: list[dict[str, Any]]) -> Path:
    path = memos_path(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    payload = {
        "schema_version": 1,
        "updated_at": _now_iso(),
        "memos": memos,
    }
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)
    return path


def set_memo(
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
) -> dict[str, Any]:
    """Create or update a semantic note under `<state_dir>/memos/memos.json`."""
    clean_text = (text or "").strip()
    if not clean_text:
        raise UsageError("memo 内容不能为空")
    norm_proj = _norm_project(project)
    norm_tag = _validate_tag(tag)
    norm_target = (target or "").strip() or None
    norm_scope = _validate_scope(scope, project=norm_proj, tag=norm_tag, target=norm_target)
    norm_triggers = [str(op).strip() for op in (trigger_ops or []) if str(op).strip()]
    norm_key = (key or "").strip() or None
    norm_author = (author or "user").strip() or "user"
    now = _now_iso()

    with _MEMO_LOCK:
        memos = _read_memos_unlocked(cfg)
        target_idx: int | None = None
        if memo_id:
            mid = memo_id.strip()
            for idx, m in enumerate(memos):
                if str(m.get("memo_id") or "") == mid:
                    target_idx = idx
                    break
        if target_idx is None and norm_key:
            proj_cf = (norm_proj or "").casefold()
            key_cf = norm_key.casefold()
            for idx, m in enumerate(memos):
                if (str(m.get("project") or "").casefold() == proj_cf) and (
                    str(m.get("key") or "").casefold() == key_cf
                ):
                    target_idx = idx
                    break

        if target_idx is not None:
            existing = dict(memos[target_idx])
            existing.update({
                "project": norm_proj,
                "tag": norm_tag,
                "scope": norm_scope if scope is not None else existing.get("scope", norm_scope),
                "target": norm_target if target is not None else existing.get("target"),
                "trigger_ops": norm_triggers if trigger_ops is not None else existing.get("trigger_ops", []),
                "key": norm_key or existing.get("key"),
                "pinned": bool(pinned or existing.get("pinned", False)),
                "text": clean_text,
                "author": norm_author,
                "updated_at": now,
            })
            memos[target_idx] = existing
            saved_path = _write_memos_unlocked(cfg, memos)
            return {"action": "updated", "path": str(saved_path), "memo": existing}

        entry: dict[str, Any] = {
            "memo_id": f"m_{uuid.uuid4().hex[:8]}",
            "key": norm_key,
            "project": norm_proj,
            "tag": norm_tag,
            "scope": norm_scope,
            "target": norm_target,
            "trigger_ops": norm_triggers,
            "pinned": bool(pinned),
            "text": clean_text,
            "author": norm_author,
            "created_at": now,
            "updated_at": now,
        }
        memos.append(entry)
        saved_path = _write_memos_unlocked(cfg, memos)
        return {"action": "created", "path": str(saved_path), "memo": entry}


def list_memos(
    cfg: RuntimeConfig,
    *,
    project: str | None = None,
    tag: str | None = None,
    scope: str | None = None,
    search: str | None = None,
    pinned_only: bool = False,
    include_global: bool = True,
    limit: int = 50,
) -> list[dict[str, Any]]:
    if limit <= 0:
        raise UsageError("--limit 必须大于 0")
    tag_norm = _validate_tag(tag) if tag else None
    scope_norm = _SCOPE_ALIASES.get(scope.strip().lower(), scope.strip().lower()) if scope else None
    proj_norm = _norm_project(project)
    proj_cf = proj_norm.casefold() if proj_norm else None
    kw = (search or "").strip().casefold()

    with _MEMO_LOCK:
        memos = _read_memos_unlocked(cfg)

    matched: list[dict[str, Any]] = []
    for m in memos:
        m_proj = _norm_project(m.get("project"))
        if proj_cf is not None:
            if m_proj is None:
                if not include_global:
                    continue
            elif m_proj.casefold() != proj_cf:
                continue
        if tag_norm and str(m.get("tag") or "").lower() != tag_norm:
            continue
        if scope_norm:
            eff_scope = str(m.get("scope") or ("global" if m_proj is None else "project")).lower()
            if eff_scope != scope_norm:
                continue
        if pinned_only and not bool(m.get("pinned")):
            continue
        if kw:
            hay = f"{m.get('key') or ''} {m.get('target') or ''} {m.get('text') or ''} {m.get('tag') or ''} {m_proj or ''}".casefold()
            if kw not in hay:
                continue
        matched.append(m)

    # Sort pinned first, then most recently updated
    matched.sort(key=lambda m: (not bool(m.get("pinned")), str(m.get("updated_at") or "")), reverse=False)
    # Within pinned/non-pinned buckets sort descending by updated_at
    pinned_rows = sorted(
        [m for m in matched if m.get("pinned")],
        key=lambda m: str(m.get("updated_at") or ""),
        reverse=True,
    )
    unpinned_rows = sorted(
        [m for m in matched if not m.get("pinned")],
        key=lambda m: str(m.get("updated_at") or ""),
        reverse=True,
    )
    return (pinned_rows + unpinned_rows)[:limit]


def get_memo(cfg: RuntimeConfig, identifier: str, *, project: str | None = None) -> dict[str, Any]:
    target = (identifier or "").strip()
    if not target:
        raise UsageError("请提供 memo_id 或 key")
    proj_norm = _norm_project(project)
    proj_cf = proj_norm.casefold() if proj_norm else None
    target_cf = target.casefold()

    with _MEMO_LOCK:
        memos = _read_memos_unlocked(cfg)

    for m in memos:
        if str(m.get("memo_id") or "") == target:
            return m
    for m in memos:
        m_proj = _norm_project(m.get("project"))
        if proj_cf is not None and (m_proj or "").casefold() != proj_cf:
            continue
        if str(m.get("key") or "").casefold() == target_cf:
            return m
    raise UsageError(f"未找到经验笔记: {identifier!r}")


def delete_memo(
    cfg: RuntimeConfig,
    identifier: str,
    *,
    project: str | None = None,
    apply: bool = False,
) -> dict[str, Any]:
    found = get_memo(cfg, identifier, project=project)
    mid = str(found["memo_id"])
    path = memos_path(cfg)
    if apply:
        with _MEMO_LOCK:
            memos = _read_memos_unlocked(cfg)
            kept = [m for m in memos if str(m.get("memo_id") or "") != mid]
            _write_memos_unlocked(cfg, kept)
    return {
        "path": str(path),
        "memo": found,
        "applied": bool(apply),
        "effect_tier": "applied_to_disk" if apply else "previewed",
        "persisted_to_disk": bool(apply),
    }


def import_memos(
    cfg: RuntimeConfig,
    entries: Iterable[Mapping[str, Any]],
    *,
    target_project: str | None = None,
) -> dict[str, Any]:
    """Merge imported memos cleanly (idempotent by `(project, key)` or `(project, text)`)."""
    norm_target = _norm_project(target_project)
    imported = 0
    updated = 0
    skipped = 0
    items = [dict(e) for e in entries if isinstance(e, Mapping) and str(e.get("text") or "").strip()]
    if not items:
        return {"imported": 0, "updated": 0, "skipped": 0}

    with _MEMO_LOCK:
        existing = _read_memos_unlocked(cfg)
        now = _now_iso()
        for src in items:
            proj = norm_target if (src.get("project") and norm_target) else _norm_project(src.get("project"))
            key = (str(src.get("key") or "").strip()) or None
            text = str(src["text"]).strip()
            tag = str(src.get("tag") or "tip").strip().lower()
            if tag not in VALID_TAGS:
                tag = "tip"
            pinned = bool(src.get("pinned", False))
            author = str(src.get("author") or "imported")

            proj_cf = (proj or "").casefold()
            match_idx: int | None = None
            if key:
                for i, cur in enumerate(existing):
                    if str(cur.get("project") or "").casefold() == proj_cf and str(cur.get("key") or "").casefold() == key.casefold():
                        match_idx = i
                        break
            if match_idx is None:
                for i, cur in enumerate(existing):
                    if str(cur.get("project") or "").casefold() == proj_cf and str(cur.get("text") or "").strip() == text:
                        match_idx = i
                        break

            if match_idx is not None:
                cur = dict(existing[match_idx])
                if cur.get("text") == text and cur.get("tag") == tag and bool(cur.get("pinned")) == pinned:
                    skipped += 1
                    continue
                cur.update({"text": text, "tag": tag, "pinned": pinned or bool(cur.get("pinned")), "updated_at": now})
                existing[match_idx] = cur
                updated += 1
            else:
                existing.append({
                    "memo_id": f"m_{uuid.uuid4().hex[:8]}",
                    "key": key,
                    "project": proj,
                    "tag": tag,
                    "pinned": pinned,
                    "text": text,
                    "author": author,
                    "created_at": str(src.get("created_at") or now),
                    "updated_at": now,
                })
                imported += 1

        _write_memos_unlocked(cfg, existing)
    return {"imported": imported, "updated": updated, "skipped": skipped}


def onboard_memo_summary(cfg: RuntimeConfig, *, project: str | None = None, limit: int = 3) -> dict[str, Any]:
    rows = list_memos(cfg, project=project, include_global=True, limit=50)
    if not rows:
        return {"count": 0}
    highlights = []
    for m in rows[:limit]:
        txt = str(m.get("text") or "")
        short = txt if len(txt) <= 80 else txt[:77] + "..."
        highlights.append({
            "memo_id": m.get("memo_id"),
            "project": m.get("project"),
            "scope": m.get("scope") or ("global" if m.get("project") is None else "project"),
            "target": m.get("target"),
            "tag": m.get("tag"),
            "pinned": bool(m.get("pinned")),
            "text": short,
        })
    return {"count": len(rows), "highlights": highlights}


_DEFAULT_LAYER_OPS: dict[str, tuple[str, ...]] = {
    "macro": ("project.info", "project.validate", "project.resources", "diagnose"),
    "meso": (
        "project.sync", "project.blueprint_apply",
        "comp.add", "comp.del", "comp.move", "comp.set",
        "route.set", "route.slot_add", "route.clear",
    ),
    "micro": (
        "comp.info", "tool.info", "tool.set", "tool.add", "tool.move",
        "attr.info", "attr.set", "attr.sample",
        "script.read", "script.write", "script.scaffold", "script.bench",
    ),
}


def default_trigger_rules() -> dict[str, list[str]]:
    return {k: list(v) for k, v in _DEFAULT_LAYER_OPS.items()}


def _read_trigger_store(cfg: RuntimeConfig) -> dict[str, Any]:
    path = triggers_path(cfg)
    if not path.is_file():
        return {"schema_version": 1, "global": {}, "projects": {}}
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
        if isinstance(raw, dict):
            return {
                "schema_version": 1,
                "global": dict(raw.get("global") or {}),
                "projects": dict(raw.get("projects") or {}),
            }
    except (OSError, ValueError):
        pass
    return {"schema_version": 1, "global": {}, "projects": {}}


def get_effective_trigger_rules(cfg: RuntimeConfig, *, project: str | None = None) -> dict[str, Any]:
    """Return effective macro/meso/micro trigger patterns (defaults + global + project overrides)."""
    rules = default_trigger_rules()
    store = _read_trigger_store(cfg)
    for layer in ("macro", "meso", "micro"):
        if layer in store["global"] and isinstance(store["global"][layer], list):
            rules[layer] = [str(x).strip() for x in store["global"][layer] if str(x).strip()]
    norm_p = _norm_project(project)
    if norm_p and isinstance(store["projects"].get(norm_p), dict):
        proj_cfg = store["projects"][norm_p]
        for layer in ("macro", "meso", "micro"):
            if layer in proj_cfg and isinstance(proj_cfg[layer], list):
                rules[layer] = [str(x).strip() for x in proj_cfg[layer] if str(x).strip()]
    return {
        "triggers_file": str(triggers_path(cfg)),
        "project": norm_p,
        "effective_rules": rules,
        "custom_global": store["global"],
        "custom_project": store["projects"].get(norm_p, {}) if norm_p else {},
    }


def set_trigger_rules(
    cfg: RuntimeConfig,
    *,
    project: str | None = None,
    macro_ops: list[str] | None = None,
    meso_ops: list[str] | None = None,
    micro_ops: list[str] | None = None,
    spec_json: str | None = None,
    reset: bool = False,
    apply: bool = False,
) -> dict[str, Any]:
    """Customize (or reset) default macro/meso/micro memo auto-surfacing triggers."""
    from .envelope import read_stdin_text

    norm_p = _norm_project(project)
    store = _read_trigger_store(cfg)
    updates: dict[str, list[str]] = {}
    if spec_json is not None:
        raw_text = read_stdin_text("trigger 规则 JSON") if spec_json.strip() == "-" else spec_json
        try:
            loaded = json.loads(raw_text)
        except ValueError as exc:
            raise UsageError(f"trigger spec JSON 解析失败: {exc}") from exc
        if not isinstance(loaded, dict):
            raise UsageError("--spec 必须为 JSON 对象（可包含 macro/meso/micro 数组）")
        for layer in ("macro", "meso", "micro"):
            if layer in loaded:
                val = loaded[layer]
                if not isinstance(val, list):
                    raise UsageError(f"trigger spec `{layer}` 必须为字符串数组")
                updates[layer] = [str(x).strip() for x in val if str(x).strip()]

    if macro_ops is not None:
        updates["macro"] = [x.strip() for x in macro_ops if x.strip()]
    if meso_ops is not None:
        updates["meso"] = [x.strip() for x in meso_ops if x.strip()]
    if micro_ops is not None:
        updates["micro"] = [x.strip() for x in micro_ops if x.strip()]

    if not reset and not updates:
        raise UsageError("请至少传入 --macro、--meso、--micro、--spec 或 --reset 之一")

    if reset:
        if norm_p:
            store["projects"].pop(norm_p, None)
        else:
            store["global"] = {}
    if updates:
        if norm_p:
            cur = dict(store["projects"].get(norm_p) or {})
            cur.update(updates)
            store["projects"][norm_p] = cur
        else:
            store["global"].update(updates)

    path = triggers_path(cfg)
    if apply:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        store["updated_at"] = _now_iso()
        tmp.write_text(json.dumps(store, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(path)

    preview_effective = default_trigger_rules()
    for layer in ("macro", "meso", "micro"):
        if layer in store["global"] and isinstance(store["global"][layer], list):
            preview_effective[layer] = list(store["global"][layer])
    if norm_p and isinstance(store["projects"].get(norm_p), dict):
        for layer in ("macro", "meso", "micro"):
            if layer in store["projects"][norm_p] and isinstance(store["projects"][norm_p][layer], list):
                preview_effective[layer] = list(store["projects"][norm_p][layer])

    return {
        "triggers_file": str(path),
        "project": norm_p or "global",
        "reset": reset,
        "effective_rules": preview_effective,
        "applied": bool(apply),
        "effect_tier": "applied_to_disk" if apply else "previewed",
    }


def _op_matches_patterns(op: str, patterns: Iterable[str]) -> bool:
    op_low = op.strip().lower()
    for pat in patterns:
        p = str(pat).strip().lower()
        if not p:
            continue
        if p == op_low or fnmatch.fnmatchcase(op_low, p):
            return True
    return False


def _infer_eff_scope(m: Mapping[str, Any]) -> str:
    raw = str(m.get("scope") or "").strip().lower()
    if raw in VALID_SCOPES:
        return raw
    return "global" if not _norm_project(m.get("project")) else "project"


def _target_matches(m: Mapping[str, Any], targets: list[str]) -> bool:
    clean_targets = [t.strip().casefold() for t in targets if t and t.strip()]
    if not clean_targets:
        return False
    m_tgt = str(m.get("target") or "").strip().casefold()
    m_key = str(m.get("key") or "").strip().casefold()
    m_txt = str(m.get("text") or "").strip().casefold()
    for t in clean_targets:
        parts = [p.strip() for p in t.replace("=", ".").split(".") if p.strip()]
        if m_tgt and (m_tgt == t or m_tgt in parts or any(m_tgt in p or p in m_tgt for p in parts)):
            return True
        if not m_tgt and (any(p == m_key or p in m_txt for p in parts if len(p) >= 2)):
            return True
    return False


def _format_hint(m: Mapping[str, Any]) -> dict[str, Any]:
    txt = str(m.get("text") or "")
    short = txt if len(txt) <= 90 else txt[:87] + "..."
    return {
        "memo_id": m.get("memo_id"),
        "scope": _infer_eff_scope(m),
        **({"target": m.get("target")} if m.get("target") else {}),
        **({"trigger_ops": m.get("trigger_ops")} if m.get("trigger_ops") else {}),
        "tag": m.get("tag"),
        "pinned": bool(m.get("pinned")),
        "text": short,
    }


def select_layered_memos(
    cfg: RuntimeConfig,
    *,
    level: str | None,
    op: str | None = None,
    project: str | None = None,
    targets: list[str] | None = None,
    limit: int = 3,
) -> list[dict[str, Any]]:
    """Select perspective-appropriate experience notes (custom per-memo trigger_ops OR macro/meso/micro rules)."""
    rows = list_memos(cfg, project=project, include_global=True, limit=100)
    if not rows:
        return []
    clean_targets = [t for t in (targets or []) if t and t.strip()]
    out: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    # Priority 1: per-memo custom trigger_ops rules matching current `op`
    if op:
        for m in rows:
            t_ops = m.get("trigger_ops") or []
            if not t_ops:
                continue
            if _op_matches_patterns(op, t_ops):
                if m.get("target") and clean_targets and not _target_matches(m, clean_targets):
                    continue
                if m.get("target") and not clean_targets:
                    continue
                mid = str(m.get("memo_id") or "")
                seen_ids.add(mid)
                out.append(m)
                if len(out) >= limit:
                    return [_format_hint(x) for x in out]

    # Priority 2: layered macro/meso/micro selection
    if level is not None:
        for m in rows:
            mid = str(m.get("memo_id") or "")
            if mid in seen_ids or (m.get("trigger_ops") or []):
                continue
            eff_scope = _infer_eff_scope(m)
            tag = str(m.get("tag") or "tip").lower()
            pinned = bool(m.get("pinned"))
            if level == "macro":
                if eff_scope in ("global", "project") or (pinned and tag in ("warning", "decision", "hardware")):
                    out.append(m)
            elif level == "meso":
                if eff_scope == "structure" or _target_matches(m, clean_targets) or (pinned and tag in ("warning", "hardware")):
                    out.append(m)
            elif level == "micro":
                if eff_scope in ("comp", "script", "attr") or tag == "param":
                    if _target_matches(m, clean_targets):
                        out.append(m)
                elif pinned and clean_targets and _target_matches(m, clean_targets):
                    out.append(m)
            if len(out) >= limit:
                break

    return [_format_hint(m) for m in out]


def inject_layered_memo_hints(
    cfg: RuntimeConfig,
    *,
    op: str,
    args: Any,
    data: dict[str, Any],
) -> None:
    """Attach compact user/agent-configurable `memo_hints` onto CLI responses when matched."""
    if not isinstance(data, dict) or "memo_hints" in data or "memos" in data:
        return
    if op.startswith("memo."):
        return

    proj = getattr(args, "project", None) or data.get("project") or data.get("name")
    rules = get_effective_trigger_rules(cfg, project=proj)["effective_rules"]

    matched_levels = [lvl for lvl in ("macro", "meso", "micro") if _op_matches_patterns(op, rules.get(lvl, []))]
    level: str | None = matched_levels[0] if matched_levels else None

    targets: list[str] = []
    for attr in ("comp", "comp_flag", "tool", "script", "filename", "src", "dst", "component"):
        val = getattr(args, attr, None)
        if isinstance(val, str) and val.strip():
            targets.append(val.strip())
    for list_attr in ("pairs", "keys", "attrs"):
        raw_list = getattr(args, list_attr, None)
        if isinstance(raw_list, list):
            for item in raw_list:
                if isinstance(item, str) and item.strip():
                    targets.append(item.strip().split("=", 1)[0])

    hints = select_layered_memos(cfg, level=level, op=op, project=proj, targets=targets, limit=3)
    if hints:
        if level:
            data["memo_level"] = level
        else:
            data["memo_level"] = "custom_trigger"
        data["memo_hints"] = hints
