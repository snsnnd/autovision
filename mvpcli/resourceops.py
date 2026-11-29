from __future__ import annotations

import json
import re
from pathlib import Path

from . import paths, projectops

_IMAGE_SUFFIXES = {".bmp", ".jpg", ".jpeg", ".png"}
_NO_FILE_TYPES = {"WebApi服务", "图像检测器", "检测结果综合", "颜色统计工具", "槽位连接线", "定时触发器"}
_FILE_PROPERTIES = {
    "组件源代码文件": "script",
    "组件描述文件": "description",
    "配置规则描述文件": "configuration-rule",
}


def _has(block: str, prop: str) -> bool:
    return re.search(r"<" + re.escape(prop) + r"(?:\s|>)", block) is not None


def _linked(block: str, prop: str) -> bool:
    match = re.search(r"<" + re.escape(prop) + r"(?:\s[^>]*)?>(.*?)</" + re.escape(prop) + r">", block, re.S)
    return match is not None and "<LinkAttr" in match.group(1)


def _entry(component, prop, path, kind, status, reason):
    return {"component": component, "property": prop,
            "path": str(path) if path is not None else None,
            "kind": kind, "status": status, "reason": reason}


def _file_entry(project, component, prop, value, kind):
    if not value:
        return _entry(component, prop, None, kind, "required-missing", "配置的输入文件路径为空")
    p = Path(value)
    if p.drive and not p.is_absolute():
        return _entry(component, prop, value, kind, "unknown", "驱动器相对路径无法静态确定")
    if p.is_absolute():
        candidates = [p]
    elif kind == "configuration-rule":
        candidates = [paths.BIN / p]
    elif kind == "script":
        candidates = [project.with_suffix("") / p, paths.BIN / p, paths.BIN / "Com_dll" / p]
    else:
        candidates = [project.with_suffix("") / p]
    for candidate in candidates:
        if candidate.is_file():
            return _entry(component, prop, candidate, kind, "ok", "文件存在；未验证内容、依赖或宿主加载")
    return _entry(component, prop, candidates[0], kind, "required-missing",
                  "未找到配置的文件；检查位置: " + "; ".join(map(str, candidates)))


def _camera_entry(component, value):
    if not value:
        return _entry(component, "图像文件夹路径", None, "image-directory", "required-missing", "相机输入目录为空")
    p = Path(value)
    if p.drive and not p.is_absolute():
        return _entry(component, "图像文件夹路径", value, "image-directory", "unknown", "驱动器相对路径无法静态确定")
    if not p.is_absolute():
        p = paths.BIN / p
    if not p.is_dir():
        return _entry(component, "图像文件夹路径", p, "image-directory", "required-missing", "相机输入目录不存在或不是目录")
    try:
        files = [child for child in p.iterdir() if child.is_file()]
    except OSError as exc:
        return _entry(component, "图像文件夹路径", p, "image-directory", "unknown", "无法读取目录: " + str(exc))
    pictures = [child for child in files if child.suffix.lower() in _IMAGE_SUFFIXES]
    if pictures:
        return _entry(component, "图像文件夹路径", p, "image-directory", "ok",
                      "目录有%d个已知图像后缀文件（bmp/jpg/jpeg/png）；未验证解码或宿主枚举顺序" % len(pictures))
    if files:
        return _entry(component, "图像文件夹路径", p, "image-directory", "unknown",
                      "目录无已知图像后缀文件；其他格式是否受宿主支持需实测")
    return _entry(component, "图像文件夹路径", p, "image-directory", "required-missing", "相机输入目录没有直接子图像文件")


def collect(project: str) -> dict:
    target = paths.project_file(project)
    entries = []
    try:
        text = projectops.read_text(target)
        projectops.mvp.validate(text)
        components = dict(projectops.mvp.components(text))
        own = {name: projectops._own_text(block) for name, block in components.items()}
    except (OSError, UnicodeError, AssertionError, IndexError, AttributeError) as exc:
        entries.append(_entry("组件管理器", None, target, "project", "required-missing",
                              "主工程无法按UTF-8多根Component结构读取: " + str(exc)))
        own = {}
    if own:
        manager = own.get("组件管理器")
        if manager is None:
            entries.append(_entry("组件管理器", None, target, "project", "required-missing", "缺少组件管理器"))
        else:
            libraries = projectops._items(projectops.mvp.get_prop(manager, "已使用的库文件"))
            for library in libraries:
                if Path(library).name != library or Path(library).drive:
                    entries.append(_entry("组件管理器", "已使用的库文件", library, "library", "unknown",
                                          "仅确认Com_dll目录下按库名注册的DLL，不推断其他装载路径"))
                    continue
                filename = library if library.lower().endswith(".dll") else library + ".dll"
                p = paths.BIN / "Com_dll" / filename
                entries.append(_entry("组件管理器", "已使用的库文件", p, "library",
                                      "ok" if p.is_file() else "required-missing",
                                      "DLL存在；未验证位数、导出或传递依赖" if p.is_file() else "已注册组件库DLL不存在"))
        factories = {name: projectops._items(projectops.mvp.get_prop(block, "创建的组件"))
                     for name, block in own.items() if _has(block, "创建的组件")}
        owners = {}
        for factory, members in factories.items():
            for member in members:
                owners.setdefault(member, []).append(factory)
        for name, block in own.items():
            if name == "组件管理器" or name in factories:
                continue
            types = owners.get(name, [])
            checked = False
            if types == ["虚拟相机设备"]:
                if _linked(block, "图像文件夹路径"):
                    entries.append(_entry(name, "图像文件夹路径", None, "image-directory", "unknown",
                                          "路径由LinkAttr提供，不能按静态Val确认输入资源"))
                else:
                    entries.append(_camera_entry(name, projectops.mvp.get_prop(block, "图像文件夹路径")))
                checked = True
            for prop, kind in _FILE_PROPERTIES.items():
                if _has(block, prop):
                    value = (projectops.mvp.get_prop(block, prop) or "").strip()
                    if _linked(block, prop):
                        entries.append(_entry(name, prop, None, kind, "unknown",
                                              "路径由LinkAttr提供，不能按静态Val确认输入资源"))
                    else:
                        entries.append(_file_entry(target, name, prop, value, kind))
                    checked = True
            if not checked and not (len(types) == 1 and types[0] in _NO_FILE_TYPES):
                entries.append(_entry(name, None, None, "coverage", "unknown",
                                      "未覆盖此实例类型的专用资源规则（工厂: %s），未猜测文件名" % (";".join(types) or "未登记")))
    elif not entries:
        entries.append(_entry("组件管理器", None, target, "project", "required-missing", "工程没有Component块"))
    return {"project": str(target), "ok": not any(e["status"] == "required-missing" for e in entries),
            "entries": entries,
            "limits": ["只检查已知规则的显式输入资源存在性，不修改任何文件。",
                       "不覆盖隐式.mem模板、标定缓存、脚本include/扩展库、驱动/DLL传递依赖或未知类型资源。",
                       "存在性检查不代表资源可加载、通讯成功或整个工程可交付；需结合strict和宿主验收。"]}


def check(project: str, as_json: bool = False) -> int:
    result = collect(project)
    if as_json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print("# 资源存在性检查: " + result["project"])
        for e in result["entries"]:
            print("  %s %s%s -> %s: %s" % (
                e["status"], e["component"], "." + e["property"] if e["property"] else "",
                e["path"] or "(无确定路径)", e["reason"]))
        for limit in result["limits"]:
            print("NOTE " + limit)
    return 0 if result["ok"] else 4
