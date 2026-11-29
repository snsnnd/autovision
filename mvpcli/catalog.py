# -*- coding: utf-8 -*-
"""组件目录：从现有工程 + C 脚本注册表提取“可安装组件”清单。

这是 comp add/del 的前置数据——agent 需要先知道有哪些类型、默认属性长什么样。
数据即时扫描，不落缓存，避免与工程不同步。
"""
from __future__ import annotations

import json
import re
import unicodedata

from . import errors, mvpops, paths, projectops

paths.add_toolkit_path()
import mvp_project_lib as mvp  # noqa: E402

_INST_RE = re.compile(r"^(.*)-\d+$")
_INTERNAL_TYPES = {"组件管理器", "槽位连接线"}
_INSTALLABLE_KINDS = {"factory", "script"}


def _w(s: str) -> int:
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in s)


def _pad(s: str, n: int) -> str:
    return s + " " * max(0, n - _w(s))


def _strip_children(blk: str) -> str:
    own = blk
    for _n, sub in projectops.child_blocks(blk):
        own = own.replace(sub, "", 1)
    return own


def scan() -> dict:
    cat: dict[str, dict] = {}

    def rec(key: str) -> dict:
        return cat.setdefault(key, {"name": key, "kind": None, "projects": set(),
                                    "instances": set(), "props": {}, "children": set(),
                                    "libs": set(), "templates": [], "desc": ""})

    for p in sorted(paths.PROJECT_DIR.glob("*.xml")):
        try:
            s = projectops.read_text(p)
        except Exception:
            continue
        libs = {x for x in (mvp.get_prop(s, "已使用的库文件") or "").split(";") if x}
        for top, depth, name, a, b in mvpops._tree(s):
            if depth != 0:
                continue
            blk = s[a:b]
            m = _INST_RE.match(name)
            key = m.group(1) if m else name
            own = _strip_children(blk)
            is_factory = "<创建的组件" in own
            r = rec(key)
            r["projects"].add(p.stem)
            r["libs"].update(libs)
            made = mvp.get_prop(blk, "创建的组件")
            if is_factory:
                r["kind"] = "factory"
                made_items = [x for x in (made or "").split(";") if x]
                r["instances"].update(made_items)
                r["templates"].extend(
                    {"project": p.stem, "instance": x, "libs": sorted(libs)}
                    for x in made_items)
            elif key == "组件管理器":
                r["kind"] = "global"
                r["instances"].add(name)
            else:
                r["instances"].add(name)
            for k, v in projectops.props_of(own):
                if k in ("创建的组件", "UILevel") or len(v) > 80:
                    continue
                r["props"].setdefault(k, v)
            r["children"].update(n for n, _sub in projectops.child_blocks(blk))

    # C 语言脚本组件（共享工厂）
    desc_file = paths.BIN / "Com_dll" / "user_def_com.desc"
    if desc_file.exists():
        raw = desc_file.read_text(encoding="utf-8", errors="replace")
        for m in re.finditer(r"<([^/>\s]+)\s+type=\"(\d+)\"([^>]*)>", raw):
            name, typ, attrs = m.group(1), m.group(2), m.group(3)
            if name == "C语言脚本":
                continue
            d = re.search(r'desc="([^"]*)"', attrs)
            src = re.search(r'sourcefile="([^"]*)"', attrs)
            lib = re.search(r'libfile="([^"]*)"', attrs)
            r = rec(name)
            r["kind"] = "script"
            r["desc"] = d.group(1) if d else ""
            r["script"] = {"type": int(typ),
                           "sourcefile": src.group(1) if src else None,
                           "libfile": lib.group(1) if lib else None}

    for r in cat.values():
        if not r["kind"]:
            r["kind"] = "used"
    return cat


def _row(r: dict) -> dict:
    templates = sorted({(x["project"], x["instance"], tuple(x["libs"]))
                        for x in r["templates"]})
    return {
        "name": r["name"],
        "kind": r["kind"],
        "desc": r["desc"],
        "projects": sorted(r["projects"]),
        "instances": sorted(r["instances"]),
        "attributes": r["props"],
        "children": sorted(r["children"]),
        "libs": sorted(r["libs"]),
        "library_scope": "source-project-union",
        "templates": [{"project": p, "instance": i, "libs": list(libs)}
                      for p, i, libs in templates],
        **({"script": r["script"]} if "script" in r else {}),
    }


