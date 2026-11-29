# ACP CLI 设计草案（v0.1）

> 状态：草案 / 已通过 headless 最小闭环实测（2026-11-26）
> 依据：`D:\ACP\ACP2.5.v524` 的官方文档、示例脚本与两次进程内探针
> 适用：`ACP 2.5.v524`，Windows x64
> 关联：`VisionCLI/mvpcli`（MVP/QApp/PCP 已实现的统一骨架）

---

## 1. 目标与边界

### 1.1 目标

为 ACP 训练平台提供一套**给 agent 用**的命令行，覆盖"数据集 → 训练 → 评估 → 导出"的确定性流程，并与 MVP 的部署环节对接。

### 1.2 明确不做

| 不做 | 原因 |
|---|---|
| 标注界面的绘制/拖框 | 人机交互，无稳定语义接口 |
| 训练曲线实时可视化 | 看图判断，属于 GUI |
| 模型结构编辑器 | 交互式，且不属于批量任务 |
| 替代 ACP 主界面 | ACP 仍给人用，CLI 只做可自动化部分 |

### 1.3 与另外三个软件的定位差异

| | MVP | QApp | PCP | ACP |
|---|---|---|---|---|
| 定位 | 视觉运行时 | 上层界面/流程 | 下位机通讯与 IO | 模型训练 |
| 通道 | WebApi HTTP | QAppSimulator JSON Lines | 文件 + 私有协议 | `import ACP` Python API |
| 任务时长 | 毫秒~秒 | 秒 | 秒 | **分钟~小时** |
| 并发约束 | 无 | 无 | 无 | **GPU 串行** |

---

## 2. 调研结论（已确认，来自官方文档）

### 2.1 三种入口

| 入口 | 形态 | 说明 |
|---|---|---|
| `import ACP` | 内嵌解释器模块 | 文档明确支持，最灵活 |
| `python_script` | `ACP_Console.yaml` 指定脚本 | `main()` 返回 `True` = 接管模式 |
| 内置命令行循环 | `help/get/set/start/stop/exit` | 输出为文本，结构化能力弱 |

`ACP_Console.yaml` 关键字段：

```yaml
python_script: "SimpleSopUi/main.py"   # 留空则直接进入命令行模式
project: "new"                          # Project/<名>/，仅名称
auto_start: false
log_level: "info"
```

### 2.2 已确认 API

```python
ACP.loadProject(name: str) -> None          # name="" 表示卸载
ACP.saveProject(name: str) -> None
ACP.getAttrVal(name: str) -> str
ACP.setAttrVal(name: str, val: str) -> bool

ACP.getDatasetFiles(com_name: str) -> dict[str, DS_FileInfo]
ACP.getAnnotationInfo(com_name: str) -> tuple[dict, dict]
ACP.setAnnotationInfo(com_name: str, labels: dict, annos: dict) -> bool
ACP.getPredictInfo(com_name: str) -> dict[str, list[DS_AnnoInfo]]
ACP.getAttrOptions(name: str) -> str            # 实测存在，文档未提及
```

以上全部是 pybind11 builtin（`PyCapsule`），**Python 侧拿不到签名**，参数个数/类型错误只会抛 `TypeError`，必须按文档调用并在 CLI 里做参数校验。

实测行为：`getAttrVal` 对不存在的组件/属性返回**空字符串**而不是抛异常，因此"空串"同时表示"不存在"和"值为空"，CLI 需要额外区分（可先用 `getAttrOptions` 或 `.prj` 校验存在性）。

属性名格式：`组件名.属性名`，嵌套用 `.`（如 `DataSet-0.子属性.值`）。

### 2.3 回调（模块级函数自动注册）

```python
def on_result(ds_name, results, image_np): ...   # 每帧推理完成，GIL 已持有
def on_log(level, msg): ...                     # 无 GIL，只能写队列
def on_acp_event(major_id, minor_id, data): ... # 内核线程，GIL 已持有
```

线程安全约束（文档明确）：

| 回调 | 线程 | GIL | 可操作 Qt |
|---|---|---|---|
| `on_result` | ACP 工作线程 | 已持有 | 否 |
| `on_log` | spdlog 异步线程 | **未持有** | 否 |
| `on_acp_event` | ACP 内核线程 | 已持有 | 否 |

> `on_log` 不能访问任何 Python 对象（会死锁），只能 `queue.put`。

### 2.4 事件常量

