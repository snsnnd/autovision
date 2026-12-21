"""Connect-only Edge monitoring. The daemon owns sampling; the UI reads a bounded journal."""
from __future__ import annotations

import hashlib
import json
import math
import sqlite3
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

from . import host_client as hc
from .buffer_store import CollectorConfig, ConnectOnlyCollector, RingBufferStore
from .config import RuntimeConfig
from .errors import RuntimeFailure
from .domains.runtime import _CounterTracker, discover_image_source_counter
from .shm_bundle import discover_project_shm_names, normalize_shm_name

PROJECT = "组件管理器.当前工程名称"
STATE = "组件管理器.工作状态"
MAX_ROWS = 200_000
POLL_BATCH_SECONDS = 0.032
POLL_BATCH_ROWS = 24


def number(value):
    try:
        n = float(value)
        return n if math.isfinite(n) else None
    except (TypeError, ValueError, OverflowError):
        return None


def validate(config: dict) -> None:
    sources, groups = config["sources"], config["groups"]
    if not 1 <= len(sources) <= 16 or not 1 <= len(groups) <= 32:
        raise ValueError("请配置 1–16 个采集组和 1–32 个波形组")
    ids, rings, keys = set(), set(), set()
    units = {}
    for item in [*sources, *groups]:
        if not item["name"].strip() or not item["id"] or item["id"] in ids:
            raise ValueError("分组名称不能为空，标识不能重复")
        ids.add(item["id"])
    for source in sources:
        mode = source["mode"]
        if mode not in ("poll", "counter", "shm", "buffer"):
            raise ValueError("采集模式无效")
        if (
            isinstance(source["interval"], bool)
            or not isinstance(source["interval"], (int, float))
            or not math.isfinite(source["interval"])
            or not 1 <= source["interval"] <= 60000
            or not 1 <= len(source["metrics"]) <= 64
        ):
            raise ValueError("每组需 1–64 个指标，间隔 1–60000 ms")
        target = source["target"].strip()
        if mode == "counter" and target and "." not in target:
            raise ValueError("同步计数器格式为 组件.属性，留空自动发现")
        if mode in ("shm", "buffer"):
            if not target:
                raise ValueError("请指定共享内存名称或缓存相机 ID")
            if mode == "shm":
                ring = normalize_shm_name(target)
                if ring in rings:
                    raise ValueError("同一共享内存只能由一个采集组读取")
                rings.add(ring)
        capture_key = source.get("alarm_capture_key")
        if capture_key is not None:
            if not isinstance(capture_key, str):
                raise ValueError("超限抓图属性必须是字符串")
            capture_key = capture_key.strip()
            if capture_key and "." not in capture_key:
                raise ValueError("超限抓图属性需使用 组件.属性 格式")
        cooldown = source.get("alarm_capture_cooldown_ms", 1000)
        if (
            isinstance(cooldown, bool)
            or not isinstance(cooldown, (int, float))
            or not math.isfinite(cooldown)
            or not 100 <= cooldown <= 600000
        ):
            raise ValueError("超限抓图冷却需为 100–600000 ms")
        for metric in source["metrics"]:
            key = metric["key"]
            if not key.strip() or (mode in ("counter", "poll") and "." not in key):
                raise ValueError("请填写指标键，宿主属性需使用 组件.属性")
            if not metric["id"] or metric["id"] in units or (source["id"], key) in keys:
                raise ValueError("指标标识或组内属性重复")
            keys.add((source["id"], key))
            units[metric["id"]] = metric["unit"]
            lo, hi = metric.get("low"), metric.get("high")
            if any(x is not None and number(x) is None for x in (lo, hi)) or (
                lo is not None and hi is not None and float(lo) >= float(hi)
            ):
                raise ValueError("参考线必须是有效数值，下限应小于上限")
    for group in groups:
        refs = group["refs"]
        if not refs or not set(refs) <= units.keys() or len(set(refs)) != len(refs):
            raise ValueError(f"请检查波形组「{group['name']}」的指标选择")
        if group["overlay"] and len({units[key] for key in refs}) > 1:
            raise ValueError("叠加显示需要相同单位")


def project_dir(cfg, project):
    if not project.strip():
        raise ValueError("请先在本机设置绑定工程")
    return cfg.state_dir / "edge_monitor" / hashlib.sha256(project.encode()).hexdigest()


