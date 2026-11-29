# -*- coding: utf-8 -*-
"""MVP Web 属性接口（Com_dll/WebApi.dll，oatpp + oatpp-swagger 实现）。

2026-11-26 实测确认（本机 MVPlatform + WebApi服务-13 组件）：

    base   = http://127.0.0.1:<端口>/mvp/
    请求   Content-Type: application/json（必须）
    路由   get-components-list / get-component-info / get-attributes
           set-attributes / get-component-image / execute-cmd-json
           ui / * / data/* / file/* / test / ws / ws-async

四个实测坑（不要再踩）：
  1. outImgType 是数组，例如 ["jpg"]；传字符串会 500（oatpp 反序列化失败）。
  2. set-attributes 成功返回纯文本 "OK"，不是 JSON。
  3. get-component-image 对“没有图”的属性返回 200 + 五个空数组，
     原因只写进 log/*.log（如“图像数据为空”），HTTP 层看不出错误。
  4. execute-cmd-json 的响应是“被 JSON 编码过的字符串”，需要二次解析。

服务是工程里的 `WebApi服务-N` 组件提供的：打开工程不够，还要触发它
“启动服务”命令属性（OnStartWorking 只表示工程处于运行态）。
"""
from __future__ import annotations

import base64
import json
import os
import re
import socket
import time
import urllib.error
import urllib.request

from . import errors

PREFIX = "/mvp/"
DEFAULT_PORT = 8090

ROUTES = {
    "get-components-list": {"uiLevel": 0},
    "get-component-info": {"compName": "", "uiLevel": 0},
    "get-attributes": {"attrNames": []},
    "set-attributes": {"attrNames": [], "attrVals": []},
    "get-component-image": {"attrNames": [], "outImgType": ["jpg"]},
    "execute-cmd-json": {"cmdJson": '{"cmd":"test","params":{}}'},
}


def _post(url: str, payload: dict, timeout: float, expect_json: bool = True):
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=body, method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("Accept", "application/json, */*")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            status = r.status
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="replace").strip()
        raise errors.RuntimeFailure("HTTP %s  %s\n%s" % (e.code, url, detail[:400] or "(空响应体)"))
    except (urllib.error.URLError, socket.timeout, OSError) as e:
        raise errors.RuntimeFailure("连不上 %s：%s\n  - WebApi服务 的“启动服务”是否已点击？\n"
                                    "  - 端口是否被防火墙拦截？可用 --port 指定。" % (url, e))
    if not raw:
        if expect_json:
            # 预期 JSON 的接口返回空体时不能当成 {}，否则会伪装成“空清单/空属性”成功
            raise errors.RuntimeFailure("响应为空，但该接口应返回 JSON: %s" % url)
        return status, "", "application/json"
    text = raw.decode("utf-8", errors="replace")
    if not expect_json:
        return status, text.strip(), "application/json"
    try:
        return status, json.loads(text), "application/json"
    except ValueError:
        raise errors.RuntimeFailure("响应不是 JSON: %r" % text[:200])


def base_of(port: int) -> str:
    return "http://127.0.0.1:%d%s" % (port, PREFIX)


def listening_ports_of_mvp() -> list[int]:
    import psutil

    want = {"mvplatform", "mvp_console", "pcplatform"}
    ports: list[int] = []
    for p in psutil.process_iter(["pid", "name"]):
        try:
            if (p.info.get("name") or "").lower().rsplit(".", 1)[0] not in want:
                continue
            for c in p.net_connections(kind="inet"):
                if c.status == psutil.CONN_LISTEN and c.laddr:
                    if c.laddr.port not in ports:
                        ports.append(c.laddr.port)
        except (psutil.AccessDenied, psutil.NoSuchProcess):
            continue
    return sorted(ports)