```text
EVENT_MAJOR_UPDATE_OUTPUT            输出属性变化
EVENT_MAJOR_BUILD_DATASET_COMPLETE   数据集划分完成
EVENT_MAJOR_TRAIN_COMPLETE           训练正常结束
EVENT_MAJOR_TRAIN_TERMINATE          训练被中止
EVENT_MAJOR_EXPORT_MODEL_COMPLETE    模型导出完成
EVENT_MAJOR_INFER_DATASET_COMPLETE   全量推理结束
EVENT_MAJOR_IMAGE_PROC_FINISHED      单帧处理结束
EVENT_MAJOR_LOG_MSG                  平台日志

EVENT_MINOR_FROM_ATTRIBUTE           由属性变化触发
EVENT_MINOR_FROM_COMPONENT           由组件内部触发
```

### 2.5 动作均通过写属性触发

```python
ACP.setAttrVal("组件管理器.启停开关", "true")        # 流水线启停
ACP.setAttrVal(f"{alg}.开始训练", "true")
ACP.setAttrVal(f"{alg}.中止训练", "true")
ACP.setAttrVal(f"{alg}.数据集推理", "true")
```

---

## 3. 总体架构

### 3.1 接入方式：桥脚本（推荐），不用内置文本循环

```
acpcli (Python, 命令解析/输出/job 管理)
   │  stdin/stdout：一行一条 JSON
   ▼
acpcli_bridge.py  (以 python_script 方式被 ACP_Console 加载，接管模式)
   │  import ACP
   ▼
ACP_Console.exe / ACP 内核
```

理由：

1. 与 `QAppSimulator` 的 JSON Lines 模式同构，CLI 侧可复用既有连接代码；
2. 输出可结构化，不必解析中文文本；
3. 事件可即时转成 JSON 事件行，供 job 状态落盘。

### 3.2 协议草案

请求：

```json
{"id": 1, "cmd": "attr.get", "args": {"name": "组件管理器.当前工程名称"}}
```

响应：

```json
{"id": 1, "status": "ok", "data": "new"}
{"id": 1, "status": "error", "code": "NOT_FOUND", "message": "...", "hint": "..."}
```

事件（异步推送，无 id）：

```json
{"event": "acp", "major": "TRAIN_COMPLETE", "minor": "FROM_COMPONENT", "component": "YoloDet-0"}
{"event": "log", "level": 2, "msg": "..."}
{"event": "result", "dataset": "DataSet-0", "count": 12, "time_ms": 31.5}
```

### 3.3 进程模型

| 模式 | 说明 | 用途 |
|---|---|---|
| 常驻 | `acpcli` 启动一次 ACP_Console，后续命令复用同一进程 | 训练/交互式批量 |
| 一次性 | 每条命令起一个进程，执行完退出 | 只读查询 |

默认常驻：拉起进程开销大（实测冷启动约 25–30 秒，含 4 个 DLL 与多个 ONNX 模型加载），且训练状态必须留在进程内。

**headless 已实测成立**：`python_script` 指向一个不创建 `QApplication` 的脚本、`main()` 返回 `True`，进程正常执行并退出（`EXIT=0`），工程加载成功。

---

## 4. 命令树

```
acpcli
├─ status                              进程 / 工程 / 通道 / GPU
├─ project  list|info|load|save|new
├─ dataset  files|stats|split|labels|annos
├─ train    start|status|stop|log
├─ eval     run|predict|report
├─ model    export|verify
├─ job      list|status|logs|stop
├─ attr     get|set
└─ bridge   start|stop|status          桥进程管理（高级）
```

### 4.1 命令与底层映射

| 命令 | 底层调用 | 备注 |
|---|---|---|
| `project load <名>` | `ACP.loadProject` | 名不含路径 |
| `project save` | `saveProject(getAttrVal("组件管理器.当前工程名称"))` | |
| `project info --json` | 离线解析 `Project/<名>.prj`（**GBK JSON**） | 不需要启动 ACP |
| `dataset files <组件>` | `getDatasetFiles` | |
| `dataset stats --json` | `getDatasetFiles` + `getAnnotationInfo` | 数量/类别/空标/重复 |
| `dataset split --ratio 0.8` | `getAnnotationInfo` → 划分 → `setAnnotationInfo` → `saveProject` | 等 `BUILD_DATASET_COMPLETE` |
| `train start --algo X` | `setAttrVal(f"{X}.开始训练","true")` | **返回 job_id**，不阻塞 |
| `train stop` | `setAttrVal(f"{X}.中止训练","true")` | 等 `TRAIN_TERMINATE` |
| `train status --json` | 读算法组件的训练状态/进度属性 | 属性名待确认 |
| `eval run --algo X` | `setAttrVal(f"{X}.数据集推理","true")` | 等 `INFER_DATASET_COMPLETE` |
| `eval predict --json` | `getPredictInfo` | 输出每图预测 |
| `model export --out` | 触发导出 → 等 `EXPORT_MODEL_COMPLETE` | 默认指向 MVP `infer_model` |
| `attr get/set` | `getAttrVal/setAttrVal` | 通用兜底 |