def load_config(cfg, project):
    path = project_dir(cfg, project) / "config.json"
    config = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {"sources": [], "groups": []}
    for source in config["sources"]:
        source.pop("transport", None)
    return config


def save_config(cfg, project, config):
    validate(config)
    config = {**config, "sources": [{k: v for k, v in s.items() if k != "transport"} for s in config["sources"]]}
    path = project_dir(cfg, project) / "config.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(config, ensure_ascii=False, allow_nan=False), encoding="utf-8")
    tmp.replace(path)
    if load_config(cfg, project) != config:
        raise RuntimeError("监测配置回读不一致")


def running_host_exe(cfg):
    """Resolve whichever configured host binary is currently running (GUI or Console)."""
    try:
        from . import win_ui
        for candidate in (cfg.exe_path, cfg.bin_dir / "MVP_Console.exe"):
            if win_ui.running_processes(candidate):
                return candidate
    except Exception:
        pass
    return cfg.exe_path


def schema(cfg, project, component):
    if component is not None:
        base = monitor_base(cfg, "auto")
        check_project(project, hc.get_attributes(base, [PROJECT]))
        if component:
            return {"attrs": list(hc.get_component_info(base, component)["by_name"])}
        discovery = discover_image_source_counter(base)
        return {
            "components": hc.get_components(base),
            "counter": discovery.get("key"),
            "counter_candidates": list(discovery.get("candidates") or []),
            "counter_reason": discovery.get("reason"),
        }
    cameras = {}
    for rec in RingBufferStore(cfg, project).list_records(limit=240)["records"]:
        cameras.setdefault(rec["camera_id"], set()).update(rec["metrics"])
    return {"cameras": {k: sorted(v) for k, v in cameras.items()},
            "rings": discover_project_shm_names(cfg, project)}


def check_project(project, attrs):
    actual = str(attrs.get(PROJECT) or "").strip()
    if not actual or Path(actual).name.removesuffix(".xml").casefold() != Path(project).name.removesuffix(".xml").casefold():
        raise ValueError(f"运行工程 {actual or '未知'} 与绑定工程 {project} 不匹配")


def monitor_base(cfg, transport="auto"):
    exe = running_host_exe(cfg)
    return hc.edge_base(exe, cfg, transport=transport)


def open_journal(path):
    db = sqlite3.connect(path, timeout=3)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA synchronous=NORMAL")
    db.execute("CREATE TABLE IF NOT EXISTS samples(id INTEGER PRIMARY KEY AUTOINCREMENT, body TEXT NOT NULL)")
    db.execute("CREATE TABLE IF NOT EXISTS cursors(source TEXT PRIMARY KEY, seq INTEGER NOT NULL)")
    return db


def read_rows(cfg, project, after=0, before=0, limit=500):
    path = project_dir(cfg, project) / "samples.db"
    if not path.exists():
        return {"rows": [], "more": False}
    limit = max(1, min(2000, limit))
    order = "ASC" if after else "DESC"
    with closing(sqlite3.connect(path)) as db:
        rows = db.execute(f"SELECT id,body FROM samples WHERE id>? AND id<? ORDER BY id {order} LIMIT ?",
                          (after, before or 2**63-1, limit+1)).fetchall()
    data = [{"id": i, **json.loads(body)} for i, body in rows[:limit]]
    return {"rows": data if after else data[::-1], "more": len(rows) > limit,
            "expired": bool(after and data and data[0]["id"] > after + 1)}