def discover(timeout: float = 1.2, ports: list[int] | None = None, verbose: bool = True,
             as_json: bool = False) -> str:
    """探测 MVP 进程监听的 WebApi，返回形如 http://127.0.0.1:8090/mvp/ 的 base。"""
    cand = sorted(set(ports)) if ports else listening_ports_of_mvp()
    if not cand:
        raise SystemExit(
            "未发现 MVPlatform 监听端口。\n"
            "  - 先启动 MVP 并打开工程；\n"
            "  - 工程里要有 `WebApi服务-N` 组件，并在属性里点“启动服务”；\n"
            "  - 或用 --port 显式指定。")

    for port in cand:
        base = base_of(port)
        try:
            st, data, _ = _post(base + "get-components-list", ROUTES["get-components-list"], timeout)
        except (errors.RuntimeFailure, urllib.error.URLError, socket.timeout, OSError, SystemExit):
            # 一个监听端口不一定就是 WebApi，运行时失败只淘汰当前候选，
            # 继续探测其他端口；全部失败时由调用方给出统一离线错误。
            continue
        if isinstance(data, dict) and "compNames" in data:
            count = len(data.get("compNames") or [])
            if as_json:
                print(json.dumps({"online": True, "base": base,
                                  "port": int(base.split(":")[2].split("/")[0]),
                                  "components": count}, ensure_ascii=False, indent=2))
            elif verbose:
                print("发现 WebApi: %s" % base)
                print("组件数: %d" % count)
            return base
        if verbose:
            print("  %s -> HTTP %s，但不是 WebApi 路由，跳过" % (base, st))
    raise SystemExit(
        "端口 %s 上都没有 /mvp/get-components-list。\n"
        "  - 确认 `WebApi服务-N` 的“启动服务”已点击（日志出现“启动web服务成功，服务端口号N”）；\n"
        "  - 或用 --port 指定实际端口。" % cand)


def _need_url(url: str | None) -> str:
    if url:
        return url if url.endswith("/") else url + "/"
    try:
        return discover(verbose=False)
    except SystemExit as e:
        # WebApi 未发现属于外部运行时故障，而不是 CLI 参数错误；
        # 统一交给 cli.main 映射为退出码 5，并在 --json 下输出错误对象。
        raise errors.RuntimeFailure(str(e)) from e


def component_names_data(url: str | None) -> tuple[str, list[str]]:
    """读取当前 WebApi 实例清单，返回 (base_url, names)。"""
    base = _need_url(url)
    _st, data, _ = _post(base + "get-components-list", ROUTES["get-components-list"], 3.0)
    if not isinstance(data, dict) or "compNames" not in data:
        raise SystemExit("get-components-list 响应缺少 compNames: %r" % (data,))
    return base, list(data.get("compNames") or [])


def components(url: str | None, as_json: bool = False) -> int:
    base, names = component_names_data(url)
    if as_json:
        print(json.dumps({"base": base, "count": len(names), "components": names},
                         ensure_ascii=False, indent=2))
        return 0
    for i, n in enumerate(names, 1):
        print("%4d  %s" % (i, n))
    print("共 %d 个组件" % len(names))
    return 0


def component_info(url: str | None, comp: str, as_json: bool = False) -> int:
    base = _need_url(url)
    payload = dict(ROUTES["get-component-info"], compName=comp)
    _st, data, _ = _post(base + "get-component-info", payload, 3.0)
    data = data or {}
    names = data.get("attrNames") or []
    vals = data.get("attrVals") or []
    types = data.get("attrTypes") or []
    ranges = data.get("attrRanges") or []
    if as_json:
        attrs = []
        for i, n in enumerate(names):
            attrs.append({
                "name": n,
                "value": vals[i] if i < len(vals) else "",
                "type": types[i] if i < len(types) else None,
                "range": ranges[i] if i < len(ranges) else "",
            })
        print(json.dumps({"component": comp, "describe": data.get("compDescribe", ""),
                          "count": len(attrs), "attributes": attrs},
                         ensure_ascii=False, indent=2))
        return 0
    print("组件: %s" % comp)
    print("描述: %s" % data.get("compDescribe", ""))
    for i, n in enumerate(names):
        v = vals[i] if i < len(vals) else ""
        t = types[i] if i < len(types) else ""
        r = ranges[i] if i < len(ranges) else ""
        extra = ("  [%s]%s" % (t, (" range=" + r) if r else "")) if (t or r) else ""
        print("  %-30s = %s%s" % (n, v, extra))
    return 0


