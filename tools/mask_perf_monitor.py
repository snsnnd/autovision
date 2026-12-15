from __future__ import annotations

import argparse
import csv
import io
import json
import math
import queue
import re
import statistics
import sys
import threading
import time
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PIL import Image, ImageDraw, ImageFont  # noqa: E402
from vision_cli import cli  # noqa: E402
from vision_cli.domains import runtime as runtime_domain  # noqa: E402

DEFAULT_BIN_DIR = Path(r"D:\vision_work\bin_win64-MASK-TEST")
DEFAULT_PROJECT_DIR = DEFAULT_BIN_DIR / "Project"
DEFAULT_PROJECT = "MASK"
DEFAULT_COMPONENT = "AI算法工具-18"
DEFAULT_ATTRIBUTE = "处理时间(us)"
DEFAULT_COUNTER = ""
DEFAULT_PORT = 80
DEFAULT_TRANSPORT = "auto"
DEFAULT_INTERVAL = 0.05
DEFAULT_WARMUP_FRAMES = 5
DEFAULT_PASSIVE = True
TIME_ATTR_CANDIDATES = ("处理时间属性", "处理时间(us)", "处理时间", "总处理时间")
COUNTER_ATTR_CANDIDATES = ("检测总数", "处理帧数", "发送帧数", "帧数", "处理计数", "当前帧")
COUNTER_COMPONENT_HINTS = ("检测结果综合-8", "图像检测器-4", "检测结果综合-30")
CONFIG_FILENAME = "mask_perf_config.json"


def _app_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return ROOT / ".state" / "mask_perf_monitor"


def _config_path() -> Path:
    return _app_dir() / CONFIG_FILENAME


def load_saved_config() -> dict[str, Any]:
    path = _config_path()
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_config(values: dict[str, Any]) -> Path:
    path = _config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(values, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


class MetricConfig:
    def __init__(self, metric_key: str, component: str, attribute: str, label: str, unit: str = "") -> None:
        self.metric_key = metric_key
        self.component = component
        self.attribute = attribute
        self.label = label
        self.unit = unit

    def as_dict(self) -> dict[str, str]:
        return {
            "metric_key": self.metric_key,
            "component": self.component,
            "attribute": self.attribute,
            "label": self.label,
            "unit": self.unit,
        }


def normalize_metric_configs(values: dict[str, Any] | None = None, options: argparse.Namespace | None = None) -> list[MetricConfig]:
    """Load the new metric list while accepting the original flat config."""
    values = values or {}
    raw = values.get("metrics")
    if not isinstance(raw, list) and options is not None:
        raw = getattr(options, "metrics", None)
    result: list[MetricConfig] = []
    if isinstance(raw, list):
        for item in raw:
            if not isinstance(item, dict):
                continue
            component = str(item.get("component") or "").strip()
            attribute = str(item.get("attribute") or "").strip()
            key = str(item.get("metric_key") or "").strip() or (
                f"{component}.{attribute}" if component and attribute else ""
            )
            if not component and "." in key:
                component, attribute = key.rsplit(".", 1)
            if not component or not attribute:
                continue
            result.append(MetricConfig(
                metric_key=key or f"{component}.{attribute}",
                component=component,
                attribute=attribute,
                label=str(item.get("label") or attribute),
                unit=str(item.get("unit") or ""),
            ))
    if not result:
        component = str(values.get("component") or getattr(options, "component", DEFAULT_COMPONENT)).strip()
        attribute = str(values.get("attribute") or getattr(options, "attribute", None) or DEFAULT_ATTRIBUTE).strip()
        result = [MetricConfig(f"{component}.{attribute}", component, attribute, attribute)]
    unique: list[MetricConfig] = []
    seen: set[str] = set()
    for metric in result:
        if metric.metric_key not in seen:
            unique.append(metric)
            seen.add(metric.metric_key)
    return unique


class CliCallError(RuntimeError):
    def __init__(self, message: str, *, payload: dict[str, Any] | None = None):
        super().__init__(message)
        self.payload = payload or {}


def invoke_cli(
    args: list[str],
    *,
    bin_dir: Path,
    project_dir: Path,
    state_dir: Path,
) -> dict[str, Any]:
    cli_args = [
        "--bin-dir",
        str(bin_dir),
        "--project-dir",
        str(project_dir),
        "--state-dir",
        str(state_dir),
        "--no-elevate",
        "--json",
        *args,
    ]
    stdout = io.StringIO()
    stderr = io.StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        return_code = cli.main(cli_args)
    raw = stdout.getvalue().strip()
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        detail = stderr.getvalue().strip() or raw[-500:]
        raise CliCallError(f"CLI 返回无法解析的 JSON: {detail}") from exc
    if not isinstance(payload, dict):
        raise CliCallError("CLI 返回不是 JSON 对象")
    if return_code != 0 or not payload.get("ok", False):
        raise CliCallError(str(payload.get("error") or f"CLI 失败，退出码 {return_code}"), payload=payload)
    return payload


def resolve_transport_base(options: argparse.Namespace) -> str:
    """Resolve the runtime base for ``auto`` (native-first), ``native`` or ``http``.

    ``auto`` uses the same native-first/HTTP-fallback discovery as the CLI.
    Explicit ``http`` keeps the legacy ``url`` behavior; explicit ``native``
    pins port 18066.  The URL field is only a fallback/override, not a forced
    WebApi choice when transport is auto.
    """
    from vision_cli import host_client as hc
    from vision_cli.config import RuntimeConfig

    transport = str(getattr(options, "transport", DEFAULT_TRANSPORT) or DEFAULT_TRANSPORT).strip().lower()
    if transport == "http":
        return str(getattr(options, "url", "") or f"http://127.0.0.1:{options.port}/mvp/")
    if transport == "native":
        return "native://127.0.0.1:18066"
    cfg = RuntimeConfig.load(
        bin_dir=options.bin_dir,
        project_dir=options.project_dir,
        state_dir=options.state_dir,
    )
    return str(hc.discover_base(cfg.exe_path, cfg=cfg))


def choose_time_attribute(attributes: list[dict[str, Any]]) -> str:
    names = [str(row.get("name") or "") for row in attributes]
    for candidate in TIME_ATTR_CANDIDATES:
        if candidate in names:
            return candidate
    matches = [name for name in names if "处理时间" in name or "总处理时间" in name]
    if matches:
        return next((name for name in matches if "(us)" in name), matches[0])
    raise ValueError("目标组件运行时没有发现可用的处理时间属性，请填写目标属性")


def choose_counter_attribute(attributes: list[dict[str, Any]]) -> str | None:
    names = {str(row.get("name") or "") for row in attributes}
    for candidate in COUNTER_ATTR_CANDIDATES:
        if candidate in names:
            return candidate
    return None


def parse_number(value: Any) -> float | None:
    try:
        number = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def parse_counter(value: Any) -> int | None:
    number = parse_number(value)
    if number is None or not number.is_integer():
        return None
    return int(number)


def summarize(samples: list[dict[str, Any]]) -> dict[str, Any]:
    values = [float(row["processing_time_us"]) for row in samples]
    if not values:
        return {"count": 0, "min_us": None, "max_us": None, "mean_us": None, "sd_us": None, "p95_us": None}
    ordered = sorted(values)
    p95_index = min(len(ordered) - 1, max(0, math.ceil(len(ordered) * 0.95) - 1))
    return {
        "count": len(values),
        "min_us": round(min(values), 3),
        "max_us": round(max(values), 3),
        "mean_us": round(statistics.fmean(values), 3),
        "sd_us": round(statistics.pstdev(values), 3) if len(values) > 1 else 0.0,
        "p95_us": round(ordered[p95_index], 3),
    }


def _font(size: int, bold: bool = False) -> ImageFont.ImageFont:
    candidates = [
        Path(r"C:\\Windows\\Fonts\\msyhbd.ttc" if bold else r"C:\\Windows\\Fonts\\msyh.ttc"),
        Path(r"C:\\Windows\\Fonts\\simhei.ttf"),
        Path(r"C:\\Windows\\Fonts\\arial.ttf"),
    ]
    for path in candidates:
        try:
            if path.is_file():
                return ImageFont.truetype(str(path), size)
        except OSError:
            continue
    return ImageFont.load_default()


def _unicode_font_available() -> bool:
    return any(
        Path(path).is_file()
        for path in (
            r"C:\\Windows\\Fonts\\msyh.ttc",
            r"C:\\Windows\\Fonts\\msyhbd.ttc",
            r"C:\\Windows\\Fonts\\simhei.ttf",
        )
    )


def render_png(path: Path, samples: list[dict[str, Any]], summary_data: dict[str, Any], title: str) -> None:
    width, height = 1600, 900
    bg = (19, 24, 32)
    image = Image.new("RGB", (width, height), bg)
    draw = ImageDraw.Draw(image)
    unicode_ok = _unicode_font_available()
    title = title if unicode_ok else "Runtime attribute waveform"
    time_label = "属性值" if unicode_ok else "Metric value"
    no_data_label = "没有采集到有效帧" if unicode_ok else "No valid frames collected"
    title_font = _font(30, bold=True)
    body_font = _font(20)
    small_font = _font(16)
    draw.text((45, 28), title, fill=(238, 242, 247), font=title_font)
    stats = (
        f"n={summary_data['count']}    mean={summary_data['mean_us']} us    "
        f"p95={summary_data['p95_us']} us    min={summary_data['min_us']} us    max={summary_data['max_us']} us"
    )
    draw.text((48, 78), stats, fill=(169, 185, 201), font=body_font)

    left, top, right, bottom = 90, 145, width - 55, height - 70
    draw.rectangle((left, top, right, bottom), outline=(83, 101, 119), width=2)
    if not samples:
        draw.text((left + 35, top + 35), no_data_label, fill=(255, 180, 100), font=body_font)
        image.save(path, format="PNG")
        return

    values = [float(row["processing_time_us"]) for row in samples]
    low, high = min(values), max(values)
    if math.isclose(low, high):
        pad = max(abs(high) * 0.1, 1.0)
    else:
        pad = (high - low) * 0.08
    low -= pad
    high += pad
    for step in range(6):
        y = top + (bottom - top) * step / 5
        value = high - (high - low) * step / 5
        draw.line((left, y, right, y), fill=(43, 53, 65), width=1)
        draw.text((8, y - 10), f"{value:.1f}", fill=(164, 178, 191), font=small_font)
    draw.text((left, bottom + 14), "Frame index", fill=(164, 178, 191), font=small_font)
    draw.text((left - 5, top - 31), time_label, fill=(164, 178, 191), font=small_font)

    max_plot_points = right - left
    stride = max(1, math.ceil(len(values) / max_plot_points))
    plotted = values[::stride]
    if len(values) > 1 and plotted[-1] != values[-1]:
        plotted.append(values[-1])
    points: list[tuple[float, float]] = []
    for index, value in enumerate(plotted):
        x = left + (right - left) * index / max(1, len(plotted) - 1)
        y = bottom - (value - low) / max(high - low, 1e-9) * (bottom - top)
        points.append((x, y))
    if len(points) >= 2:
        draw.line(points, fill=(52, 211, 153), width=3, joint="curve")
    else:
        x, y = points[0]
        draw.ellipse((x - 4, y - 4, x + 4, y + 4), fill=(52, 211, 153))
    image.save(path, format="PNG")


def _safe_report_prefix(value: Any) -> str:
    prefix = re.sub(r"[^0-9A-Za-z一-龥._-]+", "_", str(value or "").strip()).strip("._")
    return prefix[:80] or "mask_ai_performance"


def write_report(
    output_dir: Path,
    *,
    metadata: dict[str, Any],
    samples: list[dict[str, Any]],
    errors: list[str],
    discarded_samples: list[dict[str, Any]] | None = None,
    report_prefix: str | None = None,
) -> dict[str, str]:
    output_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    stem = f"{_safe_report_prefix(report_prefix)}_{stamp}"
    summary_data = summarize(samples) if samples and all("processing_time_us" in row for row in samples) else summarize_generic(samples)
    csv_path = output_dir / f"{stem}.csv"
    json_path = output_dir / f"{stem}.json"
    with csv_path.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(["frame_index", "counter", "metric_key", "value", "processing_time_us", "observed_at", "counter_gap"])
        for row in samples:
            writer.writerow([
                row["frame_index"],
                row.get("counter", ""),
                row.get("metric_key", ""),
                row.get("value", row.get("processing_time_us", "")),
                row.get("processing_time_us", ""),
                row["observed_at"],
                row.get("counter_gap", 0),
            ])
    payload = {
        **metadata,
        "finished_at": datetime.now().isoformat(timespec="seconds"),
        "summary": summary_data,
        "samples": samples,
        "discarded_samples": discarded_samples or [],
        "errors": errors,
        "artifacts": {"csv": str(csv_path), "json": str(json_path)},
    }
    json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"csv": str(csv_path), "json": str(json_path)}