class Sampler:
    def __init__(self, cfg, project, source):
        self.cfg, self.project, self.source = cfg, project, source
        self.base = self.collector = None
        self.counter = _CounterTracker()
        self.target = source["target"].strip()
        self.last_seq = 0
        self.last_modified = None
        self.keys = [m["key"] for m in source["metrics"]]
        self.buffer = RingBufferStore(cfg, project) if source["mode"] == "buffer" else None
        self.session = time.time_ns()
        # Anchor to wall time once. On older Windows Python builds, successive
        # time.time() calls can be identical even several milliseconds apart.
        self._epoch_offset = time.time() - time.perf_counter()
        self.native_session = None
        self._burst = False
        self.parallel_reads = False
        self._extra_sessions = []
        self._pool = None
        self._verified_at = None
        self.next_due = None
        self._last_capture_at = 0.0
        self._capture_inflight = False

    def row(self, values, tag=None, rec=None):
        observation = self.counter.observe(tag) if tag is not None else None
        if self.source["mode"] == "counter" and not observation:
            return None
        rec = rec or {}
        numeric = {m["id"]: number(values.get(m["key"])) for m in self.source["metrics"]}
        alarms = {}
        for metric in self.source["metrics"]:
            value = numeric.get(metric["id"])
            if value is None:
                continue
            low, high = metric.get("low"), metric.get("high")
            if low is not None and value < float(low):
                alarms[metric["id"]] = "low"
            elif high is not None and value > float(high):
                alarms[metric["id"]] = "high"
        row = {"source": self.source["id"], "session": str(self.session),
               "ts": rec.get("captured_at") or (self._epoch_offset + time.perf_counter()),
               "counter": str(tag) if tag is not None else None,
               "gap": (observation or {}).get("counter_gap", 0),
               "reset": (observation or {}).get("counter_reset", False),
               "values": numeric,
               "image": rec.get("image_path"), "capture": rec.get("capture_id"),
               "sync": rec.get("sync_status") or self.source["mode"]}
        if alarms:
            row["alarm"] = True
            row["alarms"] = alarms
        return row

    def close_native_session(self) -> None:
        self._burst = False
        self._verified_at = None
        self.next_due = None
        self._last_capture_at = 0.0
        self._capture_inflight = False
        if self._pool is not None:
            self._pool.shutdown(wait=True)
            self._pool = None
        sessions = [self.native_session, *self._extra_sessions]
        self.native_session = None
        self._extra_sessions.clear()
        for session in sessions:
            if session is None:
                continue
            try:
                session.close()
            except Exception:
                pass

    def close(self) -> None:
        self.close_native_session()
        hc._close_keepalive()

    def _open_native(self):
        from .native_session import NativeSession
        session = NativeSession(self.cfg, serve_supported=True, local=False,
                                host=hc.nc.parse_native_host(self.base), timeout=5.0)
        opened = session.open()
        if self.native_session is None:
            capabilities = (opened.get("data") or {}).get("capabilities") or {}
            self._burst = capabilities.get("sample_burst") is True
        return session

    @staticmethod
    def _get_native(session, keys):
        data = session.request("get", keys=keys, timeout=5.0)["data"]
        values = data.get("values") if isinstance(data, dict) else None
        if not isinstance(values, dict):
            raise RuntimeFailure("原生 get 返回非法属性集合")
        return {k: None if values.get(k) is None else str(values[k]) for k in keys}

    def _native_values(self, keys):
        """The SDK reads one key per round trip, even in a single get request."""
        if self.native_session is None:
            self.native_session = self._open_native()
        if self.parallel_reads and len(keys) >= 3:
            try:
                if self._pool is None:
                    for _ in range(2):
                        self._extra_sessions.append(self._open_native())
                    self._pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="edge-read")
                # Parallelize only metric reads; the guard uses the primary session.
                futures = [self._pool.submit(self._get_native, session, keys[i::3])
                           for i, session in enumerate(self._extra_sessions)]
                values = self._get_native(self.native_session, keys[2::3])
                for future in futures:
                    values.update(future.result())
                return values
            except Exception:
                # Discard the whole batch. Never splice in a new connection
                # between its opening and closing checks.
                self.parallel_reads = False
                self.close_native_session()
                raise
        return self._get_native(self.native_session, keys)

    def _check_host(self, values):
        check_project(self.project, values)
        if not hc.work_state_is_running(values.get(STATE)):
            raise ValueError("等待宿主运行")

    def _poll_native_batch(self, stop):
        # A successful closing check can also open the next contiguous batch.
        # Consume it up front so no exception can leave a reusable stale guard.
        verified_at, self._verified_at = self._verified_at, None
        if verified_at is None or time.perf_counter() - verified_at > .005:
            self._check_host(self._native_values([PROJECT, STATE]))
        interval = self.source["interval"] / 1000
        if self._burst and interval == .001 and len(self.keys) == 1 and not stop.is_set():
            # One pipe round trip for the whole window, timestamps taken in
            # the worker immediately after each actual SDK read.
            key = self.keys[0]
            data = self.native_session.request("sample.burst", key=key, timeout=5.0)["data"]
            self._check_host(self._native_values([PROJECT, STATE]))
            samples = data.get("samples")
            if not isinstance(samples, list) or not 1 <= len(samples) <= POLL_BATCH_ROWS:
                raise RuntimeFailure("原生采样批次大小异常")
            rows = []
            for ts, value in samples:
                if type(ts) is not int or ts <= 0 or (rows and ts / 1e6 <= rows[-1]["ts"]):
                    raise RuntimeFailure("原生采样时间戳异常")
                rows.append(self.row({key: value}, rec={"captured_at": ts / 1e6}))
            self._verified_at = time.perf_counter()
            return rows
        deadline = time.perf_counter() + POLL_BATCH_SECONDS
        rows = []
        while not stop.is_set():
            now = time.perf_counter()
            if rows and now >= deadline:
                break
            self.next_due = now + interval
            values = self._native_values(self.keys)
            rows.append(self.row(values))
            if len(rows) >= POLL_BATCH_ROWS or self.next_due >= deadline:
                break
            delay = self.next_due - time.perf_counter()
            if delay > 0:
                time.sleep(delay)
        if rows:
            self._check_host(self._native_values([PROJECT, STATE]))
            self._verified_at = time.perf_counter()
        return rows

    def poll(self, stop=None):
        mode = self.source["mode"]
        if mode in ("buffer", "shm"):
            if self.buffer:
                if not self.buffer.index_path.exists():
                    return []
                modified = self.buffer.index_path.stat().st_mtime_ns
                if modified == self.last_modified:
                    return []
                records = self.buffer.list_records(camera_id=self.target, limit=0, newest_first=False)["records"]
                self.last_modified = modified
            else:
                if not self.collector:
                    self.collector = ConnectOnlyCollector(self.cfg, CollectorConfig(
                        project=self.project, shm_names=[self.target]))
                records = self.collector._ingest_shm()
            rows = []
            for rec in records:
                if rec["seq"] > self.last_seq:
                    rows.append(self.row(rec["metrics"], rec.get("source_sequence"), rec))
                    self.last_seq = rec["seq"]
            return rows
        if not self.base:
            self.base = monitor_base(self.cfg)
            self.owner = running_host_exe(self.cfg)
        if (mode == "poll" and self.source["interval"] <= 10 and hc.nc.is_native_url(self.base)
                and PROJECT not in self.keys and STATE not in self.keys):
            return self._poll_native_batch(stop if stop is not None else threading.Event())
        if mode == "counter" and not self.target:
            self.target = discover_image_source_counter(self.base).get("key") or ""
            if not self.target:
                raise ValueError("未找到同步计数器，请手动指定")
        keys = [PROJECT, STATE, *self.keys]
        if mode == "counter":
            keys.append(self.target)
        read_keys = list(dict.fromkeys(keys))
        if hc.nc.is_native_url(self.base):
            values = self._native_values(read_keys)
        else:
            token = hc.monitor_owner.set(self.owner)
            try:
                values = hc.get_attributes_partial(self.base, read_keys, keepalive=True)["values"]
            finally:
                hc.monitor_owner.reset(token)
        self._check_host(values)
        tag = values.get(self.target) if mode == "counter" else None
        if mode == "counter" and not str(tag if tag is not None else "").strip():
            raise ValueError("同步计数器不可读")
        row = self.row(values, tag)
        return [row] if row else []