def component_info_data(url: str | None, comp: str) -> dict[str, dict]:
    """读取当前宿主实例的属性、值、类型和范围，不使用本地工程模板。"""
    base = _need_url(url)
    payload = dict(ROUTES["get-component-info"], compName=comp)
    _st, data, _ = _post(base + "get-component-info", payload, 3.0)
    data = data or {}
    names = data.get("attrNames") or []
    vals = data.get("attrVals") or []
    types = data.get("attrTypes") or []
    ranges = data.get("attrRanges") or []
    out: dict[str, dict] = {}
    for i, n in enumerate(names):
        out[n] = {
            "value": vals[i] if i < len(vals) else None,
            "type": types[i] if i < len(types) else None,
            "range": ranges[i] if i < len(ranges) else "",
        }
    return out


def get_attrs(url: str | None, attrs: list[str], as_json: bool = False) -> int:
    base = _need_url(url)
    _st, data, _ = _post(base + "get-attributes",
                         dict(ROUTES["get-attributes"], attrNames=attrs), 3.0)
    if not isinstance(data, dict) or "attrVals" not in data:
        raise SystemExit("get-attributes 响应缺少 attrVals: %r" % (data,))
    vals = data.get("attrVals") or []
    if as_json:
        out = {a: (vals[i] if i < len(vals) else None) for i, a in enumerate(attrs)}
        print(json.dumps({"values": out}, ensure_ascii=False, indent=2))
        return 0
    for i, a in enumerate(attrs):
        print("%s = %s" % (a, vals[i] if i < len(vals) else "<无返回>"))
    return 0


def _same_value(written: str, got: str) -> bool:
    """写入值 vs 读回值：容忍数字格式（70 vs 70.000）与布尔写法（true/1）。"""
    a, b = str(written).strip(), str(got).strip()
    if a == b:
        return True
    norm = {"true": "1", "false": "0"}
    if a.lower() in norm or b.lower() in norm:
        return norm.get(a.lower(), a) == norm.get(b.lower(), b)
    try:
        return abs(float(a) - float(b)) < 1e-9
    except ValueError:
        return False


def _finite_number(value: str) -> bool:
    try:
        number = float(value)
        return number == number and abs(number) != float("inf")
    except (TypeError, ValueError):
        return False


def _strict_value_error(value: str, meta: dict) -> str | None:
    """按 WebApi 返回的 type/range 做保守校验；未知类型不自行猜规则。"""
    type_id = meta.get("type")
    raw_range = str(meta.get("range") or "")
    value = str(value).strip()
    if type_id in (5, 10):
        if value.lower() not in ("true", "false", "1", "0"):
            return "布尔值应为 true/false/1/0"
    elif type_id == 1:
        if not re.fullmatch(r"[+-]?\d+", value):
            return "整数属性应为十进制整数"
    elif type_id == 3:
        if not _finite_number(value):
            return "数值属性应为有限数字"
    elif type_id in (100, 101):
        # 仅校验当前平台常见的矩形/参考点外形；其他几何细节交给宿主。
        if not re.fullmatch(r"\(\s*[+-]?[\d.]+\s*,\s*[+-]?[\d.]+\s*\)"
                             r"(?:,\(\s*[+-]?[\d.]+\s*,\s*[+-]?[\d.]+\s*\)|"
                             r",\s*[+-]?[\d.]+)", value):
            return "坐标属性格式无法按平台常见格式解析"
    elif type_id == 104:
        fields = [x for x in value.split(";") if x.strip()]
        if not fields or any(not _finite_number(x.strip()) for x in fields):
            return "向量属性应为以分号分隔的有限数字"

    if raw_range and ";" in raw_range:
        choices = [x for x in raw_range.split(";") if x != ""]
        if choices and type_id in (4, 9) and value not in choices:
            return "值不在平台返回的枚举范围内: %s" % raw_range
    return None


