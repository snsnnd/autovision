# 性能报告查看器（`PerfReportViewer`）

`tools/mask_perf_monitor.py` 现在**只保存数据**：每次运行在 `mask_perf_results/`（或 `--output-dir`）下生成同时间戳的 `.json` 与 `.csv`，不再渲染 PNG。JSON 保留完整证据（`samples`、`discarded_samples`、`summary`、`artifacts`；多指标报告为 `metrics{key: {samples, discarded_samples, summary}}` 并带 `primary_metric_key`）。

## 1. 运行

```powershell
python tools/perf_report_viewer.py .\mask_perf_results\<report>.json
```

工具仅使用标准库 `tkinter` 绘图，不依赖浏览器或 `vision_cli` 运行时。

交互：

- 左键拖拽平移视图，滚轮以光标为中心缩放；
- 悬停显示精确 `帧 / 值 / counter / 时间 / gap`（`counter_gap`）；
- 顶部下拉切换指标（`metrics` 多指标报告）；
- 勾选“显示预热/丢弃帧”切换 `discarded_samples`（橙色点）；
- “重置视图”恢复全量坐标范围；
- 大数据量按像素列做 min/max 抽稀渲染，悬停仍命中完整数据。

## 2. 无窗口校验

```powershell
python tools/perf_report_viewer.py <report.json> --headless-check
```

只解析报告并输出 `primary` 与每个指标的 `samples/discarded/numeric` 计数，便于 CI 或脚本校验报告结构。

## 3. 打包 EXE

```powershell
powershell -ExecutionPolicy Bypass -File scripts\build_perf_report_viewer.ps1
```

通过 PyInstaller（`--onefile --windowed`）生成 `PerfReportViewer.exe`，默认输出到 `.state/perf_report_viewer/dist/`；可用 `-Python` 与 `-OutputDir` 覆盖解释器和输出目录。