### 4.2 示例

```powershell
acpcli project load new
acpcli dataset stats --json
acpcli dataset split --ratio 0.8 --json
acpcli train start --algo YoloDet-0 --json
# {"job_id":"t-20261126-001","algo":"YoloDet-0","state":"running"}
acpcli job status t-20261126-001 --json
acpcli model export --out D:\vision_work\bin_win64\Project\demo800_600\infer_model --json
```

---

## 5. Job 子系统（ACP 独有）

### 5.1 为什么必须单独做

| 事实 | 后果 |
|---|---|
| 训练耗时分钟~小时 | 命令不能同步等待 |
| 只能在事件回调里得知完成 | 必须订阅 `on_acp_event` |
| 进程崩溃会丢失全部进度 | 状态必须落盘 |
| GPU 单卡 | 必须串行排队 |

### 5.2 状态文件

`VisionCLI/.jobs/acp/<job_id>.json`：

```json
{
  "id": "t-20261126-001",
  "kind": "train",
  "algo": "YoloDet-0",
  "state": "running",
  "started_at": "2026-11-26T14:02:11",
  "updated_at": "2026-11-26T14:31:02",
  "progress": null,
  "result": null,
  "error": null,
  "log_tail": ["..."]
}
```

`state` 取值：`pending | running | done | failed | aborted | lost`

- `lost` 表示桥进程消失但未见终态事件，需人工确认。

### 5.3 并发规则

1. 同一时刻只允许一个 `train`/`eval` 任务；
2. 新任务入队，`job list` 可见 `pending`；
3. `eval` 可在 `train` 完成后自动触发（`--then eval`）。

---

## 6. 输出契约

统一信封（与 MVP 侧 `--json` 对齐）：

```json
{"ok": true, "data": {}, "error": null}
```

| 退出码 | 含义 |
|---|---|
| 0 | 成功 |
| 1 | 语义失败（未加载工程、任务失败） |
| 2 | 参数错误 |
| 4 | 数据/结构问题（数据集为空、类别不一致） |
| 5 | 通道不可用（桥未启动、ACP 未运行） |

长任务命令（`train start`）成功返回 `job_id`，不以任务结束作为退出条件。

---

## 7. 与 MVP 的衔接

```
acpcli model export --out <MVP工程>/infer_model
        ↓
mvpcli mvp project validate <工程>       # 结构校验
mvpcli mvp start                         # 自动加载 + 运行 + WebApi
mvpcli mvp snap 图像检测器-N --json       # 取图 + 指标
```

约定：

1. 导出目录默认 `Project/<工程>/infer_model/`，与 MVP 的 `ACP2推理工具` 期望路径一致；
2. 导出后自动调用一次 `mvpcli project validate`（可 `--no-verify` 关闭）；
3. 跨工具调用失败不回滚导出，只报错并提示。

---

## 8. 待现场确认（不阻塞 P0）

| # | 问题 | 确认方式 |
|---|---|---|
| 1 | 内置命令行 `get/set` 精确语法 | 运行 `ACP_Console.exe` 输入 `help` |
| 2 | 训练进度属性名 | `attr get` 遍历算法组件属性 |
| 3 | 导出模型的触发属性名与产物路径 | 同上 |
| 4 | 推理结果是否落盘、落哪 | 文档未写，需实测 |
| 5 | ~~`.prj` 是否可解析文本~~ | **已确认：GBK 编码的 JSON** |
| 6 | ~~是否支持无 QApplication 的 headless~~ | **已确认：支持** |

新增待确认：

| # | 问题 |
|---|---|
| 7 | 如何枚举"当前工程有哪些组件"（`ACP` 模块无列表 API；可从 `.prj` 解出，但运行中被修改时以内存为准） |
| 8 | ~~训练进度是否有可读属性~~ → **已确认：`训练进度` / `推理进度` / `建立数据集进度`（0–100）** |

