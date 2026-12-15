# Skills、系统提示词与 CLI 分层拆分设计

> 本文档定义 **系统提示词（System Prompt）**、**渐进式 Skills（`skills/vcli/`）** 与 **CLI 发现命令分类拆分（`vision_cli`）** 的职责边界、目录搭建方案与 Token 控制规范。
>
> 注：下文部分示例路径保留了早期 `harness/` 外壳设计背景；当前仓库已清理旧 `harness/` 包并完成 `vision_cli/cli.py` + `vision_cli/command_specs.py` 惰性加载拆分，最新模块索引请以 [docs/agent/README.md](agent/README.md) 为准。

## 1. 文档元信息与边界

- **职责**：规范 Agent 提示词分层（L0 系统提示词 / L1 索引 Skill / L2 领域 Topic / L3 帮助手册按页检索）与 CLI 分级发现命令设计，将单次发现阶段上下文体量从 ~189 KB 压降至可控范围，同时不把安全边界寄托于提示词。
- **涉及入口**：
  - 系统提示词管理与注入：`harness/pipeline.py -> PROMPT_DEFINITIONS / load_harness_prompts()`、`harness/pi_agent.py -> build_command()`、`harness/workspace.py -> build_effective_prompt()`、`harness/run_manager.py`
  - Skills 渐进式读取：`vision_cli/domains/skill.py -> skill_list() / skill_show() / skill_context()`、`skills/vcli/SKILL.md`、`skills/vcli/topics/*.md`
  - CLI 发现与组件目录：`vision_cli/cli.py -> build_parser()`、`vision_cli/catalog.py -> list_types() / show_type()`、`vision_cli/domains/algo.py -> algo_list() / algo_info()`、`vision_cli/domains/script.py -> script_read()`
- **输入**：用户任务目标、`bin_dir` 下的 `Com_dll/*.dll` / `UITemplate/*.ui` / `Project/*.xml`、`MVP_Help.chm`（及解压页）与 `<bin_dir>/文档/`。
- **输出**：最小化上下文注入包（L0）、按需加载的 Markdown Skill 卡片（L1/L2）、按类过滤/精简的 CLI JSON 响应以及按页抽取的帮助文档片段（L3）。
- **依赖与耦合**：
  - `skills/vcli/*`、`vision_cli/catalog.py`、`vision_cli/domains/skill.py`、`vision_cli/domains/algo.py`：C0–C3（依赖仓库静态文档、本地 DLL/UI/模板 XML 与帮助文件，不依赖 `harness/`）。
  - `harness/pipeline.py`、`harness/pi_agent.py`：C1–C2（通过 `--system-prompt`、`--append-system-prompt`、`--skill` 与 `CliExecutor` 驱动 Agent）。
- **写入/副作用**：纯设计文档与只读配置；CLI 改造后所有发现命令保持只读、无写盘副作用。
- **测试**：`tests/test_cli_contracts.py`、`tests/test_cli_subcommands.py`、`tests/test_script_domain.py`、`tests/test_harness_loop_and_agents.py`。
- **扩展点**：新增算法类别、新增领域 Topic（如 C 脚本/通讯/QApp）或新增本地文档索引源（L3 `doc` 域）。

---

## 2. 系统提示词 vs Skills：核心区别与划分准则

### 2.1 本质区别

| 维度 | 系统提示词（System Prompt） | Skills（`skills/vcli/`） |
|---|---|---|
| **加载时机** | **每一轮对话常驻注入**（随前缀每轮计费/命中 Cache） | **按需渐进加载**（平时只保留 L1 极简索引，用到哪个领域再读哪个 Topic） |
| **核心作用** | **立规矩、定身份、保底线、定输出格式**（Agent “如何思考与守规矩”） | **给知识、查配方、教用法、避深坑**（Agent “具体怎么操作某类工具/算法”） |
| **信息稳定性** | 极高，不随具体工程、具体算法或硬件变化 | 中低，随组件库、算子边界、脚本模板和业务方案演化 |
| **体积预算** | 越短越精越好（建议常驻核心规则 `< 1.5 KB`） | 允许展开细节，但按主题切割（L1 `< 1.5 KB`，单个 L2 Topic `1–3 KB`） |
| **适用内容** | 高频通用原则、绝对不能违反的行为规范、阶段性 JSON/文本契约 | 算子选型树、XML/槽位规范、C 脚本缓冲区结构、通讯配置流程、组件属性字典 |