def validate_pairs(url: str | None, pairs: list[str], select: str | None = None) -> list[dict]:
    """读取当前宿主 schema，对写入值做显式严格预检。"""
    expanded = resolve_pairs(url, pairs, select)
    grouped: dict[str, list[str]] = {}
    for pair in expanded:
        if "=" not in pair:
            raise SystemExit("格式应为 组件.属性=值，收到: %s" % pair)
        key = pair.split("=", 1)[0]
        if "." not in key:
            raise SystemExit("格式应为 组件.属性=值，收到: %s" % pair)
        comp, attr = key.split(".", 1)
        grouped.setdefault(comp, []).append(attr)
    metadata = {comp: component_info_data(url, comp) for comp in grouped}
    results = []
    errors_found = []
    for pair in expanded:
        key, value = pair.split("=", 1)
        comp, attr = key.split(".", 1)
        meta = metadata[comp].get(attr)
        item = {"attribute": key, "requested": value, "type": None,
                "range": "", "valid": True}
        if meta is None:
            item.update(valid=False, error="属性不存在")
        else:
            item.update(type=meta.get("type"), range=meta.get("range", ""))
            reason = _strict_value_error(value, meta)
            if reason:
                item.update(valid=False, error=reason)
        results.append(item)
        if not item["valid"]:
            errors_found.append("%s: %s" % (key, item["error"]))
    if errors_found:
        raise SystemExit("严格属性预检失败:\n  " + "\n  ".join(errors_found))
    return results


def resolve_pairs(url: str | None, pairs: list[str], select: str | None = None,
                  announce: bool = True) -> list[str]:
    """把 `--select <正则>` 形式的批量写入展开成 组件.属性=值。

    不给 select 时原样返回（保持 `组件.属性=值` 语义）。
    """
    if not select:
        return list(pairs)
    base = _need_url(url)
    _st, data, _ = _post(base + "get-components-list", ROUTES["get-components-list"], 3.0)
    names = (data or {}).get("compNames") or []
    try:
        pat = re.compile(select)
    except re.error as e:
        raise SystemExit("--select 正则不合法: %s（%s）" % (select, e))
    hit = [n for n in names if pat.search(n)]
    if not hit:
        raise SystemExit("--select %r 没有匹配到任何组件（在线组件 %d 个，用 "
                         "`mvpcli mvp attr components` 查看）" % (select, len(names)))
    out: list[str] = []
    for p in pairs:
        if "=" not in p:
            raise SystemExit("--select 模式下每项应为 属性=值，收到: %s" % p)
        attr, val = p.split("=", 1)
        if "." in attr:
            raise SystemExit("--select 模式下不需要组件前缀，收到: %s（应写成 %s=%s）"
                             % (p, attr.split(".", 1)[-1], val))
        out += ["%s.%s=%s" % (n, attr, val) for n in hit]
    if announce:
        print("--select %r 匹配 %d 个组件: %s"
              % (select, len(hit), ", ".join(hit[:8]) + ("…" if len(hit) > 8 else "")))
    return out


def _set_json_failure(error: str, returncode: int, phase: str,
                      server: dict | None = None, writes: list | None = None) -> int:
    payload = {"ok": False, "returncode": returncode, "operation": "set_attributes",
               "phase": phase, "error": str(error)}
    if server is not None:
        payload["server"] = server
    if writes is not None:
        payload["writes"] = writes
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return returncode