def _recommended_template(r: dict) -> dict | None:
    candidates = sorted(r["templates"], key=lambda x: (x["project"], x["instance"]))
    return dict(candidates[0]) if candidates else None


def _library_status(libs: list[str]) -> dict:
    missing = []
    for lib in libs:
        name = lib if lib.lower().endswith(".dll") else lib + ".dll"
        if not (paths.BIN / "Com_dll" / name).is_file():
            missing.append(lib)
    return {"missing": missing, "known": not missing}


def _compact_row(r: dict) -> dict:
    template = _recommended_template(r)
    if template:
        libs = sorted(template["libs"])
        dependency_scope = "template-project"
    elif "script" in r and r["script"].get("libfile"):
        libs = [r["script"]["libfile"]]
        dependency_scope = "script-declaration"
    else:
        libs = sorted(r["libs"])
        dependency_scope = "observed-project-union" if libs else "unknown"
    files = _library_status(libs)
    out = {
        "name": r["name"],
        "kind": r["kind"],
        "description": r["desc"],
        "libs": libs,
        "dependency_scope": dependency_scope,
        "missing_libs": files["missing"],
        "status": ("missing-library" if files["missing"] else
                   ("ready" if template or "script" in r else "no-template")),
    }
    if template:
        out["template"] = template
        out["template_count"] = len(r["templates"])
    if "script" in r:
        out["script"] = r["script"]
    return out


def _list_rows(cat: dict, kind: str | None, detail: bool) -> list[dict]:
    rows = [r for r in cat.values() if not kind or r["kind"] == kind]
    if not detail and kind is None:
        rows = [r for r in rows if r["kind"] in _INSTALLABLE_KINDS
                and r["name"] not in _INTERNAL_TYPES]
    rank = {"factory": 0, "script": 1, "global": 2, "used": 3}
    return sorted(rows, key=lambda r: (rank.get(r["kind"], 9), r["name"]))


def list_cat(as_json: bool = False, kind: str | None = None, detail: bool = False) -> int:
    rows = _list_rows(scan(), kind, detail)
    if as_json:
        components = [_row(r) if detail else _compact_row(r) for r in rows]
        print(json.dumps({"count": len(components), "mode": "detail" if detail else "installable",
                          "components": components}, ensure_ascii=False, indent=2))
        return 0
    if detail:
        print("%s%s%s%s%s" % (_pad("名称", 26), _pad("类型", 14),
                              _pad("项目", 6), _pad("实例", 6), "属性"))
        for r in rows:
            print("%s%s%s%s%d" % (_pad(r["name"], 26), _pad(r["kind"], 14),
                                  _pad(str(len(r["projects"])), 6),
                                  _pad(str(len(r["instances"])), 6), len(r["props"])))
        print("共 %d 个（详细扫描：含历史实例、系统对象和工程级属性并集）" % len(rows))
        return 0
    print("%s%s%s%s%s" % (_pad("组件类型", 28), _pad("类别", 12),
                          _pad("模板", 34), _pad("库", 38), "状态"))
    for r in rows:
        d = _compact_row(r)
        template = d.get("template") or {}
        template_text = ("%s:%s" % (template["project"], template["instance"])
                         if template else "无实例模板")
        libs = ";".join(d["libs"]) or "未声明"
        status = "缺库:" + ",".join(d["missing_libs"]) if d["missing_libs"] else d["status"]
        print("%s%s%s%s%s" % (_pad(d["name"], 28), _pad(d["kind"], 12),
                              _pad(template_text, 34), _pad(libs, 38), status))
    print("共 %d 个可添加类型（默认隐藏历史实例、组件管理器和槽位连接线；--detail 查看完整扫描）" % len(rows))
    return 0


def _meta_extra(meta: dict) -> str:
    """把运行时返回的 type/range 原样拼在属性后面；没有数据就不显示。"""
    if not meta:
        return ""
    t = meta.get("type")
    r = meta.get("range")
    out = ""
    if t not in (None, ""):
        out += "  [%s]" % t
    if r not in (None, ""):
        out += "  range=%s" % r
    return out