def write_multi_report(
    output_dir: Path,
    *,
    metadata: dict[str, Any],
    metric_configs: list[MetricConfig],
    series: dict[str, list[dict[str, Any]]],
    discarded_by_metric: dict[str, list[dict[str, Any]]],
    errors: list[str],
) -> dict[str, Any]:
    """Write the legacy primary report plus per-metric artifacts and a metrics map."""
    primary_key = str(metadata.get("primary_metric_key") or metric_configs[0].metric_key)
    primary = next((metric for metric in metric_configs if metric.metric_key == primary_key), metric_configs[0])
    artifacts = write_report(
        output_dir,
        metadata=metadata,
        samples=series.get(primary.metric_key, []),
        errors=errors,
        discarded_samples=discarded_by_metric.get(primary.metric_key, []),
        report_prefix=metadata.get("report_prefix"),
    )
    metrics_payload: dict[str, Any] = {}
    for metric in metric_configs:
        samples = series.get(metric.metric_key, [])
        discarded = discarded_by_metric.get(metric.metric_key, [])
        summary = summarize(samples) if samples and all("processing_time_us" in row for row in samples) else summarize_generic(samples)
        metrics_payload[metric.metric_key] = {
            "config": metric.as_dict(),
            "summary": summary,
            "samples": samples,
            "discarded_samples": discarded,
        }
        if metric.metric_key == primary.metric_key:
            metrics_payload[metric.metric_key]["artifacts"] = artifacts
    json_path = Path(artifacts["json"])
    payload = json.loads(json_path.read_text(encoding="utf-8"))
    payload.update({
        "primary_metric_key": primary.metric_key,
        "target_attributes": [metric.as_dict() for metric in metric_configs],
        "metrics": metrics_payload,
        "discarded_samples_by_metric": discarded_by_metric,
    })
    json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    artifacts["metrics"] = metrics_payload
    return artifacts


def summarize_generic(samples: list[dict[str, Any]]) -> dict[str, Any]:
    values = [parse_number(row.get("value")) for row in samples]
    numeric = [value for value in values if value is not None]
    if len(numeric) == len(samples):
        ordered = sorted(numeric)
        index = min(len(ordered) - 1, max(0, math.ceil(len(ordered) * 0.95) - 1)) if ordered else 0
        return {
            "kind": "numeric", "count": len(numeric), "min": min(numeric) if numeric else None,
            "max": max(numeric) if numeric else None, "mean": statistics.fmean(numeric) if numeric else None,
            "sd": statistics.pstdev(numeric) if len(numeric) > 1 else 0.0,
            "p95": ordered[index] if ordered else None, "current": numeric[-1] if numeric else None,
        }
    counts: dict[str, int] = {}
    for row in samples:
        key = str(row.get("value", ""))
        counts[key] = counts.get(key, 0) + 1
    return {"kind": "categorical", "count": len(samples), "counts": dict(sorted(counts.items(), key=lambda item: (-item[1], item[0]))), "current": str(samples[-1].get("value", "")) if samples else None}