def set_attrs(url: str | None, pairs: list[str], select: str | None = None,
              persist_project: str | None = None, as_json: bool = False,
              strict: bool = False) -> int:
    try:
        expanded = resolve_pairs(url, pairs, select, announce=not as_json)
    except SystemExit as exc:
        if not as_json:
            raise
        return _set_json_failure(str(exc), 2, "parse")
    try:
        validation = validate_pairs(url, expanded) if strict else None
    except SystemExit as exc:
        if not as_json:
            raise
        return _set_json_failure(str(exc), 4, "validation")
    names, vals = [], []
    for p in expanded:
        if "=" not in p:
            if as_json:
                return _set_json_failure("格式应为 组件.属性=值，收到: %s" % p,
                                         2, "parse")
            raise SystemExit("格式应为 组件.属性=值，收到: %s" % p)
        n, v = p.split("=", 1)
        names.append(n)
        vals.append(v)
    try:
        base = _need_url(url)
        _st, text, _ = _post(base + "set-attributes",
                             dict(ROUTES["set-attributes"], attrNames=names, attrVals=vals),
                             5.0, expect_json=False)
    except errors.RuntimeFailure as exc:
        if as_json:
            return _set_json_failure(str(exc), 5, "set", writes=[
                {"attribute": n, "requested": v, "readback": None, "consistent": False}
                for n, v in zip(names, vals)])
        raise
    # 实测成功响应是纯文本 "OK"。HTTP 200 但返回别的文本时不能当成功（C18）：
    # 服务端可能用 200 + 拒绝说明返回，原样打印作为证据，方便后续补协议。
    if text.strip().upper() != "OK":
        message = ("set-attributes 未确认成功（HTTP %s），服务端返回: %r\n"
                   "  - 若这是新的成功响应格式，请记录该文本后再调整校验"
                   % (_st, text[:400]))
        if as_json:
            return _set_json_failure(message, 4, "set",
                                      server={"status": _st, "text": text})
        raise SystemExit(message)
    # 读回确认：即使返回 OK，也要确认值真的生效（C18 的“收下但未应用”）
    try:
        _st2, data, _ = _post(base + "get-attributes",
                              dict(ROUTES["get-attributes"], attrNames=names), 3.0)
    except errors.RuntimeFailure as e:
        # 服务端 OK 只代表收到了请求；读回失败时不能向脚本报告成功。
        message = "set-attributes 返回 OK，但读回确认失败: %s" % e
        if as_json:
            return _set_json_failure(message, 5, "readback",
                                      server={"status": _st, "text": text})
        raise errors.RuntimeFailure(message) from e
    except SystemExit as e:
        message = "set-attributes 返回 OK，但读回确认失败: %s" % e
        if as_json:
            return _set_json_failure(message, 4, "readback",
                                      server={"status": _st, "text": text})
        raise SystemExit(message)
    read = (data.get("attrVals") or []) if isinstance(data, dict) else []
    diff = []
    writes = []
    for i, n in enumerate(names):
        got = read[i] if i < len(read) else None
        same = got is not None and _same_value(vals[i], got)
        writes.append({"attribute": n, "requested": vals[i], "readback": got,
                       "consistent": same})
        if not same:
            diff.append("%s: 写入 %r，读回 %r" % (n, vals[i], got))
    if diff:
        message = ("set-attributes 返回 OK，但读回值不一致（写入可能未生效）:\n  "
                   + "\n  ".join(diff))
        if as_json:
            return _set_json_failure(message, 4, "readback",
                                      server={"status": _st, "text": text},
                                      writes=writes)
        raise SystemExit(message)
    persist_target = None
    if persist_project:
        from . import persistops
        persist_target = persistops.record(persist_project, expanded)
    if as_json:
        payload = {
            "ok": True,
            "returncode": 0,
            "operation": "set_attributes",
            "writes": writes,
            "server": {"status": _st, "text": text},
        }
        if validation is not None:
            payload["validation"] = {"strict": True, "attributes": validation}
        if persist_target:
            payload["persist"] = {"project": persist_project,
                                   "plan": persist_target,
                                   "count": len(expanded)}
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print("已提交 %d 个写入，服务端返回: %s（读回一致）" % (len(names), text))
        if persist_target:
            print("已记录 %d 条到待回写计划: %s" % (len(expanded), persist_target))
            print("  停平台后自动回写（mvp stop），或 mvp attr plan apply --project %s --apply"
                  % persistops._stem(persist_project))
    return 0


def _one(base: str, key: str):
    _st, data, _ = _post(base + "get-attributes",
                         dict(ROUTES["get-attributes"], attrNames=[key]), 3.0)
    vals = (data or {}).get("attrVals") or []
    return vals[0] if vals else None


def _wait_json(payload: dict, as_json: bool, message: str | None = None) -> None:
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    elif message:
        print(message)


