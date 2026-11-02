# -*- coding: utf-8 -*-
"""MVP Web 属性接口（Com_dll/WebApi.dll 提供的 HTTP 服务）。

调用形状取自 文档/Agent开发接入与接口协议.md §11 与 WebApi/mvp-res/mvp-ui.js 消费者代码；
监听端口与 URL 前缀在静态文件中不可见，因此提供 `discover` 运行时探测：
只向 MVPlatform 进程自己监听的端口发只读的 get-components-list，命中即用。

接入顺序（协议 §11）：只读列举组件 → 只读读属性 → 在测试属性上验证写入。
"""
from __future__ import annotations

import json
import socket
import urllib.error
import urllib.request

# 路由 -> (请求体, 期望响应字段)，均来自 mvp-ui.js
ROUTES = {
    "get-components-list": ({"uiLevel": 1}, "compNames"),
    "get-component-info": ({"compName": "", "uiLevel": 1}, "compDescribe"),
    "get-attributes": ({"attrNames": []}, "attrVals"),
    "set-attributes": ({"attrNames": [], "attrVals": []}, None),
}

# jQuery $.post(str, JSON.stringify(...)) 默认发的是表单编码，但体内是裸 JSON；
# 服务端实现不可见，因此按序尝试两种 Content-Type，以第一个能解析出 JSON 的为准。
CONTENT_TYPES = (
    "application/x-www-form-urlencoded; charset=UTF-8",
    "application/json; charset=UTF-8",
)

PREFIXES = ("", "/mvp/", "/api/", "/webapi/")


def _post(url: str, payload: dict, timeout: float, expect_json: bool = True):
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    last = None
    for ct in CONTENT_TYPES:
        req = urllib.request.Request(url, data=body, method="POST")
        req.add_header("Content-Type", ct)
        req.add_header("Accept", "application/json, */*")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read()
                status = r.status
        except (urllib.error.URLError, socket.timeout, OSError) as e:
            last = e
            continue
        if not raw:
            if not expect_json:
                return status, None, ct
            last = ValueError("空响应")
            continue
        try:
            data = json.loads(raw.decode("utf-8", errors="replace"))
        except ValueError:
            if not expect_json:
                return status, raw, ct
            last = ValueError("响应不是 JSON: %r" % raw[:120])
            continue
        return status, data, ct
    raise last if last else RuntimeError("无响应")


def _candidates(ports: list[int]) -> list[str]:
    # base 一律以 "/" 结尾，便于直接拼路由
    out = []
    for p in ports:
        root = "http://127.0.0.1:%d" % p
        out.append(root + "/")
        for pre in PREFIXES:
            if pre:
                out.append(root + pre)
    return out


def listening_ports_of_mvp() -> list[int]:
    import psutil

    want = {"mvplatform", "mvp_console"}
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


def discover(timeout: float = 1.2, ports: list[int] | None = None) -> str:
    """探测 MVP 进程监听的 Web 接口，返回可用 base URL。"""
    if ports:
        cand_ports = sorted(set(ports))
    else:
        cand_ports = listening_ports_of_mvp()
        if not cand_ports:
            raise SystemExit(
                "未发现 MVPlatform 监听的端口。\n"
                "  - 请先启动 MVP，并在工程里加载并配置 WebApi 对应工厂（协议 §11 接入顺序）；\n"
                "  - 或用 --port 显式指定端口再试。")

    tried = []
    for url in _candidates(cand_ports):
        for route in ("get-components-list",):
            full = url + route
            tried.append(full)
            try:
                status, data, _ct = _post(full, ROUTES[route][0], timeout)
            except Exception:
                continue
            if isinstance(data, dict) and ROUTES[route][1] in data:
                print("发现 Web 接口: base=%s (Content-Type=%s)" % (url, _ct))
                print("组件数: %d" % len(data.get("compNames") or []))
                return url
            print("  %s -> HTTP %s，但缺少字段 %s，跳过" % (full, status, ROUTES[route][1]))
    raise SystemExit(
        "探测失败：监听端口 %s 上没有已知的 Web 路由。\n"
        "最常见原因是工程里尚未加载/启用 WebApi 对应工厂（服务端实现不可见，\n"
        "端口与 URL 前缀须运行时确认）。已试 %d 个地址，首几个: %s\n"
        "若已知端口可: mvpcli attr discover --port 8080"
        % (cand_ports, len(tried), "; ".join(tried[:4])))


def _need_url(url: str | None) -> str:
    if url:
        return url if url.endswith("/") else url + "/"
    return discover()


def components(url: str | None) -> int:
    base = _need_url(url)
    _st, data, _ct = _post(base + "get-components-list", ROUTES["get-components-list"][0], 3.0)
    names = (data or {}).get("compNames") or []
    for i, n in enumerate(names, 1):
        print("%4d  %s" % (i, n))
    print("共 %d 个组件" % len(names))
    return 0


def component_info(url: str | None, comp: str) -> int:
    base = _need_url(url)
    payload = dict(ROUTES["get-component-info"][0], compName=comp)
    _st, data, _ct = _post(base + "get-component-info", payload, 3.0)
    data = data or {}
    print("组件: %s" % comp)
    print("描述: %s" % data.get("compDescribe", ""))
    names = data.get("attrNames") or []
    vals = data.get("attrVals") or []
    types = data.get("attrTypes") or []
    ranges = data.get("attrRanges") or []
    for i, n in enumerate(names):
        v = vals[i] if i < len(vals) else ""
        t = types[i] if i < len(types) else ""
        r = ranges[i] if i < len(ranges) else ""
        extra = ("  [%s]%s" % (t, (" range=" + r) if r else "")) if (t or r) else ""
        print("  %-30s = %s%s" % (n, v, extra))
    return 0


def get_attrs(url: str | None, attrs: list[str]) -> int:
    base = _need_url(url)
    _st, data, _ct = _post(base + "get-attributes",
                           dict(ROUTES["get-attributes"][0], attrNames=attrs), 3.0)
    vals = (data or {}).get("attrVals") or []
    for i, a in enumerate(attrs):
        print("%s = %s" % (a, vals[i] if i < len(vals) else "<无返回>"))
    return 0


def set_attrs(url: str | None, pairs: list[str]) -> int:
    names, vals = [], []
    for p in pairs:
        if "=" not in p:
            raise SystemExit("格式应为 组件.属性=值，收到: %s" % p)
        n, v = p.split("=", 1)
        names.append(n)
        vals.append(v)
    base = _need_url(url)
    payload = dict(ROUTES["set-attributes"][0], attrNames=names, attrVals=vals)
    _st, data, _ct = _post(base + "set-attributes", payload, 3.0, expect_json=False)
    print("已提交 %d 个属性写入（服务端返回: %s）" % (len(names), data if data is not None else "空"))
    print("请用 `mvpcli attr get ...` 读回确认；协议 §11：错误码与批量原子性未被证明。")
    return 0