class PerfMonitor:
    def __init__(self, options: argparse.Namespace, events: queue.Queue[dict[str, Any]]):
        self.options = options
        self.events = events
        self.stop_event = threading.Event()
        self.samples: list[dict[str, Any]] = []
        self.discarded_samples: list[dict[str, Any]] = []
        self.errors: list[str] = []
        self.started_by_tool = False
        self._launch_attempted = False
        self._preexisting_pids: set[int] = set()
        self._owned_pid: int | None = None
        self.time_attr = ""
        self.counter_key: str | None = None
        self.transport = str(getattr(options, "transport", DEFAULT_TRANSPORT) or DEFAULT_TRANSPORT).strip().lower()
        self.base_url = str(getattr(options, "url", "") or "")
        self.transport_info: dict[str, Any] = {}
        self.start_payload: dict[str, Any] | None = None
        self.metric_attr = str(getattr(options, "attribute", "") or "").strip()
        self.metric_configs = normalize_metric_configs({}, options)
        configured_metrics = getattr(options, "metrics", None)
        if isinstance(configured_metrics, list) and configured_metrics:
            self.metric_configs = normalize_metric_configs({"metrics": configured_metrics}, options)
        self.metric_keys = [metric.metric_key for metric in self.metric_configs]
        self.series: dict[str, list[dict[str, Any]]] = {key: [] for key in self.metric_keys}
        self.discarded_by_metric: dict[str, list[dict[str, Any]]] = {key: [] for key in self.metric_keys}
        self.primary_metric_key = str(getattr(options, "primary_metric_key", "") or "").strip() or self.metric_keys[0]
        if self.primary_metric_key not in self.metric_keys:
            self.primary_metric_key = self.metric_keys[0]
        self.explicit_counter = str(getattr(options, "sync_counter", "") or "").strip()
        self.sync_selection = "explicit" if self.explicit_counter else "image_source_auto"
        self.passive = bool(getattr(options, "passive", False))
        self.warmup_frames = max(0, int(getattr(options, "warmup_frames", 0)))
        self.generic_result: dict[str, Any] = {}
        self.worker = threading.Thread(target=self._run, name="mask-perf-monitor", daemon=True)

    def start(self) -> None:
        self.worker.start()

    def stop(self) -> None:
        self.stop_event.set()

    def _emit(self, kind: str, **data: Any) -> None:
        self.events.put({"kind": kind, **data})

    def _call(self, args: list[str]) -> dict[str, Any]:
        return invoke_cli(
            args,
            bin_dir=self.options.bin_dir,
            project_dir=self.options.project_dir,
            state_dir=self.options.state_dir,
        )

    def _resolve_base(self, *, timeout: float = 10.0) -> str:
        """Resolve native/http once the host is ready, retrying briefly after launch."""
        deadline = time.monotonic() + max(0.0, timeout)
        last_error: Exception | None = None
        while True:
            try:
                base = resolve_transport_base(self.options)
                from vision_cli.host_client import transport_info

                self.base_url = base
                self.transport_info = transport_info(base)
                self._emit(
                    "status",
                    text=f"运行时通道：{self.transport_info.get('transport')} ({base})",
                )
                return base
            except Exception as exc:  # noqa: BLE001 - startup discovery is retried
                last_error = exc
                if time.monotonic() >= deadline:
                    raise RuntimeError(f"无法解析运行时通道: {last_error}") from last_error
                time.sleep(0.25)

    def _set_error(self, message: str) -> None:
        self.errors.append(message)
        self._emit("error", message=message)

    def _prepare_host(self) -> None:
        status = self._call(["host", "status"])
        status_data = status["data"]
        running = bool(status_data.get("running"))
        self._preexisting_pids = {
            int(pid) for pid in (status_data.get("pids") or []) if str(pid).isdigit()
        }
        if running:
            self._resolve_base()
            verify = self._call([
                "host", "verify", "--project", self.options.project,
                "--url", self.base_url,
            ])
            self._emit("status", text="已连接到正在运行的 MASK 宿主（本工具不会替它关闭）")
            self.started_by_tool = False
            self.start_payload = verify["data"]
            return
        self._launch_attempted = True
        self._emit("status", text="正在启动 MASK 工程…")
        try:
            started = self._call([
                "host", "start", "--project", self.options.project, "--run",
                "--window", "minimized", "--webapi-port", str(self.options.port),
            ])
        except CliCallError:
            self._claim_spawned_host()
            raise
        self.start_payload = started["data"]
        self._claim_spawned_host(self.start_payload)
        self._resolve_base()
        self._emit("status", text="MASK 已启动，正在读取运行时属性…")

    def _claim_spawned_host(self, payload: dict[str, Any] | None = None) -> None:
        data = payload or {}
        candidates: list[Any] = []
        if data.get("pid") is not None:
            candidates.append(data.get("pid"))
        host_state = data.get("host_state")
        if isinstance(host_state, dict):
            candidates.extend(host_state.get("pids") or [])
        candidate_pids = {
            int(pid) for pid in candidates if str(pid).isdigit()
        }
        if not candidate_pids:
            try:
                current = self._call(["host", "status"])["data"]
                current_pids = {
                    int(pid) for pid in (current.get("pids") or []) if str(pid).isdigit()
                }
                candidate_pids = current_pids - self._preexisting_pids
            except CliCallError:
                candidate_pids = set()
        owned = candidate_pids - self._preexisting_pids
        if len(owned) == 1:
            self._owned_pid = next(iter(owned))
            self.started_by_tool = True

    def _wait_for_host(self) -> None:
        """Wait for an externally managed MVP/WebApi without starting or stopping it."""
        self._emit("status", text="被动监听：等待外部启动 MASK 和 WebApi…")
        while not self.stop_event.is_set():
            try:
                status = self._call(["host", "status"])
                if bool(status["data"].get("running")):
                    self._resolve_base()
                    verify = self._call([
                        "host", "verify", "--project", self.options.project,
                        "--url", self.base_url,
                    ])
                    self.start_payload = verify["data"]
                    self._emit("status", text="已连接外部 MASK 宿主（被动模式不会启动或关闭它）")
                    return
            except CliCallError:
                pass
            if self.stop_event.wait(1.0):
                return

    def _discover_schema(self) -> None:
        info_cache: dict[str, list[dict[str, Any]]] = {}
        for metric in self.metric_configs:
            if metric.component not in info_cache:
                info = self._call(["attr", "info", metric.component, "--compact", "--url", self.base_url])
                info_cache[metric.component] = info["data"].get("attributes") or []
            available_names = {str(row.get("name") or "") for row in info_cache[metric.component]}
            if metric.attribute not in available_names:
                if len(self.metric_configs) == 1 and not self.metric_attr:
                    selected = choose_time_attribute(info_cache[metric.component])
                    replacement = MetricConfig(f"{metric.component}.{selected}", metric.component, selected, selected)
                    self.metric_configs = [replacement]
                    self.metric_keys = [replacement.metric_key]
                    self.series = {replacement.metric_key: []}
                    self.discarded_by_metric = {replacement.metric_key: []}
                    self.primary_metric_key = replacement.metric_key
                    metric = replacement
                    available_names = {str(row.get("name") or "") for row in info_cache[metric.component]}
                else:
                    raise ValueError(f"目标属性不存在: {metric.metric_key}")
        primary = next(metric for metric in self.metric_configs if metric.metric_key == self.primary_metric_key)
        self.time_attr = primary.attribute
        if self.explicit_counter:
            if "." not in self.explicit_counter:
                raise ValueError("同步计数器必须使用 组件.属性 格式")
            self.counter_key = self.explicit_counter
            self.sync_selection = "explicit"
            self._emit("schema", time_attr=self.time_attr, counter_key=self.counter_key, counter_selection=self.sync_selection, sync_discovery={"mode": "explicit", "key": self.counter_key}, metrics=[m.as_dict() for m in self.metric_configs])
            return
        source_discovery = runtime_domain.discover_image_source_counter(self.base_url)
        self.counter_key = source_discovery.get("key")
        self.sync_selection = "image_source_auto" if self.counter_key else "polling"
        if not self.counter_key:
            self._emit("warning", message="未发现图像源计数器，将按轮询样本记录；如需指定计数器，请填写完整的 组件.属性")
        self._emit(
            "schema",
            time_attr=self.time_attr,
            counter_key=self.counter_key,
            counter_selection=self.sync_selection,
            sync_discovery=source_discovery,
            metrics=[m.as_dict() for m in self.metric_configs],
        )

    def _sample_loop(self) -> None:
        def make_sample(metric_key: str, row: dict[str, Any], value: Any, index: int) -> dict[str, Any]:
            numeric = parse_number(value)
            normalized: Any = round(numeric, 3) if numeric is not None else str(value)
            sample = {
                "frame_index": index,
                "source_frame_index": row.get("index", index),
                "counter": row.get("counter", ""),
                "metric_key": metric_key,
                "value": normalized,
                "observed_at": row.get("observed_at") or datetime.now().isoformat(timespec="milliseconds"),
                "counter_gap": row.get("counter_gap", 0),
                "counter_reset": bool(row.get("counter_reset", False)),
            }
            if metric_key == self.primary_metric_key and numeric is not None:
                sample["processing_time_us"] = round(numeric, 3)
            return sample

        def on_sample(row: dict[str, Any]) -> None:
            values = row.get("values") or {}
            for metric in self.metric_configs:
                raw = values.get(metric.metric_key)
                if raw is None or str(raw).strip() == "":
                    continue
                series = self.series.setdefault(metric.metric_key, [])
                sample = make_sample(metric.metric_key, row, raw, len(series) + 1)
                series.append(sample)
                if metric.metric_key == self.primary_metric_key and "processing_time_us" in sample:
                    self.samples.append(sample)
                self._emit("sample", metric_key=metric.metric_key, sample=sample, summary=summarize_generic(series), frame=row)

        result = runtime_domain.collect_frame_samples(
            self.base_url,
            self.metric_keys,
            frames=10**9,
            sync_counter=self.counter_key,
            interval=self.options.interval,
            timeout=86400.0,
            warmup_frames=self.warmup_frames,
            stop_event=self.stop_event,
            on_sample=on_sample,
        )
        self.discarded_samples = []
        for row in result.get("discarded_frames") or []:
            values = row.get("values") or {}
            for metric in self.metric_configs:
                raw = values.get(metric.metric_key)
                if raw is None or str(raw).strip() == "":
                    continue
                sample = make_sample(metric.metric_key, row, raw, len(self.discarded_by_metric[metric.metric_key]) + 1)
                self.discarded_by_metric[metric.metric_key].append(sample)
                if metric.metric_key == self.primary_metric_key and "processing_time_us" in sample:
                    self.discarded_samples.append(sample)
        self.counter_key = result.get("sync_key")
        self.generic_result = result

    def _stop_host(self) -> None:
        if not self._launch_attempted or self._owned_pid is None:
            return
        try:
            status = self._call(["host", "status"])["data"]
            current_pids = {
                int(pid) for pid in (status.get("pids") or []) if str(pid).isdigit()
            }
        except CliCallError as exc:
            self._set_error(f"无法确认工具启动的 MASK 进程，跳过停止: {exc}")
            return
        if self._owned_pid not in current_pids:
            self._emit("warning", message="工具启动的 MASK 进程已退出，未停止新的同路径宿主")
            return
        if current_pids - {self._owned_pid}:
            self._emit("warning", message="检测到其他 MASK 进程，跳过停止以避免关闭外部宿主")
            return
        self._emit("status", text="正在停止 MASK 宿主…")
        try:
            self._call(["host", "stop", "--discard", "--no-persist", "--timeout", "10"])
        except CliCallError as exc:
            self._set_error(f"停止 MASK 失败: {exc}")

    def _run(self) -> None:
        try:
            if self.passive:
                self._wait_for_host()
            elif not self.options.no_auto_start:
                self._prepare_host()
            if self.stop_event.is_set():
                return
            self._discover_schema()
            if self.stop_event.is_set():
                return
            warmup_text = f"，忽略启动前 {self.warmup_frames} 帧" if self.warmup_frames else ""
            self._emit("status", text=f"正在采样 {self.time_attr}，按处理帧计数去重{warmup_text}…")
            self._sample_loop()
        except (CliCallError, ValueError, OSError) as exc:
            self._set_error(str(exc))
        finally:
            self._stop_host()
            metadata = {
                "project": self.options.project,
                "bin_dir": str(self.options.bin_dir),
                "project_dir": str(self.options.project_dir),
                "component": self.options.component,
                "metric_attribute": self.time_attr,
                "metric_key": self.primary_metric_key,
                "primary_metric_key": self.primary_metric_key,
                "target_attributes": [metric.as_dict() for metric in self.metric_configs],
                "processing_time_attribute": self.time_attr,
                "counter_key": self.counter_key,
                "counter_selection": self.sync_selection,
                "synchronization": self.generic_result.get("synchronization", {}),
                "transport": self.transport,
                "base_url": self.base_url,
                "transport_info": self.transport_info,
                "url": self.base_url,
                "report_prefix": getattr(self.options, "report_prefix", ""),
                "interval_seconds": self.options.interval,
                "passive": self.passive,
                "warmup_frames": self.warmup_frames,
                "discarded_sample_count": len(self.discarded_samples),
                "raw_sample_count": len(self.discarded_samples) + len(self.samples),
                "sample_count_by_metric": {key: len(rows) for key, rows in self.series.items()},
                "discarded_count_by_metric": {key: len(rows) for key, rows in self.discarded_by_metric.items()},
                "raw_sample_count_by_metric": {key: len(self.series.get(key, [])) + len(self.discarded_by_metric.get(key, [])) for key in self.metric_keys},
                "started_by_tool": self.started_by_tool,
                "start": self.start_payload,
            }
            try:
                artifacts = write_multi_report(
                    self.options.output_dir,
                    metadata=metadata,
                    metric_configs=self.metric_configs,
                    series=self.series,
                    discarded_by_metric=self.discarded_by_metric,
                    errors=self.errors,
                )
                self._emit("finished", artifacts=artifacts, summary=summarize(self.samples))
            except OSError as exc:
                self._set_error(f"写入报告失败: {exc}")
                self._emit("finished", artifacts={}, summary=summarize(self.samples))


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="MASK AI 算法工具逐帧处理时间监测器")
    parser.add_argument("--bin-dir", type=Path, default=DEFAULT_BIN_DIR)
    parser.add_argument("--project-dir", type=Path, default=DEFAULT_PROJECT_DIR)
    parser.add_argument("--project", default=DEFAULT_PROJECT)
    parser.add_argument("--component", default=DEFAULT_COMPONENT)
    parser.add_argument("--attribute", default=DEFAULT_ATTRIBUTE, help="目标属性名；省略时自动寻找处理时间属性")
    parser.add_argument("--sync-counter", default=DEFAULT_COUNTER, help="完整同步计数器，格式为 组件.属性；省略时自动使用图像源计数器")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--url", default=None, help="完整 WebApi 地址；仅 transport=http 时强制使用，默认按 --port 生成")
    parser.add_argument("--transport", choices=("auto", "native", "http"), default=None,
                        help="运行时通道：auto（native 18066 优先，HTTP 回退）、native、http")
    parser.add_argument("--interval", type=float, default=DEFAULT_INTERVAL)
    parser.add_argument(
        "--warmup-frames",
        type=int,
        default=None,
        help="忽略启动阶段的前 N 个有效处理帧，但在 JSON 中保留 discarded_samples",
    )
    parser.add_argument(
        "--passive",
        dest="passive",
        action="store_true",
        help="被动监听：不启动或停止 MVP，只等待外部宿主和 WebApi",
    )
    parser.add_argument(
        "--active",
        dest="passive",
        action="store_false",
        help="主动模式：按配置启动 MVP，并在本工具停止时停止自己启动的宿主",
    )
    parser.set_defaults(passive=None)
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument("--report-prefix", default="", help="报告文件名前缀；留空使用默认名称")
    parser.add_argument("--state-dir", type=Path)
    parser.add_argument("--no-auto-start", action="store_true")
    options = parser.parse_args(argv)
    options.passive_explicit = options.passive is not None
    options.warmup_explicit = options.warmup_frames is not None
    if options.passive is None:
        options.passive = DEFAULT_PASSIVE
    if options.warmup_frames is None:
        options.warmup_frames = DEFAULT_WARMUP_FRAMES
    options.bin_dir = options.bin_dir.resolve()
    options.project_dir = options.project_dir.resolve()
    base_dir = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else ROOT
    options.output_dir = (options.output_dir or (base_dir / "mask_perf_results")).resolve()
    options.state_dir = (options.state_dir or (options.output_dir / ".state")).resolve()
    if options.transport is None:
        # Backward compatibility: an explicit --url keeps requesting WebApi.
        # Without it, default to native-first auto discovery.
        options.transport = "http" if options.url else DEFAULT_TRANSPORT
    options.url = options.url or f"http://127.0.0.1:{options.port}/mvp/"
    if options.interval <= 0:
        parser.error("--interval 必须大于 0")
    if options.warmup_frames < 0:
        parser.error("--warmup-frames 不能小于 0")
    if not 1 <= options.port <= 65535:
        parser.error("--port 必须在 1..65535")
    return options


