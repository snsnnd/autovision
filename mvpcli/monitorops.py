# -*- coding: utf-8 -*-
"""QApp 外挂监控：只读采样 → 按 profile 判定偏离 → 追加记录。

设计约束（客户现场部署）：
- **不修改任何 QApp 文件**，只读 `log/`、进程信息和可选的 WebApi；
- 记录写在 `bin_win64/monitor/<日期>.jsonl`，原日志保持不变；
- profile 是普通 JSON，agent 可以直接改阈值，不需要改代码。
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
import time
from pathlib import Path

from . import paths

DEFAULT_PROFILE = {
    "interval_s": 5,
    "expect": {
        "process": ["MVP_QApp"],
        "data_silence_s": 60,
        "ng_rate_max": 0.3,
        # 空表示“尚未定义不合格的判定方式”：monitor 只提供数据，语义由 agent/现场决定
        "ng_values": [],
        "ng_regex": "",
        "log_patterns": ["错误", "异常", "超时", "不能找到", "失败", "拒绝"],
        "rss_mb_max": 3000,
        "webapi": True,
        "webapi_attrs": ["组件管理器.当前工程名称"],
        # 数值型指标（处理时间/错误计数等），由 agent 按现场组件名填：
        # [{"key":"图像检测器-3.处理时间","max":200,"level":"warn"}]
        "metrics": [],
    },
    # 自定义判定：指向相对 monitor/ 的 .py（stdin 收 snapshot，stdout 出 findings 数组）
    "hook": "",
}


def _dir() -> Path:
    d = paths.BIN / "monitor"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _profile_path() -> Path:
    return _dir() / "profile.json"


def _load_profile(path: str | None, as_json: bool = False) -> dict:
    p = Path(path) if path else _profile_path()
    prof = json.loads(json.dumps(DEFAULT_PROFILE))          # 深拷贝
    if p.exists():
        user = json.loads(p.read_text(encoding="utf-8-sig"))
        prof["interval_s"] = user.get("interval_s", prof["interval_s"])
        prof["hook"] = user.get("hook", prof.get("hook", ""))
        prof["expect"].update(user.get("expect") or {})
    else:
        message = "提示: 没有 profile（%s），使用内置默认值。可用 `qapp monitor init` 生成一份。" % p
        print(message, file=sys.stderr if as_json else sys.stdout)
    return prof


HOOK_EXAMPLE = '''# -*- coding: utf-8 -*-
"""自定义判定示例（monitor profile 里 hook 指向本文件即可生效）。

输入：stdin 一行 JSON，含 {"profile":..., "snapshot":...}
输出：stdout 一个 JSON 数组，元素形如
      {"rule":"my_rule","level":"warn","message":"...","evidence":"..."}