def wait_attribute(url: str | None, key: str, timeout: float = 5.0,
                   interval: float = 0.15, as_json: bool = False) -> int:
    """等一个属性发生变化（“等本帧处理完”的原语）。

    实测坑：相机换了 当前文件，检测器还没处理完就立刻读，会拿到上一帧的值。
    典型用法：`attr wait 图像检测器-3.处理帧数 --timeout 3` 再读结果。
    """
    import time
    if "." not in key:
        payload = {"ok": False, "returncode": 2, "operation": "wait_attribute",
                   "phase": "parse", "attribute": key,
                   "error": "格式应为 组件.属性，收到: %s" % key}
        _wait_json(payload, as_json,
                   "格式应为 组件.属性，收到: %s" % key)
        return 2 if as_json else (_raise_wait("格式应为 组件.属性，收到: %s" % key))
    try:
        base = _need_url(url)
        first = _one(base, key)
    except errors.RuntimeFailure as exc:
        payload = {"ok": False, "returncode": 5, "operation": "wait_attribute",
                   "phase": "read", "attribute": key, "error": str(exc)}
        _wait_json(payload, as_json, str(exc))
        return 5 if as_json else (_raise_wait(str(exc)))
    except SystemExit as exc:
        payload = {"ok": False, "returncode": 5, "operation": "wait_attribute",
                   "phase": "read", "attribute": key, "error": str(exc)}
        _wait_json(payload, as_json, str(exc))
        return 5 if as_json else (_raise_wait(str(exc)))
    start = time.time()
    while time.time() - start < timeout:
        try:
            cur = _one(base, key)
        except (errors.RuntimeFailure, SystemExit) as exc:
            payload = {"ok": False, "returncode": 5, "operation": "wait_attribute",
                       "phase": "poll", "attribute": key, "error": str(exc)}
            _wait_json(payload, as_json, str(exc))
            return 5 if as_json else (_raise_wait(str(exc)))
        if not _same_value(str(first), str(cur)):
            elapsed = time.time() - start
            payload = {"ok": True, "returncode": 0, "operation": "wait_attribute",
                       "attribute": key, "before": first, "after": cur,
                       "elapsed_s": round(elapsed, 3), "changed": True}
            _wait_json(payload, as_json,
                       "%s 已变化: %s -> %s（%.2fs）" % (key, first, cur, elapsed))
            return 0
        time.sleep(interval)
    payload = {"ok": False, "returncode": 4, "operation": "wait_attribute",
               "phase": "timeout", "attribute": key, "value": first,
               "timeout_s": timeout, "changed": False}
    _wait_json(payload, as_json,
               "%s 在 %.1fs 内没有变化（仍为 %s）：采集或检测可能没在跑"
               % (key, timeout, first))
    return 4


def _raise_wait(message: str):
    raise SystemExit(message)


def attr_meta(url: str | None, comp: str) -> dict[str, dict]:
    """取某实例的属性类型/范围（平台原样返回，不做任何推断）。

    get-component-info 的 attrTypes / attrRanges 是唯一可信来源；
    读不到就返回空字典，调用方据此显示“无数据”。
    """
    return {
        name: {"type": item.get("type"), "range": item.get("range", "")}
        for name, item in component_info_data(url, comp).items()
    }


def _default_out(name: str, fmt: str) -> str:
    from . import paths

    d = os.path.join(paths.ROOT, ".screenshots")
    os.makedirs(d, exist_ok=True)
    safe = name.replace(":", "_").replace("/", "_").replace("\\", "_")
    return os.path.join(d, "%s.%s" % (safe, "jpg" if fmt.lower() == "jpg" else "bin"))


def log_size() -> int:
    """当天平台日志的字节数（取图前记一下，用来看这次请求产生了什么日志）。"""
    from . import paths
    p = paths.LOG_DIR / (time.strftime("%Y%m%d") + ".log")
    try:
        return p.stat().st_size
    except OSError:
        return 0


def image_log_reasons(since: int, limit: int = 6) -> list[str]:
    """取图返回空时，从平台日志里捞出这次请求的真实原因。

    实测 `get-component-image` 对“不是图像属性”和“有属性但没数据”都返回同样
    的空数组，区别只写在日志里：`WebApi_GetAttrImg:属性(...)不是图像属性` /
    `...图像数据为空`。把这些行原样给用户，比猜“可能没处理过图”有用得多。
    """
    import time as _time
    from . import paths
    p = paths.LOG_DIR / (_time.strftime("%Y%m%d") + ".log")
    try:
        raw = p.read_bytes()
    except OSError:
        return []
    text = raw[max(0, since):].decode("gbk", errors="replace")
    out = []
    for line in text.splitlines():
        if "GetAttrImg" in line:
            out.append(line.strip())
    return out[-limit:]