def _legacy_run_gui(options: argparse.Namespace) -> int:
    import tkinter as tk
    from tkinter import filedialog, messagebox

    saved = load_saved_config()
    root = tk.Tk()
    root.title("MASK AI 性能检测")
    root.geometry("1180x860")
    root.minsize(900, 650)

    def initial(name: str, fallback: Any) -> str:
        value = saved.get(name, fallback)
        return str(value)

    bin_var = tk.StringVar(value=initial("bin_dir", options.bin_dir))
    project_dir_var = tk.StringVar(value=initial("project_dir", options.project_dir))
    project_var = tk.StringVar(value=initial("project", options.project))
    component_var = tk.StringVar(value=initial("component", options.component))
    attribute_var = tk.StringVar(value=initial("attribute", getattr(options, "attribute", DEFAULT_ATTRIBUTE)))
    sync_counter_var = tk.StringVar(value=initial("sync_counter", getattr(options, "sync_counter", DEFAULT_COUNTER)))
    port_var = tk.StringVar(value=initial("port", options.port))
    url_var = tk.StringVar(value=initial("url", options.url))
    transport_var = tk.StringVar(value=initial("transport", getattr(options, "transport", DEFAULT_TRANSPORT)))
    output_var = tk.StringVar(value=initial("output_dir", options.output_dir))
    report_prefix_var = tk.StringVar(value=initial("report_prefix", getattr(options, "report_prefix", "")))
    interval_var = tk.StringVar(value=initial("interval", options.interval))
    warmup_value = options.warmup_frames if getattr(options, "warmup_explicit", False) else saved.get("warmup_frames", options.warmup_frames)
    warmup_var = tk.StringVar(value=str(warmup_value))
    passive_value = options.passive if getattr(options, "passive_explicit", False) else saved.get("passive", options.passive)
    passive_var = tk.BooleanVar(value=bool(passive_value))
    auto_var = tk.BooleanVar(value=bool(saved.get("auto_start", not options.no_auto_start)))

    status_var = tk.StringVar(value="待命：请检查配置后启动")
    metric_var = tk.StringVar(value="尚未采集到有效帧")
    schema_var = tk.StringVar(value=f"目标组件：{component_var.get()}")
    events: queue.Queue[dict[str, Any]] = queue.Queue()
    session: dict[str, Any] = {"monitor": None, "finished": True, "close_requested": False}

    config_frame = tk.LabelFrame(root, text="运行配置")
    config_frame.pack(fill="x", padx=14, pady=(12, 6))
    config_frame.columnconfigure(1, weight=1)

    def add_path_row(row: int, label: str, variable: tk.StringVar) -> None:
        tk.Label(config_frame, text=label, anchor="e", width=12).grid(row=row, column=0, padx=6, pady=3, sticky="e")
        tk.Entry(config_frame, textvariable=variable).grid(row=row, column=1, padx=6, pady=3, sticky="ew")
        tk.Button(config_frame, text="浏览…", command=lambda: choose_directory(variable)).grid(row=row, column=2, padx=6, pady=3)

    def choose_directory(variable: tk.StringVar) -> None:
        selected = filedialog.askdirectory(initialdir=variable.get() or str(Path.home()))
        if selected:
            variable.set(selected)

    add_path_row(0, "MVP目录", bin_var)
    add_path_row(1, "工程目录", project_dir_var)
    add_path_row(2, "结果目录", output_var)
    tk.Label(config_frame, text="工程名", anchor="e", width=12).grid(row=3, column=0, padx=6, pady=3, sticky="e")
    tk.Entry(config_frame, textvariable=project_var, width=22).grid(row=3, column=1, padx=6, pady=3, sticky="w")
    tk.Label(config_frame, text="WebApi端口", anchor="e", width=12).grid(row=3, column=1, padx=250, pady=3, sticky="w")
    tk.Entry(config_frame, textvariable=port_var, width=8).grid(row=3, column=1, padx=340, pady=3, sticky="w")
    tk.Label(config_frame, text="WebApi地址", anchor="e", width=12).grid(row=4, column=0, padx=6, pady=3, sticky="e")
    tk.Entry(config_frame, textvariable=url_var).grid(row=4, column=1, padx=6, pady=3, sticky="ew")
    tk.Label(config_frame, text="目标组件", anchor="e", width=12).grid(row=5, column=0, padx=6, pady=3, sticky="e")
    tk.Entry(config_frame, textvariable=component_var).grid(row=5, column=1, padx=6, pady=3, sticky="ew")
    tk.Label(config_frame, text="目标属性", anchor="e", width=12).grid(row=6, column=0, padx=6, pady=3, sticky="e")
    tk.Entry(config_frame, textvariable=attribute_var).grid(row=6, column=1, padx=6, pady=3, sticky="ew")
    tk.Label(config_frame, text="同步计数器", anchor="e", width=12).grid(row=7, column=0, padx=6, pady=3, sticky="e")
    tk.Entry(config_frame, textvariable=sync_counter_var).grid(row=7, column=1, padx=6, pady=3, sticky="ew")
    tk.Label(config_frame, text="采样间隔(s)", anchor="e", width=12).grid(row=8, column=0, padx=6, pady=3, sticky="e")
    tk.Entry(config_frame, textvariable=interval_var, width=8).grid(row=8, column=1, padx=6, pady=3, sticky="w")
    tk.Label(config_frame, text="忽略启动帧数", anchor="e", width=12).grid(row=8, column=1, padx=180, pady=3, sticky="w")
    tk.Entry(config_frame, textvariable=warmup_var, width=8).grid(row=8, column=1, padx=270, pady=3, sticky="w")
    passive_check = tk.Checkbutton(
        config_frame,
        text="被动监听（不启动/不停止 MVP，等待外部运行）",
        variable=passive_var,
    )
    passive_check.grid(row=9, column=1, padx=6, pady=4, sticky="w")
    auto_check = tk.Checkbutton(
        config_frame,
        text="主动模式下打开工具时自动启动 MVP",
        variable=auto_var,
    )
    auto_check.grid(row=10, column=1, padx=6, pady=2, sticky="w")
    tk.Label(config_frame, text="传输通道", anchor="e", width=12).grid(row=11, column=0, padx=6, pady=3, sticky="e")
    tk.Entry(config_frame, textvariable=transport_var, width=12).grid(row=11, column=1, padx=6, pady=3, sticky="w")

    canvas = tk.Canvas(root, background="#131820", highlightthickness=0)
    canvas.pack(fill="both", expand=True, padx=14, pady=(8, 8))
    bottom = tk.Frame(root)
    bottom.pack(fill="x", padx=14, pady=(0, 6))
    tk.Label(bottom, textvariable=status_var, anchor="w").pack(side="left", fill="x", expand=True)
    tk.Label(bottom, textvariable=metric_var, anchor="e").pack(side="right", padx=(10, 12))
    tk.Label(root, textvariable=schema_var, anchor="w", fg="#536273").pack(fill="x", padx=14)
    buttons = tk.Frame(root)
    buttons.pack(pady=(6, 12))
    save_button = tk.Button(buttons, text="保存配置", width=12)
    start_button = tk.Button(buttons, text="开始被动监听", width=18)
    stop_button = tk.Button(buttons, text="停止监听并生成报告", width=20, state="disabled")
    save_button.pack(side="left", padx=5)
    start_button.pack(side="left", padx=5)
    stop_button.pack(side="left", padx=5)

    def refresh_mode_labels(*_args: Any) -> None:
        if passive_var.get():
            start_button.config(text="开始被动监听")
            stop_button.config(text="停止监听并生成报告")
            auto_check.config(state="disabled")
        else:
            start_button.config(text="启动 MVP 并监测")
            stop_button.config(text="停止 MVP并生成报告")
            auto_check.config(state="normal")

    passive_var.trace_add("write", refresh_mode_labels)
    refresh_mode_labels()

    def config_values() -> dict[str, Any]:
        return {
            "bin_dir": bin_var.get().strip(),
            "project_dir": project_dir_var.get().strip(),
            "project": project_var.get().strip(),
            "port": int(port_var.get().strip()),
            "url": url_var.get().strip(),
            "transport": (transport_var.get().strip() or DEFAULT_TRANSPORT),
            "component": component_var.get().strip(),
            "attribute": attribute_var.get().strip(),
            "sync_counter": sync_counter_var.get().strip(),
            "output_dir": output_var.get().strip(),
            "interval": float(interval_var.get().strip()),
            "warmup_frames": int(warmup_var.get().strip()),
            "passive": bool(passive_var.get()),
            "auto_start": bool(auto_var.get()),
        }

    def build_options() -> argparse.Namespace:
        values = config_values()
        if not values["bin_dir"] or not values["project_dir"] or not values["project"] or not values["component"]:
            raise ValueError("MVP目录、工程目录、工程名和AI组件不能为空")
        if not values["url"]:
            values["url"] = f"http://127.0.0.1:{values['port']}/mvp/"
            url_var.set(values["url"])
        if values["interval"] <= 0:
            raise ValueError("采样间隔必须大于 0")
        if values["warmup_frames"] < 0:
            raise ValueError("忽略启动帧数不能小于 0")
        if not 1 <= values["port"] <= 65535:
            raise ValueError("WebApi端口必须在 1..65535")
        output_dir = Path(values["output_dir"] or (_app_dir() / "mask_perf_results")).resolve()
        return argparse.Namespace(
            bin_dir=Path(values["bin_dir"]).expanduser().resolve(),
            project_dir=Path(values["project_dir"]).expanduser().resolve(),
            state_dir=output_dir / ".state",
            output_dir=output_dir,
            project=values["project"],
            component=values["component"],
            attribute=values["attribute"],
            sync_counter=values["sync_counter"],
            port=values["port"],
            url=values["url"],
            transport=values["transport"],
            interval=values["interval"],
            warmup_frames=values["warmup_frames"],
            passive=values["passive"],
            no_auto_start=False,
        )

    def save_current_config(show_message: bool = True) -> bool:
        try:
            path = save_config(config_values())
        except (OSError, ValueError) as exc:
            messagebox.showerror("保存失败", str(exc))
            return False
        if show_message:
            status_var.set(f"配置已保存：{path}")
        return True

    def draw_live(monitor: PerfMonitor, summary_data: dict[str, Any]) -> None:
        canvas.delete("all")
        w = max(canvas.winfo_width(), 500)
        h = max(canvas.winfo_height(), 300)
        left, top, right, bottom_y = 70, 28, w - 24, h - 45
        canvas.create_rectangle(left, top, right, bottom_y, outline="#536577")
        if not monitor.samples:
            canvas.create_text(w / 2, h / 2, text="等待处理帧…", fill="#a9b9c9", font=("Microsoft YaHei UI", 18))
            return
        values = [float(row["processing_time_us"]) for row in monitor.samples]
        lo, hi = min(values), max(values)
        pad = max((hi - lo) * 0.08, abs(hi) * 0.08, 1.0)
        lo -= pad
        hi += pad
        for i in range(6):
            y = top + (bottom_y - top) * i / 5
            v = hi - (hi - lo) * i / 5
            canvas.create_line(left, y, right, y, fill="#2b3541")
            canvas.create_text(8, y, text=f"{v:.1f}", anchor="w", fill="#a4b2bf", font=("Consolas", 10))
        max_points = max(2, int(right - left))
        stride = max(1, math.ceil(len(values) / max_points))
        plotted = values[::stride]
        if plotted[-1] != values[-1]:
            plotted.append(values[-1])
        points: list[float] = []
        for i, value in enumerate(plotted):
            x = left + (right - left) * i / max(1, len(plotted) - 1)
            y = bottom_y - (value - lo) / max(hi - lo, 1e-9) * (bottom_y - top)
            points.extend((x, y))
        if len(points) >= 4:
            canvas.create_line(*points, fill="#34d399", width=2, smooth=True)
        canvas.create_text(left, h - 18, text=f"帧数 {len(values)}", anchor="w", fill="#a4b2bf", font=("Microsoft YaHei UI", 10))
        canvas.create_text(left, 8, text="处理时间 (us)", anchor="w", fill="#a4b2bf", font=("Microsoft YaHei UI", 10))
        metric_var.set(
            f"n={summary_data['count']}  当前={values[-1]:.1f} us  "
            f"平均={summary_data['mean_us']:.1f} us  P95={summary_data['p95_us']:.1f} us"
        )

    def start_session() -> None:
        monitor = session.get("monitor")
        if monitor is not None and monitor.worker.is_alive():
            return
        try:
            run_options = build_options()
        except (ValueError, OSError) as exc:
            messagebox.showerror("配置错误", str(exc))
            return
        save_current_config(show_message=False)
        session["monitor"] = PerfMonitor(run_options, events)
        session["finished"] = False
        session["close_requested"] = False
        start_button.config(state="disabled")
        stop_button.config(state="normal")
        status_var.set("正在等待外部 MVP…" if passive_var.get() else "正在启动 MVP…")
        schema_var.set(f"目标组件：{run_options.component}")
        session["monitor"].start()

    def request_stop() -> None:
        monitor = session.get("monitor")
        if monitor is None or not monitor.worker.is_alive():
            return
        status_var.set(
            "正在停止监听并生成报告…"
            if passive_var.get()
            else "正在停止 MVP 并生成报告…"
        )
        stop_button.config(state="disabled", text="正在生成…")
        monitor.stop()

    def on_close() -> None:
        monitor = session.get("monitor")
        if monitor is not None and monitor.worker.is_alive():
            session["close_requested"] = True
            request_stop()
        else:
            root.destroy()

    def drain_events() -> None:
        try:
            while True:
                event = events.get_nowait()
                kind = event["kind"]
                monitor = session.get("monitor")
                if kind == "status":
                    status_var.set(event["text"])
                elif kind == "warning":
                    status_var.set("警告：" + event["message"])
                elif kind == "error":
                    status_var.set("错误：" + event["message"])
                elif kind == "schema":
                    schema_var.set(f"属性：{event['time_attr']}    帧计数：{event['counter_key'] or '未发现（轮询模式）'}")
                elif kind == "warmup":
                    status_var.set(f"正在忽略启动阶段：{event['discarded']}/{event['total']} 帧")
                elif kind == "sample" and monitor is not None:
                    draw_live(monitor, event["summary"])
                elif kind == "finished":
                    session["finished"] = True
                    start_button.config(state="normal")
                    stop_button.config(
                        state="disabled",
                        text="停止监听并生成报告" if passive_var.get() else "停止 MVP并生成报告",
                    )
                    artifacts = event.get("artifacts") or {}
                    status_var.set("已停止。数据：" + (artifacts.get("json") or "未生成"))
                    if session["close_requested"]:
                        root.after(100, root.destroy)
                    elif artifacts.get("json"):
                        messagebox.showinfo(
                            "性能检测完成",
                            f"数据已保存：\n{artifacts['json']}\n\nCSV 与 JSON 同目录；可用 perf_report_viewer 打开 JSON。",
                        )
        except queue.Empty:
            pass
        if root.winfo_exists():
            root.after(100, drain_events)

    save_button.config(command=save_current_config)
    start_button.config(command=start_session)
    stop_button.config(command=request_stop)
    root.protocol("WM_DELETE_WINDOW", on_close)
    root.after(100, drain_events)
    if auto_var.get() and not options.no_auto_start and not passive_var.get():
        root.after(250, start_session)
    root.mainloop()
    return 0