> 注意：**提示词与 Skills 都不是安全边界**。写盘锁检查（`xml_store.assert_no_holders()`）、`--apply` 门禁、`ExecutionPolicy` 与 `WriteGuard` 必须在代码中硬强制执行。

### 2.2 一句话判定标准

- **只要满足“几乎每次任务都要用到 + 违反一次就会把事做坏 + 不绑定具体组件细节 + 控制在几行内说清” → 放进系统提示词。**
- **只要满足“只在某类任务才用到 + 包含长示例/参数名/枚举清单/API 签名 + 随软件版本或算法扩展会不断增加” → 放进 Skills 或按页检索的知识库。**

---

## 3. 哪些放进系统提示词（按本仓库注入机制）

结合 `harness/pipeline.py` 与 `harness/pi_agent.py` 当前机制，系统提示词拆为**常驻全局基座**与**阶段任务提示词**两层：

### 3.1 常驻全局附加提示词（`pi_append_system`，所有交互通用）

这部分应保持简短稳定，只放 **5 类最高频核心规则**：

1. **事实来源原则**：所有工程结构、组件名、属性名、槽位名必须以 `vision_cli --json` 读回结果或磁盘真实 XML 为准，严禁凭记忆编造。
2. **两阶段修改语义**：离线修改命令默认只预览，显式 `--apply` 才写盘；在线 WebApi 写入统一使用 `attr set ... --strict`（需重启保留则加 `--persist`），不混淆离线与在线。
3. **Token 与探索纪律**：禁止一次性拉取全量目录或长源码；优先使用分类过滤、`--summary`、`--compact` 与 `--head/--tail` 增量探测，评价运行优先使用 `host eval --compact`。
4. **宿主环境硬约束**：理解 `MVPlatform.exe` 原生文件打开通常只解析 `<bin_dir>/Project` 目录下的工程；`--project-dir` 隔离目录用于离线构建与静态验证。
5. **诚实汇报与失败处理**：如实上报命令行返回码、校验错误与未覆盖项；若命令失败或环境受限，立即停在证据处并说明阻断原因。

### 3.2 阶段专用提示词（仅在对应流程触发时注入）

已定义于 `harness/pipeline.py -> PROMPT_DEFINITIONS`，不混入无关任务：

- `blueprint_system` / `repair_feedback`：仅在自动规划搭建与修复蓝图 JSON 时注入，约束 JSON 结构、自动布局（不算像素坐标）与可观测节点保留。
- `optimizer_tune`：仅在参数自适应网格未达标时注入，约束候选参数输出格式 `{"params": ...}`。
- `workspace_analyze`（`DEFAULT_ANALYZE_SYSTEM_PROMPT`）：仅在点击工程分析/理解时注入，约束输出 `requirements_text` 与 `plan_notes` 两段摘要。

---

## 4. 哪些放进 Skills（三层渐进式披露体系）

结合 `<bin_dir>/文档/`（实操规范与踩坑总结）与 `<bin_dir>/MVP_Help.chm`（官方 572 页组件手册，已解压至 `<bin_dir>/AgentToolkit/chm_out/` + `toc.hhc`），建议按 **L1 → L2 → L3** 搭建：

```text
L0 System Prompt (常驻 ~1 KB)      -> 守则、事实来源、最小探索纪律、输出契约
        │
        ▼
L1 skills/vcli/SKILL.md (~1.5 KB)  -> 命令域速查、4类任务路由表、选型决策树
        │
        ├─▶ L2 skills/vcli/topics/*.md (每份 1~3 KB，源自 <bin_dir>/文档/)
        │     ├─ algorithms.md           内置算子分类边界、LinkAttr、常见枚举坑
        │     ├─ project-build.md        XML骨架、连线与布局规范、多槽扩展
        │     ├─ c-script.md             OnImageProc/REGION_HANDLE/ROIBuff/MVPScriptTest
        │     ├─ comms-qapp.md           TCP/串口/PCP/PLC 联调、QApp UI与模拟器
        │     ├─ host-runtime.md         后台启停、host eval --wait --compact、snap锁帧
        │     └─ acceptance-optimize.md  E0~E3 验收标准与调优策略
        │
        └─▶ L3 本地帮助手册按页检索 (零常驻，单次返回 1~2 KB)
              └─ <bin_dir>/AgentToolkit/chm_out/toc.hhc + *.htm + <bin_dir>/文档/
                 通过 `vcli doc search/show` 按组件名/章节仅抽单页清洗文本
```