def _capture_alarm_image(cfg, project, sampler, sample_id, capture_key, image_path, capture_id):
    """Best-effort async snapshot triggered by an out-of-range sample."""
    base = sampler.base
    try:
        if not base:
            base = monitor_base(cfg)
        image = hc.get_image(base, capture_key, out_fmt="jpg")
        if image is None or not image.raw_bytes:
            raise RuntimeFailure(f"宿主未返回超限抓图: {capture_key}")
        image_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = image_path.with_suffix(".tmp")
        tmp.write_bytes(image.raw_bytes)
        tmp.replace(image_path)
    except Exception as exc:
        try:
            db_path = project_dir(cfg, project) / "samples.db"
            with closing(sqlite3.connect(db_path, timeout=3)) as db:
                row = db.execute("SELECT body FROM samples WHERE id=?", (sample_id,)).fetchone()
                if row:
                    body = json.loads(row[0])
                    if body.get("capture") == capture_id:
                        body.pop("image", None)
                        body.pop("capture", None)
                        body["capture_error"] = str(exc)[:200]
                        with db:
                            db.execute(
                                "UPDATE samples SET body=? WHERE id=?",
                                (json.dumps(body, ensure_ascii=False), sample_id),
                            )
        except Exception:
            pass
    finally:
        sampler._capture_inflight = False