def fetch_images(url: str | None, attrs: list[str], fmt: str = "jpg") -> list[dict]:
    """取图像但不落盘，返回 [{attribute,data,width,height}]；无图返回空列表。"""
    base = _need_url(url)
    payload = {"attrNames": attrs, "outImgType": [fmt] * len(attrs)}
    _st, data, _ = _post(base + "get-component-image", payload, 10.0)
    if not isinstance(data, dict):
        raise errors.RuntimeFailure("get-component-image 响应不是对象")
    columns = ("attrNames", "imgData", "imgWidth", "imgHeight")
    for key in columns:
        if not isinstance(data.get(key), list):
            raise errors.RuntimeFailure("get-component-image 响应字段 %s 必须是数组" % key)
    names, datas, widths, heights = (data[key] for key in columns)
    if any(len(column) != len(names) for column in (datas, widths, heights)):
        raise errors.RuntimeFailure("get-component-image 响应数组长度不一致")
    out = []
    seen = set()
    for n, encoded, width, height in zip(names, datas, widths, heights):
        if not isinstance(n, str) or n not in attrs or n in seen:
            raise errors.RuntimeFailure("get-component-image 返回未请求或重复的属性: %s" % repr(n)[:200])
        seen.add(n)
        if not isinstance(encoded, str):
            raise errors.RuntimeFailure("get-component-image 的 %s 图像数据必须是 Base64 字符串" % n)
        try:
            raw = base64.b64decode(encoded, validate=True)
        except ValueError as exc:
            raise errors.RuntimeFailure("get-component-image 的 %s 图像 Base64 非法: %s" % (n, exc)) from exc
        if raw:
            dimensions = []
            for value in (width, height):
                if (isinstance(value, bool) or not isinstance(value, (int, str))
                        or not re.fullmatch(r"[0-9]+", str(value).strip())):
                    raise errors.RuntimeFailure("get-component-image 的 %s 图像尺寸必须是正整数" % n)
                try:
                    dimension = int(value)
                except ValueError as exc:
                    raise errors.RuntimeFailure("get-component-image 的 %s 图像尺寸非法" % n) from exc
                if dimension <= 0:
                    raise errors.RuntimeFailure("get-component-image 的 %s 图像尺寸必须是正整数" % n)
                dimensions.append(dimension)
            width, height = dimensions
        out.append({"attribute": n, "data": raw, "width": width, "height": height})
    return out


def image(url: str | None, attrs: list[str], fmt: str = "jpg", out: str | None = None,
          as_json: bool = False) -> int:
    """取检测器图像。fmt: jpg / MONO8 / ABGR32 / BGR24（实测本平台只支持 jpg）。"""
    base = _need_url(url)          # 只解析一次，避免无 URL 时重复发现端口
    log_before = log_size()
    frames = [f for f in fetch_images(base, attrs, fmt) if f["data"]]
    if not frames:
        lines = ["未取到图像：服务端返回空数组（fmt=%s）。" % fmt]
        for line in image_log_reasons(log_before):
            lines.append("  平台日志: " + line)
        lines += [
            "  - 本平台实测只支持 jpg；MONO8/ABGR32/BGR24 会返回空并记“不支持输出图像类型”。",
            "  - 若日志写“不是图像属性”：该属性只是选择参数（如 输出图像=初始图像）。",
            "  - 若日志写“图像数据为空”：先让相机送图，并确认 `总处理时间` > 0。",
        ]
        raise SystemExit("\n".join(lines))
    items = []
    for fr in frames:
        raw = fr["data"]
        path = out if (out and len(frames) == 1) else _default_out(fr["attribute"], fmt)
        if not os.path.isabs(path):
            path = os.path.abspath(path)
        with open(path, "wb") as f:
            f.write(raw)
        item = {"attribute": fr["attribute"], "path": path, "bytes": len(raw),
                "width": fr["width"], "height": fr["height"], "format": fmt}
        items.append(item)
        if not as_json:
            print("%-32s %sx%s  %d 字节  -> %s"
                  % (fr["attribute"], fr["width"] or "?", fr["height"] or "?", len(raw), path))
    if as_json:
        print(json.dumps({"count": len(items), "images": items}, ensure_ascii=False, indent=2))
    return 0


def cmd_exec(url: str | None, cmd: str) -> int:
    """通用命令通道：cmd 为 {"cmd":"...","params":{...}} 的 JSON 文本。"""
    base = _need_url(url)
    try:
        json.loads(cmd)
    except ValueError:
        raise SystemExit('cmd 必须是 JSON，例如 \'{"cmd":"test","params":{}}\'')
    _st, data, _ = _post(base + "execute-cmd-json", {"cmdJson": cmd}, 10.0)
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except ValueError:
            print(data)
            return 0
    print(json.dumps(data, ensure_ascii=False, indent=2))
    return 0