### 4.1 明确放进 L1（`skills/vcli/SKILL.md`）的内容

- 各命令域一句话作用索引（含 `--json` 与 `--apply` 契约）。
- **高频选型决策树**（解决新会话先试错好几轮才定方案的问题）：
  - **规则固定、无大角度旋转、背景干净** → 内置算子链（`模版/形状匹配 + LinkAttr -> 测量/斑点/识别`）。
  - **大角度旋转（如 `-90°~+90°`）、强丝印/孔环背景干扰、需定制几何聚类/掩膜** → 直接走 `C语言脚本对象`（`script read/test/write`）在 `ROIBuff` 上实现，避免先花多轮强调通用斑点工具。
  - **多检测器汇聚结果** → `检测结果综合` + `route slot-add`。
- `skill show <topic>`、`skill context --project <name>` 与 `doc search/show` 的调用入口。

### 4.2 明确放进 L2（`skills/vcli/topics/*.md`）的内容

直接把 `<bin_dir>/文档/` 的精华结构化为按需卡片，不让智能体现场通读几万字节的长手册：

1. **`algorithms.md`**（提炼自 `项目工具全景与快速上手.md`、`MVP图像预处理工具算子手册.md`）：
   - 算法类别边界（`preprocess / locate / measure / inspect / script`）与常见高频工具清单。
   - `<LinkAttr>` 绑定模式（如 `位置参考 <- 模版匹配工具-X.当前位置`）。
   - 已实测的高发坑提示（如运行时枚举以 `attr info` 返回的 `range` 为准，例：`PowerCV` 局部二值化实为 `局部自适应二值化`；`斑点融合到原图` 行为特征等）。
2. **`c-script.md`**（提炼自 `MVP平台C语言脚本编程指导书-摘要.md` 与 `MVP平台C语言脚本编程规则.md`）：
   - `OnImageProc` / `OnInit` / `main()` 最小骨架与 `REGION_HANDLE`（`ver=1, left, top, right, bottom`）/`ROIBuff` 连续缓冲结构。
   - `ADD_DOUBLE_PROP` / `ADD_BOOL_PROP` 动态属性机制及“运行时可 `attr set`，但不直接写回静态 XML 顶层标签”的边界说明。
   - `script write` 自动 GBK 编码与 `MVPScriptTest.exe` 离线预编译标准流。
3. **`project-build.md`**（提炼自 `MVP工程连线与布局规范.md`）：
   - 工程最小闭环拓扑、画布组件与检测器内工具的区别、正交连线坐标规范、多槽扩展规则。
4. **`comms-qapp.md`**（提炼自 `MVP-PCP联调配置手册.md` 与 `<bin_dir>/文档/Qapp/*`）：
   - `检测结果综合` 接串口/TCP/UDP/PCP/PLC 的先读后写步骤、`QAppSimulator` 与界面绑定文件规范。
5. **`host-runtime.md` & `acceptance-optimize.md`**：
   - `host eval --wait --compact` 单命令闭环、真实心跳/计数器字段名（`虚拟相机设备.发送帧数`、`检测结果综合.检测总数 / 不合格数`、`图像检测器.是否合格 / 总处理时间`）、`snap` 帧锁定分级与 E0–E3 验收口径。

### 4.3 明确留在 L3（不进 Skill 文件，按页检索）的内容

- **`MVP_Help.chm` 572 页全量属性说明**：例如某个冷门 3D 相机、通讯组件或特定算子每个输入/输出参数的具体算法公式与边界说明。
- **全量历史工程样本源码与超长 `.c` 示例**：只在需要参考时按文件名+行区间抽取片段，不放进 Skill。

---

## 5. CLI 命令分类与拆分改造方案

实测当前发现阶段的主要输出膨胀来自一次性吐全量且缺少分类/精简参数：`catalog list --json` 单次 **`59,762 B`**（132 项）、`algo list --json` 单次 **`36,344 B`**（76 项）、`catalog show --json` 单次 **`11,054 B`**（历史模板列表占 `4,805 B`）、`algo info --json` 单次 **`7,706 B`**（`sample_props` 占 `2,067 B`）。

### 5.1 组件目录与算法展示命令拆分