拿不到 snapshot 字段时返回 [] 即可，monitor 会忽略。
"""
import json
import sys


def judge(snap, prof):
    out = []
    data = snap.get("data") or {}
    results = data.get("results") or []
    # 例：最近 50 条里出现 3 次以上 "NG" 就报一条
    n = sum(1 for r in results[-50:] if str(r).strip().upper() == "NG")
    if n >= 3:
        out.append({"rule": "hook_ng_burst", "level": "warn",
                    "message": "最近 50 条出现 %d 次 NG" % n})
    return out


def main():
    payload = json.loads(sys.stdin.readline() or "{}")
    print(json.dumps(judge(payload.get("snapshot") or {}, payload.get("profile") or {}),
                     ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
'''


def init_profile(force: bool) -> int:
    p = _profile_path()
    if p.exists() and not force:
        print("已存在: %s（要覆盖加 --force）" % p)
        return 0
    p.write_text(json.dumps(DEFAULT_PROFILE, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    hook = _dir() / "hooks" / "example.py"
    hook.parent.mkdir(parents=True, exist_ok=True)
    if not hook.exists():
        hook.write_text(HOOK_EXAMPLE, encoding="utf-8")
        print("已写入示例判定脚本: %s" % hook)
    print("已写入 %s" % p)
    print("改完直接生效，不需要重启：下一次采样会重新读。")
    return 0


# ---------------------------------------------------------------- 采样
def _proc(names: list[str]) -> list[dict]:
    import psutil
    want = {n.lower().rsplit(".", 1)[0] for n in names}
    out = []
    for p in psutil.process_iter(["pid", "name", "memory_info"]):
        try:
            n = (p.info.get("name") or "").lower().rsplit(".", 1)[0]
            if n in want:
                mi = p.info.get("memory_info")
                out.append({"name": p.info["name"], "pid": p.info["pid"],
                            "rss_mb": round((mi.rss if mi else 0) / 1048576.0, 1)})
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return out


def _data_csv(date_dash: str) -> list[Path]:
    if not paths.LOG_DIR.is_dir():
        return []
    return sorted(p for p in paths.LOG_DIR.glob("*_%s.csv" % date_dash)
                  if not re.match(r"^\d{8}$", p.stem))


def _tail_lines(f: Path, max_lines: int = 2000, block: int = 65536) -> list[str]:
    """从文件尾部有界读取若干行，避免每 5 秒整份 CSV 解码拆分（C33）。"""
    with open(f, "rb") as fh:
        fh.seek(0, 2)
        pos = fh.tell()
        buf = b""
        while pos > 0 and buf.count(b"\n") <= max_lines:
            step = min(block, pos)
            pos -= step
            fh.seek(pos)
            buf = fh.read(step) + buf
    return buf.decode("gbk", errors="replace").splitlines()[-max_lines:]


def _data_snapshot(prof: dict, date_dash: str) -> dict:
    """数据保存组件的 csv = 生产心跳（时间,检测结果,位置,）。"""
    files = _data_csv(date_dash)
    if not files:
        return {"ok": False, "reason": "没有 %s 的数据保存 csv" % date_dash}
    f = files[-1]
    lines = _tail_lines(f)
    rows = []
    for ln in lines:
        cells = [c.strip() for c in ln.split(",")]
        m = re.match(r"^(\d{2}):(\d{2}):(\d{2})", cells[0]) if cells else None
        if not m:
            continue
        rows.append((int(m.group(1)), int(m.group(2)), int(m.group(3)),
                     cells[1] if len(cells) > 1 else ""))
    if not rows:
        return {"ok": False, "file": str(f), "reason": "文件里还没有数据行"}
    hh, mm, ss, last = rows[-1]
    now = time.localtime()
    last_dt = time.mktime((now.tm_year, now.tm_mon, now.tm_mday, hh, mm, ss, 0, 0, -1))
    gap = time.time() - last_dt
    if gap < -3600:          # 跨天：文件是昨天的
        gap += 86400
    recent = rows[-200:]
    return {"ok": True, "file": str(f), "rows": len(rows), "last": "%02d:%02d:%02d" % (hh, mm, ss),
            "gap_s": round(gap, 1), "recent": len(recent),
            "results": [str(r[3]) for r in recent],
            "samples": sorted({str(r[3]) for r in rows[-50:]})[:8]}


def _log_scan(prof: dict, date: str, offset: int | dict = 0) -> dict:
    p = paths.LOG_DIR / ("%s.log" % date)
    previous_identity = None
    if isinstance(offset, dict):
        previous_offset = offset.get("offset", 0)
        previous_identity = tuple(offset.get("identity") or ())
    else:
        previous_offset = offset
    try:
        previous_offset = max(0, int(previous_offset))
    except (TypeError, ValueError):
        previous_offset = 0
    if not p.is_file():
        return {"ok": False, "reason": "没有 %s.log" % date, "offset": previous_offset}
    stat = p.stat()
    size = stat.st_size
    # 仅比较长度无法识别“轮转后恰好同尺寸”的新文件；设备号+inode
    # 在同一日志路径被替换时会变化，旧偏移不能复用。size 仍保留用于
    # 截断/清空场景，以及兼容旧版只保存整数 offset 的状态。
    identity = (int(getattr(stat, "st_dev", 0)), int(getattr(stat, "st_ino", 0)))
    if previous_identity and previous_identity != identity:
        previous_offset = 0
    if previous_offset > size:  # 日志被清空/轮转：旧偏移已失效，重新从头看尾部
        previous_offset = 0
    offset = previous_offset
    start_tail = offset <= 0
    if start_tail:
        offset = max(0, size - 200 * 1024)      # 首次只看尾部 200KB
    with open(str(p), "rb") as fh:
        fh.seek(offset)
        text = fh.read().decode("gbk", errors="replace")
        new_off = fh.tell()
    pats = [re.compile(x) for x in (prof["expect"].get("log_patterns") or [])]
    lines = text.splitlines()
    if start_tail:
        lines = lines[-100:]        # 首次只看最近 100 行，避免把整天的历史报成“新增”
    hits = []
    for ln in lines:
        if any(pt.search(ln) for pt in pats):
            hits.append(ln.strip()[:220])
    return {"ok": True, "hits": hits, "offset": new_off,
            "identity": list(identity)}


def _web_snapshot(prof: dict) -> dict:
    exp = prof["expect"]
    if not exp.get("webapi"):
        return {"ok": True, "skipped": True}
    try:
        import urllib.request
        from . import attrops
        ports = attrops.listening_ports_of_mvp()
        # 不能假定最低端号就是 WebApi：逐个探测实际路由（C17）
        if ports:
            url = attrops.discover(timeout=1.0, ports=ports, verbose=False)
        else:
            url = attrops.base_of(attrops.DEFAULT_PORT)
        names = list(exp.get("webapi_attrs") or [])
        names += [str(m.get("key")) for m in (exp.get("metrics") or []) if m.get("key")]
        body = json.dumps(dict(attrops.ROUTES["get-attributes"], attrNames=names),
                          ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url + "get-attributes", data=body, method="POST")
        req.add_header("Content-Type", "application/json")
        with urllib.request.urlopen(req, timeout=2.0) as r:
            data = json.loads(r.read().decode("utf-8", errors="replace") or "{}")
        vals = data.get("attrVals") or []
        return {"ok": True, "port": int(url.split(":")[2].split("/")[0]),
                "values": {n: (vals[i] if i < len(vals) else None) for i, n in enumerate(names)}}
    except SystemExit as e:                   # attrops 的 discover 会 SystemExit
        return {"ok": False, "reason": str(e)[:200]}
    except Exception as e:
        return {"ok": False, "reason": "%s: %s" % (type(e).__name__, e)}


def sample(prof: dict, log_offset: int | dict = 0) -> dict:
    date = time.strftime("%Y%m%d")
    date_dash = "%s-%s-%s" % (date[:4], date[4:6], date[6:])
    return {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "date": date,
            "proc": _proc(prof["expect"].get("process") or []),
            "data": _data_snapshot(prof, date_dash),
            "log": _log_scan(prof, date, log_offset),
            "web": _web_snapshot(prof)}


def _print_ng_hint(prof: dict, d: dict) -> None:
    """把“数据长什么样”摆出来，判定标准留给 agent/现场填。"""
    if not d.get("ok") or not d.get("samples"):
        return
    print("  最近取值: %s" % ", ".join(d["samples"]))
    exp = prof["expect"]
    if not (exp.get("ng_values") or exp.get("ng_regex")):
        print("  NG 规则: 未定义（expect.ng_values / ng_regex 都为空），"
              "以上取值里哪个算不合格，写进 profile 即可。")


def peek(rows: int, as_json: bool) -> int:
    """把最近 N 条生产记录原样给出来，让 agent 自己决定什么叫异常。"""
    date = time.strftime("%Y%m%d")
    date_dash = "%s-%s-%s" % (date[:4], date[4:6], date[6:])
    files = _data_csv(date_dash)
    if not files:
        print("没有 %s 的数据保存 csv（目录 %s）" % (date_dash, paths.LOG_DIR))
        return 1
    f = files[-1]
    lines = f.read_bytes().decode("gbk", errors="replace").splitlines()
    out = []
    for ln in lines[-(rows + 1):]:
        cells = [c.strip() for c in ln.split(",")]
        if not cells or not re.match(r"^\d{2}:\d{2}:\d{2}", cells[0]):
            continue
        out.append({"time": cells[0], "result": cells[1] if len(cells) > 1 else "",
                    "rest": cells[2:]})
    if as_json:
        print(json.dumps({"file": str(f), "rows": out}, ensure_ascii=False, indent=2))
        return 0
    print("# %s  最近 %d 条" % (f.name, len(out)))
    for r in out:
        print("  %s  %-8s  %s" % (r["time"], r["result"], ",".join(r["rest"])))
    return 0


# ---------------------------------------------------------------- 判定
def evaluate(prof: dict, snap: dict) -> list[dict]:
    exp = prof["expect"]
    out: list[dict] = []

    def add(rule, level, message, evidence=""):
        out.append({"ts": snap["ts"], "rule": rule, "level": level,
                    "message": message, "evidence": evidence})

    want = [n for n in (exp.get("process") or []) if n]
    if want:
        # 列表里的每个程序都算必需（AND）：少一个就报，避免 QApp 挂了但
        # MVPlatform 还在时监控沉默（C16）。
        alive = {(p.get("name") or "").lower().rsplit(".", 1)[0] for p in snap["proc"]}
        missing = [n for n in want if n.lower().rsplit(".", 1)[0] not in alive]
        if missing:
            add("process_missing", "crit", "进程不在: %s" % ", ".join(missing))

    data = snap["data"]
    if snap["proc"]:
        if not data.get("ok"):
            add("data_source", "warn", "拿不到生产心跳: %s" % data.get("reason", "未知"))
        else:
            limit = float(exp.get("data_silence_s") or 0)
            if limit and data["gap_s"] > limit:
                add("data_silence", "crit",
                    "%.0f 秒没有新检测记录（阈值 %d 秒）" % (data["gap_s"], limit),
                    "最后一条 %s" % data["last"])
            if data["recent"] >= 20:
                ng_vals = {str(v).strip().upper() for v in (exp.get("ng_values") or [])}
                ng_rx = exp.get("ng_regex") or ""
                if ng_vals or ng_rx:
                    def _is_ng(v):
                        s = str(v).strip()
                        return s.upper() in ng_vals or bool(ng_rx and re.search(ng_rx, s))
                    ng_n = sum(1 for v in data["results"] if _is_ng(v))
                    rate = ng_n / float(data["recent"])
                    # 缺失/空串才用默认 1.0；数值 0 表示零容忍，不能被 or 替换掉
                    raw_max = exp.get("ng_rate_max")
                    rate_max = 1.0 if raw_max in (None, "") else float(raw_max)
                    if rate > rate_max:
                        add("ng_rate", "warn",
                            "最近 %d 条中 NG 占 %.0f%%（阈值 %.0f%%）"
                            % (data["recent"], rate * 100, rate_max * 100),
                            "结果取值: %s" % ", ".join(data["samples"]))

    log = snap["log"]
    if log.get("ok") and log.get("hits"):
        add("log_error", "warn", "平台日志新增 %d 条可疑行" % len(log["hits"]),
            log["hits"][-1])

    for p in snap["proc"]:
        if float(exp.get("rss_mb_max") or 0) and p["rss_mb"] > float(exp["rss_mb_max"]):
            add("memory", "warn", "%s 内存 %.0f MB（阈值 %d MB）"
                % (p["name"], p["rss_mb"], exp["rss_mb_max"]), "pid=%s" % p["pid"])

    web = snap["web"]
    if not web.get("ok"):
        add("webapi_down", "warn", "WebApi 读不到（内存态无法监控）: %s" % web.get("reason", ""))
    elif not web.get("skipped"):
        vals = web.get("values") or {}
        for m in (exp.get("metrics") or []):
            key = m.get("key")
            if not key or key not in vals:
                continue
            try:
                v = float(str(vals.get(key)).strip())
            except (TypeError, ValueError):
                continue
            limit = float(m.get("max") or 0)
            if limit and v > limit:
                add("metric", str(m.get("level") or "warn"),
                    "%s = %g 超过上限 %g" % (key, v, limit), "来源 WebApi")
    return out


def _decode_out(b: bytes) -> str:
    """hook 的输出协议固定为 UTF-8；不与平台 GBK 日志混用，避免合法 JSON 被解成乱码。"""
    if not b:
        return ""
    return b.decode("utf-8", errors="replace")


def _run_hook(prof: dict, snap: dict) -> list[dict]:
    """把整个快照交给 agent 写的判定脚本（子进程 + 超时），失败只降级为一条 warn。"""
    hook = (prof.get("hook") or "").strip()
    if not hook:
        return []
    p = Path(hook)
    if not p.is_absolute():
        p = _dir() / p
    ts = snap["ts"]

    def warn(rule, msg, ev=""):
        return [{"ts": ts, "rule": rule, "level": "warn", "message": msg, "evidence": ev}]

    if not p.is_file():
        return warn("hook_missing", "hook 脚本不存在: %s" % p)
    payload = json.dumps({"profile": prof, "snapshot": snap}, ensure_ascii=False).encode("utf-8")
    try:
        out = subprocess.run([sys.executable, str(p)], input=payload,
                             capture_output=True, timeout=15)
    except subprocess.TimeoutExpired:
        return warn("hook_timeout", "hook 超过 15 秒未返回: %s" % p.name)
    except Exception as e:
        return warn("hook_error", "hook 启动失败: %s" % e)
    text = _decode_out(out.stdout)
    try:
        items = json.loads(text.strip() or "[]")
    except ValueError:
        return warn("hook_bad_output", "hook 输出不是 JSON", text.strip()[:200])
    if not isinstance(items, list):
        return warn("hook_bad_output", "hook 输出必须是数组", text.strip()[:200])
    out_list = []
    for it in items:
        if not isinstance(it, dict) or not it.get("rule"):
            continue
        out_list.append({"ts": ts, "rule": str(it["rule"]),
                         "level": str(it.get("level") or "warn"),
                         "message": str(it.get("message") or ""),
                         "evidence": str(it.get("evidence") or "")})
    if out.returncode != 0 and not out_list:
        return warn("hook_failed", "hook 退出码 %d" % out.returncode,
                    _decode_out(out.stderr).strip()[:200])
    return out_list


# ---------------------------------------------------------------- 命令
def check(profile: str | None, as_json: bool) -> int:
    prof = _load_profile(profile, as_json=as_json)
    snap = sample(prof)
    findings = evaluate(prof, snap) + _run_hook(prof, snap)
    if as_json:
        print(json.dumps({"snapshot": snap, "findings": findings}, ensure_ascii=False, indent=2))
    else:
        print("# 采样 %s" % snap["ts"])
        print("  进程: %s" % (", ".join("%s(pid=%s,%.0fMB)" % (p["name"], p["pid"], p["rss_mb"])
                                        for p in snap["proc"]) or "无"))
        d = snap["data"]
        if d.get("ok"):
            print("  心跳: %s 静默 %.0fs，近 %d 条记录" % (d.get("last"), d.get("gap_s", 0),
                                                        d.get("recent", 0)))
        else:
            print("  心跳: %s" % d.get("reason"))
        _print_ng_hint(prof, d)
        w = snap["web"]
        print("  WebApi: %s" % ("ok %s" % w.get("values") if w.get("ok") and not w.get("skipped")
                                 else ("跳过" if w.get("skipped") else w.get("reason"))))
        if d.get("ok") and d.get("samples"):
            ngset = {str(v).strip().upper() for v in (prof["expect"].get("ng_values") or [])}
            if not ({s.strip().upper() for s in d["samples"]} & ngset):
                print("  提示: 这些取值都不在 expect.ng_values=%s 中；"
                      "若其中有“不合格”的标记，请把它加进 profile。"
                      % prof["expect"].get("ng_values"))
        print()
        if findings:
            for f in findings:
                print("[%s] %-16s %s" % (f["level"], f["rule"], f["message"]))
                if f["evidence"]:
                    print("     %s" % f["evidence"])
        else:
            print("OK 没有发现偏离")
    return 4 if any(f["level"] == "crit" for f in findings) else 0


def run(profile: str | None, interval: int, max_ticks: int) -> int:
    """持续监控；异常按 5 分钟冷却去重后追加到 monitor/<日期>.jsonl。"""
    path = _dir()
    seen: dict[str, float] = {}
    offsets: dict[str, dict] = {}       # 平台日志按日期保存文件身份+字节偏移，只算新增行
    tick = 0
    print("监控已启动。Ctrl+C 停止；记录目录 %s" % path)
    try:
        while max_ticks <= 0 or tick < max_ticks:
            prof = _load_profile(profile)        # 每轮重读，agent 改 profile 立即生效
            iv = interval or int(prof.get("interval_s") or 5)
            snap = sample(prof, offsets.get(snap_date := time.strftime("%Y%m%d"), 0))
            if snap["log"].get("ok"):
                offsets[snap["date"]] = {
                    "offset": int(snap["log"]["offset"]),
                    "identity": list(snap["log"].get("identity") or []),
                }
            findings = evaluate(prof, snap) + _run_hook(prof, snap)
            now = time.time()
            kept = []
            for f in findings:
                if now - seen.get(f["rule"], 0) > 300 or f["level"] == "crit":
                    seen[f["rule"]] = now
                    kept.append(f)
            if kept:
                out = path / ("%s.jsonl" % snap["date"])
                with open(str(out), "a", encoding="utf-8") as fh:
                    for f in kept:
                        fh.write(json.dumps(f, ensure_ascii=False) + "\n")
                for f in kept:
                    print("[%s] %-16s %s" % (f["level"], f["rule"], f["message"]))
            (path / "state.json").write_text(json.dumps(
                {"ts": snap["ts"], "proc": snap["proc"], "data": snap["data"],
                 "finding_count": len(findings)}, ensure_ascii=False, indent=2), encoding="utf-8")
            tick += 1
            time.sleep(iv)
    except KeyboardInterrupt:
        print("\n已停止。")
    return 0


def report(date: str | None, as_json: bool) -> int:
    d = (date or time.strftime("%Y%m%d")).replace("-", "")
    p = _dir() / ("%s.jsonl" % d)
    if not p.exists():
        print("没有 %s 的记录（%s）" % (d, p))
        return 0
    groups: dict[str, dict] = {}
    for ln in p.read_text(encoding="utf-8").splitlines():
        if not ln.strip():
            continue
        try:
            f = json.loads(ln)
        except ValueError:
            continue
        g = groups.setdefault(f["rule"], {"count": 0, "first": f["ts"], "last": f["ts"],
                                          "level": f["level"], "message": f["message"],
                                          "evidence": f.get("evidence", "")})
        g["count"] += 1
        g["last"] = f["ts"]
        g["message"] = f["message"]
    if as_json:
        print(json.dumps({"date": d, "groups": groups}, ensure_ascii=False, indent=2))
        return 0
    print("# %s  共 %d 类问题" % (d, len(groups)))
    for rule, g in sorted(groups.items(), key=lambda kv: kv[1]["count"], reverse=True):
        print("  %-16s %-5s %3d 次  %s → %s" % (rule, g["level"], g["count"], g["first"], g["last"]))
        print("       %s" % g["message"])
        if g["evidence"]:
            print("       证据: %s" % g["evidence"])
    return 0