class MonitorService:
    """One active project per daemon, one interruptible loop per configured source."""
    def __init__(self, cfg: RuntimeConfig):
        self.cfg = cfg
        self.marker = cfg.state_dir / "edge_monitor" / "active.json"
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.threads = []
        self.project = ""
        self.stats = {}
        self.error = ""

    def status(self):
        return {"project": self.project, "running": any(t.is_alive() for t in self.threads),
                "stopping": self.stop.is_set(), "stats": self.stats.copy(), "error": self.error}

    def restore(self):
        if self.marker.exists():
            try:
                self.control("start", json.loads(self.marker.read_text(encoding="utf-8")))
            except Exception as exc:
                self.error = str(exc)

    def control(self, action, project):
        with self.lock:
            if action == "stop":
                if self.status()["running"] and self.project != project:
                    raise ValueError(f"当前采集工程为 {self.project}，请核对后重试")
                self.marker.unlink(missing_ok=True)
                self.shutdown()
            elif action == "start":
                if self.status()["running"]:
                    raise ValueError(f"工程 {self.project} 已有采集任务")
                config = load_config(self.cfg, project)
                validate(config)
                with closing(open_journal(project_dir(self.cfg, project) / "samples.db")):
                    pass
                self.stop.clear()
                self.project, self.stats, self.error = project, {}, ""
                # At most two additional connections per daemon. Keep counter reads ordered.
                fast = next((s for s in config["sources"] if s["mode"] == "poll"
                             and s["interval"] <= 4 and len(s["metrics"]) >= 3), None)
                self.threads = [threading.Thread(target=self._run, args=(source, source is fast), daemon=True,
                                                 name="edge-monitor-" + source["id"]) for source in config["sources"]]
                tmp = self.marker.with_suffix(".tmp")
                tmp.write_text(json.dumps(project), encoding="utf-8")
                tmp.replace(self.marker)
                for thread in self.threads:
                    thread.start()
            return self.status()

    def shutdown(self):
        self.stop.set()
        deadline = time.monotonic() + 2
        for thread in self.threads:
            thread.join(max(0, deadline - time.monotonic()))

    def _run(self, source, parallel_reads=False):
        sid = source["id"]
        sampler = Sampler(self.cfg, self.project, source)
        sampler.parallel_reads = parallel_reads
        recent = deque(maxlen=501)
        next_summary = 0
        http_due = None
        stats = {"count": 0, "gaps": 0, "resets": 0, "missing": 0, "alarms": 0}
        try:
            with closing(open_journal(project_dir(self.cfg, self.project) / "samples.db")) as db:
                if sampler.buffer:
                    cursor = db.execute("SELECT seq FROM cursors WHERE source=?", (sid,)).fetchone()
                    sampler.last_seq = cursor[0] if cursor else 0
                while not self.stop.is_set():
                    # Python 3.11 on Windows uses 15.625 ms ticks for monotonic().
                    start = time.perf_counter()
                    try:
                        rows = sampler.poll(self.stop)
                        if rows:
                            capture_job = None
                            with db:
                                db.executemany("INSERT INTO samples(body) VALUES(?)",
                                               [(json.dumps(row, ensure_ascii=False),) for row in rows])
                                last = db.execute("SELECT last_insert_rowid()").fetchone()[0]
                                if sampler.buffer:
                                    db.execute("INSERT OR REPLACE INTO cursors VALUES(?,?)", (sid, sampler.last_seq))
                                if last % 512 < len(rows):
                                    db.execute("DELETE FROM samples WHERE id<=?", (last - MAX_ROWS,))
                                capture_key = str(source.get("alarm_capture_key") or "").strip()
                                if (
                                    capture_key
                                    and source["mode"] in ("poll", "counter")
                                    and not sampler._capture_inflight
                                ):
                                    cooldown_ms = float(source.get("alarm_capture_cooldown_ms", 1000))
                                    now_mono = time.monotonic()
                                    if (
                                        sampler._last_capture_at == 0.0
                                        or now_mono - sampler._last_capture_at >= cooldown_ms / 1000.0
                                    ):
                                        alarm_index = next(
                                            (i for i, r in enumerate(rows) if r.get("alarm")), None,
                                        )
                                        if alarm_index is not None:
                                            sample_id = last - len(rows) + 1 + alarm_index
                                            capture_id = hashlib.sha256(
                                                f"{sampler.session}:{sample_id}:{now_mono}".encode()
                                            ).hexdigest()[:16]
                                            image_path = project_dir(self.cfg, self.project) / "captures" / f"{capture_id}.jpg"
                                            row = rows[alarm_index]
                                            row["image"] = str(image_path)
                                            row["capture"] = capture_id
                                            db.execute(
                                                "UPDATE samples SET body=? WHERE id=?",
                                                (json.dumps(row, ensure_ascii=False), sample_id),
                                            )
                                            sampler._last_capture_at = now_mono
                                            sampler._capture_inflight = True
                                            capture_job = (
                                                sample_id, capture_key, image_path, capture_id,
                                            )
                            if capture_job is not None:
                                try:
                                    threading.Thread(
                                        target=_capture_alarm_image,
                                        args=(self.cfg, self.project, sampler, *capture_job),
                                        daemon=True,
                                        name="edge-monitor-capture",
                                    ).start()
                                except Exception:
                                    sampler._capture_inflight = False
                            stats["count"] += len(rows)
                            stats["gaps"] += sum(r["gap"] for r in rows)
                            stats["resets"] += sum(r["reset"] for r in rows)
                            stats["missing"] += sum(v is None for r in rows for v in r["values"].values())
                            stats["alarms"] += sum(1 for r in rows if r.get("alarm"))
                            if capture_job is not None:
                                stats["captures"] = stats.get("captures", 0) + 1
                            stats["last"] = rows[-1]["ts"]
                            if source["mode"] == "poll":
                                recent.extend(row["ts"] for row in rows)
                                if len(recent) >= 2 and start >= next_summary:
                                    stats["interval_ms"] = 1000 * (recent[-1] - recent[0]) / (len(recent) - 1)
                                    periods = sorted((b - a) * 1000 for a, b in zip(recent, list(recent)[1:]))
                                    stats["p95_ms"] = periods[math.ceil(.95 * len(periods)) - 1]
                                    next_summary = start + .5
                        stats.update(error="", target=sampler.target)
                        if sampler.base:
                            stats["transport"] = "native" if hc.nc.is_native_url(sampler.base) else "http"
                        # Native reads and journal commits already consume part (or all)
                        # of the requested period. Avoid another Windows timer tick on overrun.
                        period = source["interval"] / 1000
                        due = sampler.next_due or (start + period)
                        if stats.get("transport") == "http" and source["mode"] == "poll" and period <= .010:
                            # Absolute cadence prevents Windows sleep overshoot
                            # accumulating; never replay missed periods in a burst.
                            http_due = (http_due or start) + period
                            due = http_due = max(http_due, time.perf_counter())
                        delay = due - time.perf_counter()
                    except sqlite3.Error:
                        raise
                    except Exception as exc:
                        sampler.base = None
                        sampler.close()
                        sampler.session = time.time_ns()
                        recent.clear()
                        stats.pop("interval_ms", None)
                        stats.pop("p95_ms", None)
                        stats.pop("transport", None)
                        http_due = None
                        next_summary = 0
                        stats["error"] = str(exc)
                        delay = 2
                    self.stats[sid] = stats.copy()
                    if 0 < delay <= .010:
                        # Windows sleep uses a high-resolution timer; Event.wait rounds up.
                        time.sleep(delay)
                    elif delay > 0:
                        self.stop.wait(delay)
        except Exception as exc:
            self.stats[sid] = {**stats, "error": str(exc)}
        finally:
            sampler.close()
            if sampler.collector:
                sampler.collector.close()