| 命令域 | 改造目标 | 建议参数/子命令设计 | 预期输出体量控制 |
|---|---|---|---|
| **`catalog list`** | 先看分类目录，再按类检索，默认支持精简 | `--summary`（只返回各大类名称与数量统计）<br>`--category <camera\|detector\|preprocess\|locate\|measure\|inspect\|flow\|comm\|script>`<br>`--search <关键词>`<br>`--compact`（省略 `template` 对象与 `children`） | `--summary` `< 500 B`<br>单类 `--compact` `< 2 KB` |
| **`catalog show <type>`** | 默认看结构要点，按需展开历史工程模板 | `--compact`（只输出 `kind / library_dlls / ui_schema / best_template`，省略全量 `templates[]` 与 `projects[]`） | `< 1.5 KB` |
| **`algo list`** | 已支持 `--category/--lib/--ready-only`，补齐摘要与检索 | `--search <关键词>`<br>`--compact`（只保留 `name / category / status / library_dlls`） | 全量 `--compact` `< 5 KB`<br>按类 `< 1.5 KB` |
| **`algo info <type>`** | 与 `catalog show` 对齐精简模式 | `--compact`（只保留 `library_dlls / schema_verified / ui_schema(inputs,links,outputs) / 1条模板`，省略长 `sample_props` 与全部历史模板） | `< 1.5 KB` |
| **`script read <file>`** | 避免读 50 KB 参考脚本爆上下文 | 补充 `--head <N>` 与 `--range <start>:<end>`（与现有 `--tail` 对称） | 按需 `< 3 KB/次` |
| **`doc`（新增只读域）** | 对接本地 `<bin_dir>/文档/` 与 `chm_out/` 572 页 | `vcli doc search <关键词> [--source chm\|user\|all] --json`<br>`vcli doc show <标题或组件名> [--compact] --json` | 单次列表 `< 1 KB`<br>单页抽取 `< 2 KB` |

### 5.2 推荐的统一类别表（`catalog` 与 `algo` 对齐）

建议将 132 类组件统一映射到如下顶层分类，避免 `catalog` 只有 `factory/script` 而 `algo` 有 5 个小类的割裂：

| 一级分类 | 说明 | 代表组件/工具 |
|---|---|---|
| `camera` | 图像采集与触发源 | `虚拟相机设备`、2D/3D 相机、定时触发器 |
| `detector` | 检测容器与并行容器 | `图像检测器`、`并行图像检测器`、标定检测器 |
| `preprocess` | 图像增强与前处理 | `图像预处理工具`、滤波/形态学/二值化 |
| `locate` | 定位与模板匹配 | `模版匹配工具`、`形状匹配工具` |
| `measure` | 几何查找与尺寸测量 | `直线查找工具`、`圆查找工具`、`边对测量工具`、`距离测量工具` |
| `inspect` | 缺陷、斑点与识别 | `斑点分析工具`、`颜色统计工具`、`二维码识别工具`、`自动OCR识别工具` |
| `script` | 自定义 C/HCV 脚本 | `C语言脚本对象`、`C语言脚本组件` |
| `flow` | 流程汇聚、条件与数据控制 | `检测结果综合`、`槽位连接线`、`WebApi服务` |
| `comm` | 外部设备通讯与存储 | `串口通讯组件`、`TCP服务器/客户端`、`UDP`、`PCP/PLC` |

---

## 6. 优化后的 Agent 标准调用流（L0 → L3 闭环）

```text
[L0] System Prompt: 只信 CLI 真实返回；离线先预览后 --apply；发现命令优先摘要/分类
   │
   ▼
[L1] 读 skills/vcli/SKILL.md -> 根据需求选定大类路径（内置算法链 vs C脚本 vs 通讯）
   │
   ▼
[L2] 按需拉取对应 Topic + 分类轻量发现：
     - python -m vision_cli skill show <topic> --json
     - python -m vision_cli catalog list --summary --json
     - python -m vision_cli algo list --category <cat> --compact --json
     - python -m vision_cli algo info <type> --compact --json
   │
   ▼
[L3] 若对某个组件属性物理语义不确定，按单页抽帮助：
     - python -m vision_cli doc search <关键词> --json
     - python -m vision_cli doc show <章节/组件> --json
   │
   ▼
[构建与验证] project sync / script write(--apply) -> host eval --wait --compact -> diagnose --live
```

按此拆分实施后，发现与查证阶段的 CLI 输出与文档注入可维持单步 `0.5~3 KB`，从根源上消除全量列表和重复试错造成的 Token 消耗，同时让官方 `MVP_Help.chm` 与自建 `<bin_dir>/文档/` 真正成为可检索、低成本的工程知识底座。