def show_cat(name: str, as_json: bool = False, runtime: bool = False,
             instance: str | None = None) -> int:
    cat = scan()
    if name not in cat:
        near = [k for k in cat if name in k][:8]
        raise SystemExit("目录里没有 %s%s" % (name, ("，相近的有：" + ", ".join(near)) if near else ""))
    r = cat[name]
    d = _row(r)
    meta: dict[str, dict] = {}
    runtime_data: dict[str, dict] = {}
    if runtime:
        from . import attrops
        insts = sorted(r["instances"])
        if instance:
            if instance not in insts:
                raise SystemExit("%s 不属于 %s 的已知实例（候选：%s）" %
                                 (instance, name, ", ".join(insts)))
        elif len(insts) == 1:
            instance = insts[0]
        elif not insts:
            raise SystemExit("工程里还没有 %s 的实例，拿不到运行时类型/范围；"
                             "先加一个实例再查" % name)
        else:
            raise SystemExit("%s 有多个历史实例，不能猜运行时属性；请加 --instance，候选：%s" %
                             (name, ", ".join(insts)))
        runtime_data = attrops.component_info_data(None, instance)
        meta = {k: {"type": v.get("type"), "range": v.get("range", "")}
                for k, v in runtime_data.items()}
    if as_json:
        if runtime:
            d["runtime"] = {"instance": instance,
                             "source": "WebApi get-component-info",
                             "attributes": runtime_data}
        print(json.dumps(d, ensure_ascii=False, indent=2))
        return 0
    print("名称   : %s" % d["name"])
    print("类型   : %s" % d["kind"])
    if runtime:
        print("运行时 : 实例 %s（类型/范围由平台 get-component-info 原样返回）" % instance)
    if d["desc"]:
        print("说明   : %s" % d["desc"])
    if "script" in d:
        s = d["script"]
        print("脚本   : %s（type=%d）" % (s["sourcefile"], s["type"]))
        if s["libfile"]:
            print("依赖   : %s" % s["libfile"])
    print("库(历史工程并集，仅供参考): %s" % (", ".join(d["libs"]) or "未记录"))
    template = _recommended_template(r)
    if template:
        print("推荐模板: %s:%s（库列表按该模板工程记录，非组件级精确依赖）" %
              (template["project"], template["instance"]))
    print("项目   : %s" % ", ".join(d["projects"]))
    print("实例   : %s" % ", ".join(d["instances"]))
    if d["children"]:
        print("子块   : %s" % ", ".join(d["children"][:12]))
    print("属性(%d，值为现有工程里的实际取值):" % len(d["attributes"]))
    for k, v in list(d["attributes"].items())[:40]:
        m = meta.get(k) or {}
        shown = runtime_data[k].get("value") if k in runtime_data else v
        print("  %-28s = %s%s" % (k, shown, _meta_extra(m)))
    if len(d["attributes"]) > 40:
        print("  ... 还有 %d 个" % (len(d["attributes"]) - 40))
    if runtime:
        extra = [k for k in runtime_data if k not in d["attributes"]]
        if extra:
            print("平台还返回了 %d 个属性（工程里没记录取值）:" % len(extra))
            for k in extra[:10]:
                print("  [运行时] %-24s = %s%s" %
                      (k, runtime_data[k].get("value"), _meta_extra(meta.get(k) or {})))
    return 0


def live(as_json: bool = False, url: str | None = None, limit: int = 0) -> int:
    """读取当前 WebApi 实例及其属性，作为版本/宿主动态目录。"""
    if limit < 0:
        raise SystemExit("--limit 不能小于 0")
    from . import attrops
    base, names = attrops.component_names_data(url)
    selected = names[:limit] if limit else names
    rows = []
    errors_found = 0
    for instance in selected:
        m = _INST_RE.match(instance)
        kind = m.group(1) if m else instance
        row = {"instance": instance, "type": kind, "attributes": {}}
        try:
            row["attributes"] = attrops.component_info_data(base, instance)
        except errors.RuntimeFailure as e:
            errors_found += 1
            row["error"] = str(e)
        rows.append(row)
    payload = {
        "source": "WebApi get-components-list + get-component-info",
        "base": base,
        "count": len(rows),
        "total": len(names),
        "truncated": bool(limit and len(names) > limit),
        "errors": errors_found,
        "components": rows,
    }
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 4 if errors_found else 0
    print("WebApi: %s" % base)
    print("当前实例: %d/%d%s" %
          (len(rows), len(names), "（已限流）" if payload["truncated"] else ""))
    for row in rows:
        suffix = (" 错误=" + row["error"]) if row.get("error") else "属性=%d" % len(row["attributes"])
        print("%-28s %-20s %s" % (row["instance"], row["type"], suffix))
    return 4 if errors_found else 0