def run_gui(options: argparse.Namespace) -> int:
    """Configuration window plus one independent waveform window per metric."""
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    saved = load_saved_config()
    root = tk.Tk()
    root.title("运行时属性性能检测")
    root.geometry("1050x760")
    root.minsize(850, 600)

    def initial(name: str, fallback: Any) -> str:
        return str(saved.get(name, fallback))

    bin_var = tk.StringVar(value=initial("bin_dir", options.bin_dir))
    project_dir_var = tk.StringVar(value=initial("project_dir", options.project_dir))
    project_var = tk.StringVar(value=initial("project", options.project))
    component_var = tk.StringVar(value=initial("component", options.component))
    sync_var = tk.StringVar(value=initial("sync_counter", getattr(options, "sync_counter", DEFAULT_COUNTER)))
    port_var = tk.StringVar(value=initial("port", options.port))
    url_var = tk.StringVar(value=initial("url", options.url))
    transport_var = tk.StringVar(value=initial("transport", getattr(options, "transport", DEFAULT_TRANSPORT)))
    output_var = tk.StringVar(value=initial("output_dir", options.output_dir))
    report_prefix_var = tk.StringVar(value=initial("report_prefix", getattr(options, "report_prefix", "")))
    interval_var = tk.StringVar(value=initial("interval", options.interval))
    warmup_var = tk.StringVar(value=str(saved.get("warmup_frames", options.warmup_frames)))
    passive_var = tk.BooleanVar(value=bool(saved.get("passive", options.passive)))
    auto_var = tk.BooleanVar(value=bool(saved.get("auto_start", not options.no_auto_start)))
    metric_seed = normalize_metric_configs(saved, options)
    metric_keys = [metric.metric_key for metric in metric_seed]
    primary_var = tk.StringVar(value=str(saved.get("primary_metric_key") or metric_keys[0]))
    if primary_var.get() not in metric_keys:
        primary_var.set(metric_keys[0])

    events: queue.Queue[dict[str, Any]] = queue.Queue()
    session: dict[str, Any] = {"monitor": None, "close_requested": False}
    ui_samples: dict[str, list[dict[str, Any]]] = {key: [] for key in metric_keys}
    ui_summaries: dict[str, dict[str, Any]] = {}
    windows: dict[str, tuple[tk.Toplevel, tk.Canvas, tk.StringVar]] = {}
    status_var = tk.StringVar(value="待命：配置目标属性后开始")
    schema_var = tk.StringVar(value="")

    config = tk.LabelFrame(root, text="配置与控制")
    config.pack(fill="x", padx=12, pady=10)
    config.columnconfigure(1, weight=1)

    def choose_dir(var: tk.StringVar) -> None:
        selected = filedialog.askdirectory(initialdir=var.get() or str(Path.home()))
        if selected:
            var.set(selected)

    def path_row(row: int, label: str, var: tk.StringVar) -> None:
        tk.Label(config, text=label, width=12, anchor="e").grid(row=row, column=0, padx=5, pady=3, sticky="e")
        tk.Entry(config, textvariable=var).grid(row=row, column=1, columnspan=2, padx=5, pady=3, sticky="ew")
        tk.Button(config, text="浏览…", command=lambda: choose_dir(var)).grid(row=row, column=3, padx=5, pady=3)

    path_row(0, "MVP目录", bin_var)
    path_row(1, "工程目录", project_dir_var)
    path_row(2, "结果目录", output_var)
    tk.Label(config, text="工程名", width=12, anchor="e").grid(row=3, column=0, padx=5, pady=3, sticky="e")
    tk.Entry(config, textvariable=project_var).grid(row=3, column=1, padx=5, pady=3, sticky="ew")
    tk.Label(config, text="组件默认值", width=12, anchor="e").grid(row=3, column=2, padx=5, pady=3, sticky="e")
    tk.Entry(config, textvariable=component_var).grid(row=3, column=3, padx=5, pady=3, sticky="ew")
    tk.Label(config, text="端口 / URL", width=12, anchor="e").grid(row=4, column=0, padx=5, pady=3, sticky="e")
    tk.Entry(config, textvariable=port_var, width=8).grid(row=4, column=1, padx=5, pady=3, sticky="w")
    tk.Entry(config, textvariable=url_var).grid(row=4, column=2, columnspan=2, padx=5, pady=3, sticky="ew")

    metric_frame = tk.LabelFrame(root, text="目标属性列表（所有属性共用一个同步计数器）")
    metric_frame.pack(fill="x", padx=12, pady=(0, 8))
    metric_frame.columnconfigure(0, weight=1)
    metric_list = tk.Listbox(metric_frame, height=5, exportselection=False)
    metric_list.grid(row=0, column=0, rowspan=3, padx=6, pady=6, sticky="nsew")
    for key in metric_keys:
        metric_list.insert("end", key)
    add_var = tk.StringVar()
    tk.Entry(metric_frame, textvariable=add_var).grid(row=0, column=1, padx=5, pady=4, sticky="ew")
    metric_frame.columnconfigure(1, weight=1)

    def add_metric() -> None:
        text = add_var.get().strip()
        if not text:
            messagebox.showwarning("目标属性", "请输入属性名或 组件.属性")
            return
        key = text if "." in text else f"{component_var.get().strip()}.{text}"
        if key in metric_keys:
            messagebox.showwarning("目标属性", f"属性已存在：{key}")
            return
        if "." not in key or key.endswith("."):
            messagebox.showwarning("目标属性", "属性格式应为 属性名 或 组件.属性")
            return
        comp, attr = key.rsplit(".", 1)
        metric_keys.append(key)
        metric_list.insert("end", key)
        ui_samples[key] = []
        if not primary_var.get():
            primary_var.set(key)
        add_var.set("")

    def delete_metric() -> None:
        selection = metric_list.curselection()
        if not selection:
            return
        if len(metric_keys) <= 1:
            messagebox.showwarning("目标属性", "至少保留一个目标属性")
            return
        index = selection[0]
        key = metric_keys.pop(index)
        metric_list.delete(index)
        ui_samples.pop(key, None)
        close_window(key)
        if primary_var.get() == key:
            primary_var.set(metric_keys[0])

    tk.Button(metric_frame, text="添加属性", command=add_metric, width=12).grid(row=1, column=1, padx=5, pady=4, sticky="w")
    tk.Button(metric_frame, text="删除属性", command=delete_metric, width=12).grid(row=2, column=1, padx=5, pady=4, sticky="w")
    tk.Label(metric_frame, text="同步计数器（留空=图像源）", anchor="e").grid(row=1, column=2, padx=5, pady=4)
    tk.Entry(metric_frame, textvariable=sync_var, width=36).grid(row=1, column=3, padx=5, pady=4, sticky="ew")
    tk.Label(metric_frame, text="间隔 / 暖机帧", anchor="e").grid(row=2, column=2, padx=5, pady=4)
    tuning = tk.Frame(metric_frame)
    tuning.grid(row=2, column=3, padx=5, pady=4, sticky="w")
    tk.Entry(tuning, textvariable=interval_var, width=8).pack(side="left")
    tk.Entry(tuning, textvariable=warmup_var, width=8).pack(side="left", padx=8)

    tk.Label(config, text="报告名前缀", width=12, anchor="e").grid(row=5, column=0, padx=5, pady=3, sticky="e")
    tk.Entry(config, textvariable=report_prefix_var).grid(row=5, column=1, columnspan=3, padx=5, pady=3, sticky="ew")
    tk.Label(config, text="状态", width=12, anchor="e").grid(row=6, column=0, padx=5, pady=3, sticky="e")
    tk.Label(config, textvariable=status_var, anchor="w").grid(row=6, column=1, columnspan=3, padx=5, pady=3, sticky="ew")
    tk.Checkbutton(config, text="被动监听（不启动/停止 MVP）", variable=passive_var).grid(row=7, column=1, columnspan=2, sticky="w")
    tk.Checkbutton(config, text="主动模式下自动启动 MVP", variable=auto_var).grid(row=8, column=1, columnspan=2, sticky="w")
    tk.Label(config, text="传输通道", width=12, anchor="e").grid(row=9, column=0, padx=5, pady=3, sticky="e")
    tk.Entry(config, textvariable=transport_var).grid(row=9, column=1, columnspan=3, padx=5, pady=3, sticky="ew")
    tk.Label(root, textvariable=schema_var, anchor="w", fg="#536273").pack(fill="x", padx=14)
    buttons = tk.Frame(root)
    buttons.pack(pady=12)
    save_button = tk.Button(buttons, text="保存配置", width=12)
    start_button = tk.Button(buttons, text="开始监听", width=18)
    stop_button = tk.Button(buttons, text="停止并生成报告", width=20, state="disabled")
    reopen_button = tk.Button(buttons, text="重新打开波形窗口", width=18)
    for button in (save_button, start_button, stop_button, reopen_button):
        button.pack(side="left", padx=4)

    def close_window(key: str) -> None:
        item = windows.pop(key, None)
        if item:
            item[0].destroy()

    def draw_metric(canvas: tk.Canvas, samples: list[dict[str, Any]], summary: dict[str, Any], key: str, stat_var: tk.StringVar) -> None:
        """Render a readable small-multiple chart without external plotting dependencies."""
        canvas.delete("all")
        width, height = max(canvas.winfo_width(), 680), max(canvas.winfo_height(), 380)
        bg, panel = "#1a1a19", "#222321"
        ink, secondary, muted = "#f0efec", "#c3c2b7", "#898781"
        grid, axis, line = "#383835", "#5b5a55", "#3987e5"
        canvas.configure(background=bg)
        canvas.create_rectangle(0, 0, width, height, fill=bg, outline=bg)
        canvas.create_text(24, 18, text=key, anchor="nw", fill=ink, font=("Segoe UI", 13, "bold"))
        canvas.create_text(width - 24, 20, text=f"{len(samples):,} samples", anchor="ne", fill=muted, font=("Segoe UI", 9))
        left, top, right, bottom = 78, 58, width - 28, height - 58
        canvas.create_rectangle(left, top, right, bottom, fill=panel, outline="#444440", width=1)
        if not samples:
            canvas.create_text((left + right) / 2, (top + bottom) / 2, text="等待处理帧…", fill=secondary, font=("Segoe UI", 16))
            stat_var.set("等待数据")
            return
        numeric = [parse_number(row.get("value")) for row in samples]
        numeric = [value for value in numeric if value is not None]
        if not numeric:
            counts: dict[str, int] = {}
            for row in samples:
                value = str(row.get("value", ""))
                counts[value] = counts.get(value, 0) + 1
            lines = [f"当前值  {samples[-1].get('value', '')}", f"样本数  {len(samples):,}", "", "出现频次"]
            lines.extend(f"{name[:32]}   {count:,}" for name, count in sorted(counts.items(), key=lambda item: (-item[1], item[0]))[:12])
            canvas.create_text(left + 22, top + 22, text="\n".join(lines), anchor="nw", fill=ink, font=("Segoe UI", 12), spacing=6)
            stat_var.set(f"分类  ·  n={len(samples):,}  ·  当前={samples[-1].get('value', '')}")
            return
        lo, hi = min(numeric), max(numeric)
        pad = max((hi - lo) * 0.10, abs(hi) * 0.06, 1.0)
        lo, hi = lo - pad, hi + pad
        for i in range(6):
            ratio = i / 5
            y = top + (bottom - top) * ratio
            value = hi - (hi - lo) * ratio
            canvas.create_line(left, y, right, y, fill=grid, width=1, dash=(2, 5))
            canvas.create_text(left - 12, y, text=f"{value:.2f}", anchor="e", fill=muted, font=("Segoe UI", 9))
        canvas.create_line(left, top, left, bottom, fill=axis, width=1)
        canvas.create_line(left, bottom, right, bottom, fill=axis, width=1)
        points: list[float] = []
        for index, value in enumerate(numeric):
            x = left + (right - left) * index / max(1, len(numeric) - 1)
            y = bottom - (value - lo) / max(hi - lo, 1e-9) * (bottom - top)
            points.extend((x, y))
        if len(points) >= 4:
            area = [points[0], bottom, *points, points[-2], bottom]
            canvas.create_polygon(*area, fill="#243b5b", outline="")
            canvas.create_line(*points, fill=line, width=2, smooth=False)
        else:
            points = [left, bottom - (numeric[0] - lo) / max(hi - lo, 1e-9) * (bottom - top)]
        latest_x, latest_y = points[-2], points[-1]
        canvas.create_oval(latest_x - 6, latest_y - 6, latest_x + 6, latest_y + 6, fill=bg, outline=line, width=2)
        canvas.create_oval(latest_x - 2, latest_y - 2, latest_x + 2, latest_y + 2, fill=line, outline=line)
        canvas.create_text(left, height - 28, text="← 旧帧", anchor="w", fill=muted, font=("Segoe UI", 9))
        canvas.create_text(right, height - 28, text="新帧 →", anchor="e", fill=muted, font=("Segoe UI", 9))
        canvas.create_text(left - 54, top, text="值", anchor="e", fill=muted, font=("Segoe UI", 9))
        current = numeric[-1]
        mean = summary.get("mean", statistics.fmean(numeric))
        p95 = summary.get("p95", max(numeric))
        stat_var.set(f"数值  ·  n={len(numeric):,}  ·  当前 {current:.3f}  ·  平均 {float(mean):.3f}  ·  P95 {float(p95):.3f}  ·  范围 {min(numeric):.3f}–{max(numeric):.3f}")

    def open_window(key: str) -> None:
        if key in windows and windows[key][0].winfo_exists():
            windows[key][0].deiconify()
            windows[key][0].lift()
            return
        window = tk.Toplevel(root)
        window.title(f"波形：{key}")
        window.geometry("820x500")
        window.configure(background="#1a1a19")
        stat = tk.StringVar(value="等待数据")
        tk.Label(window, text=key, anchor="w", background="#1a1a19", foreground="#f0efec", font=("Segoe UI", 12, "bold")).pack(fill="x", padx=14, pady=(10, 2))
        tk.Label(window, textvariable=stat, anchor="w", background="#1a1a19", foreground="#c3c2b7", font=("Segoe UI", 9)).pack(fill="x", padx=14)
        canvas = tk.Canvas(window, background="#131820", highlightthickness=0)
        canvas.pack(fill="both", expand=True, padx=10, pady=10)
        windows[key] = (window, canvas, stat)
        window.protocol("WM_DELETE_WINDOW", lambda: window.withdraw())
        draw_metric(canvas, ui_samples.get(key, []), ui_summaries.get(key, {}), key, stat)

    def config_values() -> dict[str, Any]:
        configs: list[dict[str, str]] = []
        for key in metric_keys:
            comp, attr = key.rsplit(".", 1)
            configs.append({"metric_key": key, "component": comp, "attribute": attr, "label": attr})
        primary = metric_keys[0]
        primary_comp, primary_attr = primary.rsplit(".", 1)
        return {
            "config_version": 2, "metrics": configs, "primary_metric_key": primary,
            "bin_dir": bin_var.get().strip(), "project_dir": project_dir_var.get().strip(),
            "project": project_var.get().strip(), "port": int(port_var.get().strip()), "url": url_var.get().strip(),
            "transport": (transport_var.get().strip() or DEFAULT_TRANSPORT),
            "component": primary_comp, "attribute": primary_attr, "sync_counter": sync_var.get().strip(),
            "output_dir": output_var.get().strip(), "report_prefix": report_prefix_var.get().strip(), "interval": float(interval_var.get().strip()),
            "warmup_frames": int(warmup_var.get().strip()), "passive": bool(passive_var.get()), "auto_start": bool(auto_var.get()),
        }

    def save_current(show: bool = True) -> bool:
        try:
            path = save_config(config_values())
        except (ValueError, OSError) as exc:
            messagebox.showerror("保存失败", str(exc))
            return False
        if show:
            status_var.set(f"配置已保存：{path}")
        return True

    def build_options() -> argparse.Namespace:
        values = config_values()
        if not values["bin_dir"] or not values["project_dir"] or not values["project"]:
            raise ValueError("MVP目录、工程目录和工程名不能为空")
        if not values["url"]:
            values["url"] = f"http://127.0.0.1:{values['port']}/mvp/"
            url_var.set(values["url"])
        if values["interval"] <= 0 or values["warmup_frames"] < 0 or not 1 <= values["port"] <= 65535:
            raise ValueError("端口、采样间隔或暖机帧数配置无效")
        out = Path(values["output_dir"] or (_app_dir() / "mask_perf_results")).expanduser().resolve()
        primary_comp, primary_attr = values["primary_metric_key"].rsplit(".", 1)
        return argparse.Namespace(bin_dir=Path(values["bin_dir"]).expanduser().resolve(), project_dir=Path(values["project_dir"]).expanduser().resolve(), state_dir=out / ".state", output_dir=out, project=values["project"], component=primary_comp, attribute=primary_attr, metrics=values["metrics"], primary_metric_key=values["primary_metric_key"], sync_counter=values["sync_counter"], report_prefix=values["report_prefix"], port=values["port"], url=values["url"], transport=values["transport"], interval=values["interval"], warmup_frames=values["warmup_frames"], passive=values["passive"], no_auto_start=False)

    def start_session() -> None:
        monitor = session.get("monitor")
        if monitor is not None and monitor.worker.is_alive():
            return
        try:
            run_options = build_options()
            save_current(False)
        except (ValueError, OSError) as exc:
            messagebox.showerror("配置错误", str(exc))
            return
        for key in metric_keys:
            ui_samples[key] = []
            ui_summaries[key] = {}
            open_window(key)
        session["monitor"] = PerfMonitor(run_options, events)
        session["close_requested"] = False
        start_button.config(state="disabled")
        stop_button.config(state="normal")
        status_var.set("正在等待外部 MVP…" if passive_var.get() else "正在启动 MVP…")
        session["monitor"].start()

    def request_stop() -> None:
        monitor = session.get("monitor")
        if monitor is None or not monitor.worker.is_alive():
            return
        stop_button.config(state="disabled")
        status_var.set("正在停止并生成报告…")
        monitor.stop()

    def on_close() -> None:
        monitor = session.get("monitor")
        if monitor is not None and monitor.worker.is_alive():
            session["close_requested"] = True
            request_stop()
        else:
            for key in list(windows):
                close_window(key)
            root.destroy()

    def drain_events() -> None:
        try:
            while True:
                event = events.get_nowait()
                kind = event["kind"]
                if kind == "status":
                    status_var.set(event["text"])
                elif kind == "warning":
                    status_var.set("警告：" + event["message"])
                elif kind == "error":
                    status_var.set("错误：" + event["message"])
                elif kind == "schema":
                    schema_var.set("同步计数器：" + (event.get("counter_key") or "未发现（轮询模式）") + "    来源：" + event.get("counter_selection", "unknown"))
                elif kind == "sample":
                    key = event.get("metric_key")
                    if key in ui_samples:
                        ui_samples[key].append(dict(event.get("sample") or {}))
                        ui_summaries[key] = dict(event.get("summary") or {})
                        item = windows.get(key)
                        if item and item[0].winfo_exists():
                            draw_metric(item[1], ui_samples[key], ui_summaries[key], key, item[2])
                elif kind == "finished":
                    start_button.config(state="normal")
                    stop_button.config(state="disabled")
                    artifacts = event.get("artifacts") or {}
                    status_var.set("已停止。数据：" + (artifacts.get("json") or "未生成"))
                    if session["close_requested"]:
                        root.after(100, on_close)
                    elif artifacts.get("json"):
                        messagebox.showinfo(
                            "性能检测完成",
                            f"兼容报告已保存：\n{artifacts['json']}\n\n各属性统计已写入 JSON/CSV；可用 perf_report_viewer 打开。",
                        )
        except queue.Empty:
            pass
        if root.winfo_exists():
            root.after(100, drain_events)

    save_button.config(command=save_current)
    start_button.config(command=start_session)
    stop_button.config(command=request_stop)
    reopen_button.config(command=lambda: [open_window(key) for key in metric_keys])
    root.protocol("WM_DELETE_WINDOW", on_close)
    root.after(100, drain_events)
    if auto_var.get() and not options.no_auto_start and not passive_var.get():
        root.after(250, start_session)
    root.mainloop()
    return 0


def main(argv: list[str] | None = None) -> int:
    options = _parse_args(argv)
    try:
        return run_gui(options)
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