已确认的动作属性（来自 `SimpleSopUi/train.py`）：

| 用途 | 属性 |
|---|---|
| 开始训练 | `<算法>.开始训练 = true` |
| 中止训练 | `<算法>.中止训练 = true` |
| 数据集推理 | `<算法>.数据集推理 = true` |
| 导出模型 | `<算法>.导出推理模型 = true` |

导出进度**没有真实属性**，官方示例也是模拟爬升（`train.py:123` 注释明确说明）。

---

## 9. 分阶段实施

| 阶段 | 内容 | 验收 |
|---|---|---|
| P0 | 桥脚本 + `status` / `project` / `dataset stats` / `attr` | 能读工程名、数据集统计、任意属性 |
| P1 | `job` 骨架 + `train start/status/stop` | 起训练 → 状态落盘 → 正常结束 |
| P2 | `eval` / `model export` + MVP 联动 | 导出 ONNX 后 MVP 能加载并出图 |

### P0 交付物

```
VisionCLI/mvpcli/acpops.py       命令实现
VisionCLI/mvpcli/acp_bridge.py   被 ACP_Console 加载的桥脚本（独立运行）
VisionCLI/docs/ACP-CLI设计草案.md 本文
```

---

## 10. 风险

| 风险 | 说明 | 缓解 |
|---|---|---|
| 桥进程崩溃 | 训练中断、状态丢失 | job 状态落盘 + `lost` 标记 + 日志尾部 |
| GPU 争用 | 多人/多任务同时训练 | 单任务队列 + 启动前检查显存 |
| 回调线程限制 | `on_log` 无 GIL | 只写 `queue.Queue`，由主线程落盘 |
| 版本漂移 | API 可能随 ACP 版本变化 | `status` 里输出 ACP 版本，命令入口做能力探测 |
| 路径越界 | `D:\ACP` 在 VISionCLI 工作区之外 | 路径写进 `paths.py` 的可配置项，不硬编码 |

---

## 11. 与现有骨架的复用

| 现有模块 | 复用方式 |
|---|---|
| `paths.py` | 增加 `ACP_DIR`、`ACP_EXE`、`ACP_YAML`、`ACP_PROJECT_DIR` |
| `procs.py` | 进程启停/存活检查 |
| `projectops.protected_write` | **不适用**（`.prj` 若为二进制则只读；文本才用） |
| `taskgate.py` | 若 ACP 需管理员，可复用提权任务 |
| `--json` / 退出码 | 直接沿用 |

---

## 12. 实测记录（2026-11-26）

### 12.1 环境与做法

临时把 `ACP_Console.yaml` 的 `python_script` 指向探针脚本（不建窗口、`main()` 返回 `True`），运行 `ACP_Console.exe`，结果写入 JSON。**测试后已还原 yaml**。

### 12.2 结果

| 项 | 结果 |
|---|---|
| headless 运行 | ✅ `EXIT=0`，无窗口，正常退出 |
| 冷启动耗时 | 约 25–30 秒（4 个 DLL + 多个 ONNX 模型） |
| `ACP.loadProject("new")` | ✅ 成功，日志出现 `new:加载工程成功!` |
| `getAttrVal("组件管理器.当前工程名称")` | ✅ 返回 `new` |
| `getAttrVal` 对不存在项 | 返回 `""`（不抛异常） |
| `getDatasetFiles` | 可调用；组件名不存在时返回空 dict |
| 模块函数签名 | 全部为 pybind11 builtin，`inspect.signature` 不可用 |
| 额外发现 | `getAttrOptions`、自定义组件基类 `ACP_PyObject` |

### 12.3 `.prj` 结构（离线可解析）

`Project/new.prj`：GBK 编码的 JSON，顶层只有一个键 `组件管理器`，内含 43 项：

- `加载的组件库 = ACP_BasePack;PaddleDL;PowerDL;TorchDL;`
- 工厂名（`DataSource`、`YoloRotDet`、`PaddleOcrRec`…，值均为空）
- 实例名（`DataSource-1`、`YoloRotDet-5`、`槽位连接线-6`…）

工程附属目录：`Project/<名>/<组件>/images/*.png` + `images_info.json`（数据集与标注）。

### 12.4 对设计的影响

1. `project info` / `project ls` 改为**纯离线**，不启动 ACP（启动一次要 30 秒，太贵）；
2. 组件枚举以 `.prj` 为准，运行中改动以内存为准；
3. 空串歧义必须由 CLI 层消解，不能让 agent 自己判断；
4. 常驻模式得到验证，`status` 需要报告"进程已启动多久"以区分冷启动中与就绪。

---

## 13. P1/P2 落地与验证（2026-11-26）

| 项 | 状态 |
|---|---|
| `acpjob.py` 任务状态存储（`.jobs/acp/<id>.json`） | 已实现 |
| 桥脚本动作模式（train / export / infer，事件落盘 + 2 秒轮询停止标记） | 已实现 |
| `acp train start/status/stop`、`acp job list` | 已实现 |
| `acp eval run`、`acp model export` | 已实现（管路，未跑真实任务） |
| `acp bridge install/uninstall/status` | 已实现（写 yaml 前备份） |

端到端验证（用不存在的算法名，不触发真实训练/导出）：

```
train start  → pid 17788, state=running（20 秒后仍存活）
train stop   → state=aborted，进程退出
export start → 触发失败被捕获，state=failed，
               error="触发失败：不存在的算法-99.导出推理模型"
```

结论：**动作触发失败能被准确识别**（`setAttrVal` 返回 False 时立即失败，不会空等到超时）。

已知限制：

1. **真实训练/推理/导出未跑**（耗时、GPU、需要有效算法组件）；
2. `progress` 在假组件上为 `null`；真实组件应能读到 `训练进度` 等属性（未实测）；
3. 后台日志文件为空：ACP 自身输出未落到重定向文件；
4. 同一时刻只允许一个动作任务；
5. `--out` 只记录期望目录，不做产物搬运与校验（MVP 联动未实现）。

---

---

## 14. P2 实验：用 CLI 走通一次真实导出与 MVP 联动（2026-11-26）

### 14.1 实验设计

| 项 | 内容 |
|---|---|
| 假设 | 现有工程 `new` 的 `YoloRotDet-5` 已有训练产物，可直接导出，无需重新训练 |
| 变量 | 导出前后 `infer_model/infer.onnx` 的大小与 mtime |
| 步骤 | 备份 yaml → 记录 onnx 指纹 → 安装桥 → `model export` → 轮询状态 → 比对指纹 → `link` 校验 → 还原 yaml |
| 判定 | 状态 `done` 且 mtime 变化，且 MVP 引用全部 OK |
| 风险控制 | 不触发训练；导出本身可重复执行；yaml 全程可还原 |

### 14.2 结果

```
导出前: size=12498794  mtime=11:29:20
job e-20261126-143558: done（4 秒）
导出后: size=12498794  mtime=14:36:07
```

`link new`：

```
ACP2推理工具-8   PaddleOcrRec-7   OK   80.6MB
ACP2推理工具-8   YoloRotDet-5     OK   11.9MB
共 2 个引用，0 个有问题
```

### 14.3 关键发现：MVP 与 ACP 的耦合方式是“组件名”，不是路径

MVP 的 `ACP2推理工具` 属性里存的是：

```
选择数据源   = DataSource-1
输出AI组件   = PaddleOcrRec-7;YoloRotDet-5;
```

**没有模型文件路径**。因此：

- 联动校验应检查“名字在 ACP 工程里存在 + 该组件 `infer_model/infer.onnx` 存在”，而不是比对路径；
- 模型产物约定为 `Project/<ACP工程>/<组件>/infer_model/infer.onnx`；
- 训练产物另存于 `train_model/`（含 `results.csv`、曲线图、`args.yaml`）。

### 14.4 结论

P2 的控制链路与联动词法均已验证；唯一未验证的是“重新训练后导出”这一条（需要 GPU 时间），但导出动作本身已真实执行。

### 14.5 真实训练实验（1 epoch）

| 步骤 | 结果 |
|---|---|
| 普通权限执行 `train start --set "训练总轮数=1"` | **失败**：软链接创建失败 → 数据集为空 |
| 提权执行（`--via-task`） | 成功：30 秒完成 1 epoch |
| 训练产物 | `results.csv`、`results.png`、混淆矩阵、PR 曲线等 |
| 指标 | mAP50 = 0.174，mAP50-95 = 0.148（1 epoch，仅验证流程） |
| 导出 | 2 秒完成，`infer.onnx` mtime 14:36:07 → 14:43:34 |
| `link new` | 2 个引用全部 OK |

### 14.6 新发现：训练必须提权（软链接）

```
YoloRotDet-5:软连接错误: .../DataSource-1/images/01-0075.png
  <--> .../dataset/images/val/01-0075-0037.png (ACP_Algorithm.cpp:809)
onTrainning()错误: FileNotFoundError: Error loading data from ...\dataset\images\train
```

ACP 用 `CreateSymbolicLink` 把原图挂进 `dataset/images/{train,val}`。**Windows 普通用户默认无权创建软链接**，于是数据集为空、Ultralytics 直接退出（4 秒内 `TRAIN_TERMINATE`）。

结论：**训练（以及任何需要建数据集的算法）必须通过提权通道启动**，导出与推理不需要。CLI 侧建议在 `train start` 检测到非管理员时直接提示用 `--via-task`，而不是等 4 秒后失败。

附带确认：训练结束后 ACP 会清理软链接（`dataset/images/train` 回到 0 个文件），所以“训练后图片数变 0”是正常现象。

### 14.7 数据集与推理结果（离线）

标注数据的真实位置不是 `images_info.json`，而是**每个算法组件自己的 `train_config.json`**：

```
m_mapDSViewInfo        图片
m_mapDSAnnoInfo        标注（bbox / angle / label_name）
m_mapDSPredictResult   预测结果（含 confidence_patition）
m_mapDSLabelInfo       标签表
```

基于此新增两条离线命令，不需要启动 ACP：

```
$ mvpcli acp dataset new YoloRotDet-5
图片 84 张，已标注 44 张；标注框 128 个；bq=43, jhl=42, hzm=20, hs=14, ds=9

$ mvpcli acp eval result new YoloRotDet-5
有预测的图 84 张；预测框 252 个；平均置信度 85.4
```

### 14.8 推理结果不一致的结论

`acp eval run` 在提权通道下 10 秒完成、`推理进度=100`，但桥脚本 `getPredictInfo` 返回的每个图计数都是 0；而离线读 `train_config.json` 仍有 252 个框。

两种结果不一致。分三步定位（每次推理约 10 秒，用 `--set` 临时改参、`--restore` 还原）：

| 变量 | 结果 |
| --- | --- |
| `推理结果筛选=index<3` + `置信度阈值=0` | 252 框，但 confidence100 只有 3–20，均值 8.2，≥30 的 0 个 |
| `推理结果筛选=index<3` + `置信度阈值=0.3`（工程现值） | 0 框 |
| `推理结果筛选=`（空）+ `置信度阈值=0` | 84979 框（未做 NMS/筛选的原始候选） |

结论（都不是 bug）：

1. **`getPredictInfo` 的命名空间是算法组件名**（`YoloRotDet-5`），与 `getAnnotationInfo` 一致；传数据源组件（`DataSource-1`）返回空字典。早期桥脚本改用 `.数据源` 反而更错，已改回“算法优先、数据源兜底”。
2. **0 框是阈值过滤，不是结果缺失**：14:43 导出的 `infer_model/infer.onnx` 来自今天只训 1 轮的模型（mAP50=0.174），它的框置信度最高只有 20；`置信度阈值=0.3` 表示 30%，于是全部被滤掉。离线那 252 个框是 **2026-10-23 保存工程时写入的旧模型结果**（置信度 80–93），文件时间就是证据。

由此产生两条使用约定：

- `acp eval result` 输出带 `落盘时间`，明确它读的是“上次保存工程时的结果”，可能旧于最近一次推理。
- `job.result` 为空时附带 `hint`，提示先看 `置信度阈值`。

另外实测：`saveProject` 在无头模式下会把当前内存里的（空）预测写回 `train_config.json`，覆盖旧结果（ACP 自己会在 `BackupProject/<工程>/<时间戳>` 留全量备份，可原样还原）。因此桥脚本不做隐式保存。

### 14.9 数据集划分（split）离线实现

`训练集占比` / `锁定样本划分` 就是 `.prj` 里算法组件的普通属性，改它不需要启动 ACP：

```
mvpcli acp split new YoloRotDet-5 --ratio 80            # 预览
mvpcli acp split new YoloRotDet-5 --ratio 80 --apply    # 备份 -> GBK 写回 -> 读回校验
OK 已写入；备份: .backups/acp/new.prj（读回 80）
```

写入前备份到 `.backups/acp/<工程>.prj`，写后立刻读回比对，不一致自动回滚。注意它只改“下次建数据集时的比例”，已有的 `训练样本数/验证样本数` 要等下次训练重建数据集才会变。

---

*本文为设计草案；第 2、12、13、14 章为实测事实，其余为文档推导。*
