"""Static command discovery; importing this module never builds a parser or probes a host.

Metadata describes *potential* command effects, not an execution receipt or a
permission decision. ``mutating`` includes artifacts, device IO and process/session
changes, but excludes incidental caches, CLI history and memo-hint injection.
``effect_tier`` is a conservative effect category (not necessarily the default
invocation's effect). Preview/apply flags describe the command's own interface;
composite commands must still validate each child. Capabilities are supported
paths, not evidence that DLLs, a daemon, a device or a host are available.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, fields
from types import MappingProxyType
from typing import Any, Iterable, Mapping

SCHEMA_VERSION = 1


@dataclass(frozen=True)
class CommandCapability:
    """Declared routing support, independent of runtime requested/actual routing."""

    requires_host: bool = False
    requires_native: bool = False
    supports_native: bool = False
    supports_http: bool = False
    supports_direct: bool = True
    supports_daemon: bool = True
    supports_sandbox: bool = False


@dataclass(frozen=True)
class CommandSpec:
    operation: str
    domain: str
    action: str
    command: tuple[str, ...]
    summary: str
    owner: str
    mutating: bool
    effect_tier: str
    state: tuple[str, ...]
    side_effects: tuple[str, ...]
    supports_preview: bool
    supports_apply: bool
    supports_rollback: bool
    capability: CommandCapability

    def to_dict(self) -> dict[str, Any]:
        """Return a detached JSON-ready record; callers cannot mutate the registry."""
        record = asdict(self)
        for key in ("command", "state", "side_effects"):
            record[key] = list(record[key])
        return record


# Effects are potential maxima, deliberately distinct from CommandResult receipts.
# ``dynamic`` means an opaque/composite command may affect *any* state; it is not
# a read-only escape hatch. ``none`` means no intentional persistent/target change.
_EFFECTS = {
    "read": ("none", (), ()),
    "disk": ("applied_to_disk", ("project", "local"), ("write_files",)),
    "artifact": ("applied_to_disk", ("local",), ("write_artifacts",)),
    "runtime": ("applied_to_host_runtime", ("runtime",), ("write_runtime",)),
    "persist": ("conditional", ("runtime", "project", "local"), ("write_runtime", "queue_persist", "write_files")),
    "host": ("conditional", ("host", "runtime", "project", "local"), ("host_lifecycle", "write_files")),
    "device": ("conditional", ("device", "project", "local"), ("device_io", "write_files")),
    "session": ("conditional", ("session", "local"), ("session_lifecycle", "write_files")),
    "remote": ("conditional", ("remote", "local", "project"), ("remote_write", "write_files")),
    "dynamic": ("dynamic", ("project", "host", "runtime", "device", "session", "remote", "local"), ("delegated_effects",)),
}

_CAPABILITIES = {
    "local": CommandCapability(),
    "host": CommandCapability(requires_host=True, supports_native=True, supports_http=True),
    "optional_host": CommandCapability(supports_native=True, supports_http=True),
    "native_host": CommandCapability(requires_host=True, requires_native=True, supports_native=True),
    "sandbox": CommandCapability(requires_native=True, supports_native=True, supports_sandbox=True),
    "inspection": CommandCapability(supports_native=True, supports_http=True, supports_sandbox=True),
    "tune": CommandCapability(requires_native=True, supports_native=True, supports_http=True, supports_sandbox=True),
    "direct": CommandCapability(supports_daemon=False),
    "dynamic": CommandCapability(supports_native=True, supports_http=True, supports_sandbox=True),
}

# Explicit declarations, not inferred from action names or discovered at import.
# operation, CLI tokens, argparse summary, owner, effect profile, --apply, capability
_COMMAND_ROWS = (
    ('doctor', ('doctor',), '检查运行环境、DLL 与工程持有进程（支持 --repair-webapi）', 'vision_cli/domains/doctor.py:doctor_repair_webapi', 'disk', True, 'optional_host'),
    ('doctor.session', ('doctor', 'session'), '只读诊断当前用户会话/完整性级别/窗口站/OpenSSH/宿主是否同会话', 'vision_cli/domains/doctor.py:doctor_session', 'read', False, 'local'),
    ('onboard', ('onboard',), 'Agent 首轮自举：环境/宿主/缓冲区态势 + 规则与可执行工作流剧本', 'vision_cli/domains/onboard.py:onboard', 'read', False, 'optional_host'),
    ('recipe', ('recipe',), '按场景获取可直接执行的最小 CLI 工作流配方，可导出/执行为 flow', 'vision_cli/domains/onboard.py:recipe', 'dynamic', True, 'local'),
    ('catalog.list', ('catalog', 'list'), '列出可用组件/工具/脚本类型（支持分类与精简汇总）', 'vision_cli/cli.py:_catalog_list', 'read', False, 'local'),
    ('catalog.show', ('catalog', 'show'), '查看指定类型的属性、槽位与模板工程', 'vision_cli/cli.py:_catalog_show', 'read', False, 'local'),
    ('catalog.native_refresh', ('catalog', 'native-refresh'), '通过原生内核探测并刷新 native_catalog_cache.json', 'vision_cli/cli.py:_catalog_native_refresh', 'artifact', False, 'sandbox'),
    ('algo.list', ('algo', 'list'), '按组件库或类别列出 MVP 内置视觉算法工具', 'vision_cli/domains/algo.py:algo_list', 'read', False, 'local'),
    ('algo.info', ('algo', 'info'), '查看算法默认参数、LinkAttr、CHM 文档与在线 schema', 'vision_cli/domains/algo.py:algo_info', 'read', False, 'inspection'),
    ('algo.bench', ('algo', 'bench'), '通过原生 MVP_BaseLib 无头沙盒毫秒级批跑单个内置算子并导出渲染图', 'vision_cli/domains/algo.py:algo_bench', 'artifact', False, 'sandbox'),
    ('algo.auto_tune', ('algo', 'auto-tune'), '在常驻 native session 中按多种搜索策略调参（顺序/自适应/多保真度）；默认仅预览', 'vision_cli/domains/algo.py:algo_auto_tune', 'dynamic', True, 'tune'),
    ('algo.live_tune', ('algo', 'live-tune'), '在运行中的宿主上搜索组件参数（默认仅预览；--confirm-live 才写入并先 checkpoint）', 'vision_cli/tuning_live.py:algo_live_tune', 'dynamic', False, 'host'),
    ('algo.tune_runs_list', ('algo', 'tune-runs', 'list'), '列出 <state_dir>/tune_runs 下的运行记录摘要（支持 --kind/--limit）', 'vision_cli/commands/discovery.py:algo_tune_runs_list', 'read', False, 'local'),
    ('algo.tune_runs_show', ('algo', 'tune-runs', 'show'), '查看单次 tune 运行记录的 manifest 与 report（支持 --compact）', 'vision_cli/commands/discovery.py:algo_tune_runs_show', 'read', False, 'local'),
    ('algo.tune_runs_compare', ('algo', 'tune-runs', 'compare'), '对比两次 tune 运行记录的参数/目标/指标/最佳结果差异', 'vision_cli/commands/discovery.py:algo_tune_runs_compare', 'read', False, 'local'),
    ('algo.tune_runs_trend', ('algo', 'tune-runs', 'trend'), '按时间顺序汇总 tune 运行趋势并给出相邻运行简单增量', 'vision_cli/commands/discovery.py:algo_tune_runs_trend', 'read', False, 'local'),
    ('algo.tune_runs_report', ('algo', 'tune-runs', 'report'), '生成单次 tune 运行的 Markdown/JSON 报告（--out 原子写文件）', 'vision_cli/commands/discovery.py:algo_tune_runs_report', 'artifact', False, 'local'),
    ('algo.add', ('algo', 'add'), '向检测器挂载算法工具并配置参数/链接', 'vision_cli/domains/algo.py:algo_add', 'disk', True, 'local'),
    ('algo.template_inspect', ('algo', 'template-inspect'), '解码 MVPlatform 二进制 .mem 模板协议并可选导出预览 PNG', 'vision_cli/domains/algo.py:algo_template_inspect', 'artifact', False, 'local'),
    ('algo.template_make', ('algo', 'template-make'), '生成 shape(双平面掩码) 或 ncc(多帧对齐平均+降噪) .mem 模板', 'vision_cli/domains/algo.py:algo_template_make', 'artifact', False, 'local'),
    ('algo.template_attach', ('algo', 'template-attach'), '将 .mem 模板写入工程同名目录并同步 XML <模板列表>/<Pt0-模板图像>（默认预览，加 --apply 落盘）', 'vision_cli/domains/algo.py:algo_template_attach', 'disk', True, 'local'),
    ('experiment.dataset_build', ('experiment', 'dataset', 'build'), '从图片构建 manifest，可选分层 split 与原子写出', 'vision_cli/domains/experiment.py:dataset_build', 'artifact', False, 'local'),
    ('experiment.dataset_validate', ('experiment', 'dataset', 'validate'), '校验 manifest 路径、大小、哈希与重复', 'vision_cli/domains/experiment.py:dataset_validate', 'read', False, 'local'),
    ('experiment.dataset_split', ('experiment', 'dataset', 'split'), '对已有 manifest 做确定性分层 split', 'vision_cli/domains/experiment.py:dataset_split', 'artifact', False, 'local'),
    ('experiment.dataset_coverage', ('experiment', 'dataset', 'coverage'), '标签/split/元数据分层覆盖度与不平衡报告', 'vision_cli/domains/experiment.py:dataset_coverage', 'read', False, 'local'),
    ('experiment.dataset_leakage', ('experiment', 'dataset', 'leakage'), '检测跨 split/路径的 SHA-256 泄漏', 'vision_cli/domains/experiment.py:dataset_leakage', 'read', False, 'local'),
    ('experiment.study_create', ('experiment', 'study', 'create'), '创建 study（项目/算法/数据集/环境/代码血缘）', 'vision_cli/domains/experiment.py:study_create', 'artifact', False, 'local'),
    ('experiment.study_list', ('experiment', 'study', 'list'), '列出 study', 'vision_cli/domains/experiment.py:study_list', 'read', False, 'local'),
    ('experiment.study_show', ('experiment', 'study', 'show'), '查看单个 study', 'vision_cli/domains/experiment.py:study_show', 'read', False, 'local'),
    ('experiment.study_update', ('experiment', 'study', 'update'), '更新 study 可变字段', 'vision_cli/domains/experiment.py:study_update', 'artifact', False, 'local'),
    ('experiment.trial_add', ('experiment', 'trial', 'add'), '新增 trial（可关联 tune run）', 'vision_cli/domains/experiment.py:trial_add', 'artifact', False, 'local'),
    ('experiment.trial_link', ('experiment', 'trial', 'link'), '把已有 tune run 关联到 trial', 'vision_cli/domains/experiment.py:trial_link', 'artifact', False, 'local'),
    ('experiment.trial_list', ('experiment', 'trial', 'list'), '列出 study 的 trial', 'vision_cli/domains/experiment.py:trial_list', 'read', False, 'local'),
    ('experiment.lineage', ('experiment', 'lineage'), '查看 study 的 trial 血缘/环/悬空父节点', 'vision_cli/domains/experiment.py:lineage', 'read', False, 'local'),
    ('experiment.decision', ('experiment', 'decision'), '对一次 tune run 给出显著性/风险/部署结论（不推荐下一步实验）', 'vision_cli/domains/experiment.py:decision', 'read', False, 'local'),
    ('experiment.drift', ('experiment', 'drift'), '比较基线 profile 与近期样本，输出漂移判定', 'vision_cli/domains/experiment.py:drift_check', 'read', False, 'local'),
    ('experiment.transfer', ('experiment', 'transfer'), '比较 sandbox/isolated 与 live tune run 的迁移一致性', 'vision_cli/domains/experiment.py:transfer_compare', 'read', False, 'local'),
    ('experiment.trigger_evaluate', ('experiment', 'trigger', 'evaluate'), '根据近期 buffer/collect records 评估并记录 retune/dataset 触发', 'vision_cli/domains/experiment.py:trigger_evaluate', 'artifact', False, 'local'),
    ('experiment.trigger_list', ('experiment', 'trigger', 'list'), '列出已记录的触发', 'vision_cli/domains/experiment.py:trigger_list', 'read', False, 'local'),
    ('script.list', ('script', 'list'), '列出 Com_dll 与工程目录下的 .c 脚本', 'vision_cli/domains/script.py:script_list', 'read', False, 'local'),
    ('script.read', ('script', 'read'), '按 GBK/UTF-8 自动解码读取 .c 脚本源码', 'vision_cli/domains/script.py:script_read', 'read', False, 'local'),
    ('script.test', ('script', 'test'), '调用 MVPScriptTest.exe 对 .c 脚本进行离线编译、重定位与回调仿真', 'vision_cli/domains/script.py:script_test', 'artifact', False, 'local'),
    ('script.write', ('script', 'write'), '在工程子目录下安全写入/更新 .c 脚本（默认 GBK + 预编译校验）', 'vision_cli/domains/script.py:script_write', 'disk', True, 'local'),
    ('script.scaffold', ('script', 'scaffold'), '生成符合 MVPScriptTest ABI 与 GBK 规范的 C 脚本骨架及可选 .ui 双件套（默认预览，加 --apply 落盘）', 'vision_cli/domains/script.py:script_scaffold', 'disk', True, 'local'),
    ('script.ui_bind', ('script', 'ui-bind'), '为既有 C 脚本或声明生成/校验 <factory>.ui 并挂载 f_mainFrame.ui 工具栏按钮（默认预览）', 'vision_cli/domains/script.py:script_ui_bind', 'disk', True, 'local'),
    ('script.bench', ('script', 'bench'), '基于参数矩阵/扫描或缓存图像路径批量执行 MVPScriptTest 离线回归', 'vision_cli/domains/script.py:script_bench', 'artifact', False, 'local'),
    ('skill.list', ('skill', 'list'), '显示 L1 精简索引与可按需展开的 topic 列表', 'vision_cli/domains/skill.py:skill_list', 'read', False, 'local'),
    ('skill.show', ('skill', 'show'), '按需读取指定 topic 的 L2 详细指南', 'vision_cli/domains/skill.py:skill_show', 'read', False, 'local'),
    ('skill.context', ('skill', 'context'), '动态扫描当前可用算法、宿主与目标工程摘要', 'vision_cli/domains/skill.py:skill_context', 'read', False, 'optional_host'),
    ('project.list', ('project', 'list'), '列出所有工程及校验状态', 'vision_cli/domains/project.py:project_list', 'read', False, 'local'),
    ('project.new', ('project', 'new'), '从零新建最小工程或从模板复制（默认纯原生内核，不再强制挂载 WebApi）', 'vision_cli/domains/project.py:project_new', 'disk', True, 'local'),
    ('project.info', ('project', 'info'), '查看工程结构总览', 'vision_cli/domains/project.py:project_info', 'read', False, 'local'),
    ('project.validate', ('project', 'validate'), '校验工程结构、连线一致性与可选外部资源', 'vision_cli/domains/project.py:project_validate', 'read', False, 'local'),
    ('project.acceptance', ('project', 'acceptance'), '只读验收工程、工作区和可选运行时，不启动或停止宿主', 'vision_cli/domains/project.py:project_acceptance', 'read', False, 'optional_host'),
    ('project.resources', ('project', 'resources'), '检查工程显式库与输入资源文件', 'vision_cli/domains/project.py:project_resources', 'read', False, 'local'),
    ('project.sync', ('project', 'sync'), '按 JSON 声明计划单事务搭建/修改工程', 'vision_cli/domains/project.py:project_sync', 'disk', True, 'local'),
    ('project.blueprint_apply', ('project', 'blueprint-apply'), '声明式工程蓝图编译（自动 DAG 排版+正交连线+校验，加 --apply 落盘）', 'vision_cli/domains/project.py:project_blueprint_apply', 'disk', True, 'local'),
    ('project.blueprint_export', ('project', 'blueprint-export'), '将已有工程 XML 反译为声明式蓝图 JSON', 'vision_cli/domains/project.py:project_blueprint_export', 'artifact', False, 'local'),
    ('project.diff', ('project', 'diff'), '语义对比两个工程（库/组件/工具/属性/链接/路由）', 'vision_cli/domains/project.py:project_diff', 'read', False, 'local'),
    ('project.backup', ('project', 'backup'), '备份工程 XML 及指纹到 state/backups', 'vision_cli/domains/project.py:project_backup', 'disk', True, 'local'),
    ('project.restore', ('project', 'restore'), '从备份目录或 XML 恢复工程（自动先备份现有文件）', 'vision_cli/domains/project.py:project_restore', 'disk', True, 'local'),
    ('project.rename', ('project', 'rename'), '安全重命名工程 XML（含严格校验与原件备份）', 'vision_cli/domains/project.py:project_rename', 'disk', True, 'local'),
    ('project.delete', ('project', 'delete'), '安全删除工程 XML（删除前自动备份）', 'vision_cli/domains/project.py:project_delete', 'disk', True, 'local'),
    ('project.brief', ('project', 'brief'), '生成本地工程交接与上手简报（融合拓扑/参数/经验笔记/最近历史）', 'vision_cli/domains/project.py:project_brief', 'artifact', False, 'local'),
    ('project.share', ('project', 'share'), '导出便携工程分享包（XML+伴生脚本/.mem+蓝图+经验笔记+历史+BRIEF.md）', 'vision_cli/domains/project.py:project_share', 'artifact', False, 'local'),
    ('project.share_import', ('project', 'share-import'), '校验并导入分享工程包（含伴生脚本/.mem与经验笔记，默认预览）', 'vision_cli/domains/project.py:project_share_import', 'disk', True, 'local'),
    ('comp.list', ('comp', 'list'), '列出组件', 'vision_cli/domains/comp.py:comp_list', 'read', False, 'local'),
    ('comp.info', ('comp', 'info'), '查看组件全部属性与子槽位', 'vision_cli/domains/comp.py:comp_info', 'read', False, 'local'),
    ('comp.add', ('comp', 'add'), '新增组件实例', 'vision_cli/domains/comp.py:comp_add', 'disk', True, 'local'),
    ('comp.del', ('comp', 'del'), '删除组件实例', 'vision_cli/domains/comp.py:comp_del', 'disk', True, 'local'),
    ('comp.move', ('comp', 'move'), '修改组件画布坐标框', 'vision_cli/domains/comp.py:comp_move', 'disk', True, 'local'),
    ('comp.get', ('comp', 'get'), '读取离线组件属性值', 'vision_cli/domains/comp.py:comp_get', 'read', False, 'local'),
    ('comp.set', ('comp', 'set'), '修改离线组件属性值', 'vision_cli/domains/comp.py:comp_set', 'disk', True, 'local'),
    ('comp.link', ('comp', 'link'), '设置或清除离线属性链接 <LinkAttr>', 'vision_cli/domains/comp.py:comp_link', 'disk', True, 'local'),
    ('tool.list', ('tool', 'list'), '列出检测器工具链', 'vision_cli/domains/tool.py:tool_list', 'read', False, 'local'),
    ('tool.info', ('tool', 'info'), '查看工具属性', 'vision_cli/domains/tool.py:tool_info', 'read', False, 'local'),
    ('tool.add', ('tool', 'add'), '向检测器挂载新工具', 'vision_cli/domains/tool.py:tool_add', 'disk', True, 'local'),
    ('tool.del', ('tool', 'del'), '从检测器摘除工具（默认同时清理无引用的孤立工具节点）', 'vision_cli/domains/tool.py:tool_del', 'disk', True, 'local'),
    ('tool.move', ('tool', 'move'), '调整工具在检测器中的执行顺序', 'vision_cli/domains/tool.py:tool_move', 'disk', True, 'local'),
    ('tool.set', ('tool', 'set'), '单个或批量修改工具参数', 'vision_cli/domains/tool.py:tool_set', 'disk', True, 'local'),
    ('route.list', ('route', 'list'), '列出路由与连线', 'vision_cli/domains/route.py:route_list', 'read', False, 'local'),
    ('route.check', ('route', 'check'), '校验路由与连线一致性', 'vision_cli/domains/route.py:route_check', 'read', False, 'local'),
    ('route.trace', ('route', 'trace'), '沿槽位路由向上追踪目标算法/检测器的真实图像源；多候选明确报 ambiguity', 'vision_cli/domains/route.py:trace_image_source', 'read', False, 'local'),
    ('route.set', ('route', 'set'), '设置发送槽路由并可选同步连线', 'vision_cli/domains/route.py:route_set', 'disk', True, 'local'),
    ('route.clear', ('route', 'clear'), '清空发送槽路由及对应连线', 'vision_cli/domains/route.py:route_clear', 'disk', True, 'local'),
    ('route.slot_add', ('route', 'slot-add'), '为组件扩容接收槽位（如检测结果综合多路输入）', 'vision_cli/domains/route.py:route_slot_add', 'disk', True, 'local'),
    ('host.status', ('host', 'status'), '查询当前 exe 对应的宿主进程状态', 'vision_cli/domains/host.py:host_status', 'read', False, 'local'),
    ('host.state', ('host', 'state'), '汇总宿主进程、WebApi、当前工程、工作状态与待固化计划', 'vision_cli/domains/host.py:host_state', 'read', False, 'optional_host'),
    ('host.verify', ('host', 'verify'), '核验宿主进程、工程身份、WebApi 与组件树', 'vision_cli/domains/host.py:host_verify', 'read', False, 'optional_host'),
    ('host.native_state', ('host', 'native-state'), '通过 native 18066 读取当前工程/工作状态/组件列表', 'vision_cli/domains/host.py:native_host_state', 'read', False, 'native_host'),
    ('host.native_open', ('host', 'native-open'), '通过 当前工程名称 打开/切换工程并读回校验', 'vision_cli/domains/host.py:native_open_project', 'host', False, 'native_host'),
    ('host.native_save', ('host', 'native-save'), '通过 保存当前工程 保存并校验文件（默认当前工程名）', 'vision_cli/domains/host.py:native_save_project', 'host', False, 'native_host'),
    ('host.native_start', ('host', 'native-start'), '通过 启停开关 启动工程并校验工作状态', 'vision_cli/domains/host.py:native_run_project', 'host', False, 'native_host'),
    ('host.native_stop', ('host', 'native-stop'), '通过 启停开关 停止工程并校验工作状态', 'vision_cli/domains/host.py:native_run_project', 'host', False, 'native_host'),
    ('host.native_path', ('host', 'native-path'), '通过 COMMANAGER_GETPATHINFO(209) 读取 app/工程/子牌号目录', 'vision_cli/domains/host.py:native_path_info', 'read', False, 'native_host'),
    ('host.login', ('host', 'login'), '确认运行中 MVPlatform 的启动登录对话框', 'vision_cli/domains/host.py:host_login', 'host', False, 'host'),
    ('host.open', ('host', 'open'), '向运行中的 MVPlatform 发送打开工程指令并校验加载', 'vision_cli/domains/host.py:host_open', 'host', False, 'host'),
    ('host.start', ('host', 'start'), '启动宿主并支持后台无焦点/隐藏运行', 'vision_cli/domains/host.py:host_start', 'host', False, 'optional_host'),
    ('host.stop', ('host', 'stop'), '优雅停止宿主并自动固化待写入的属性计划', 'vision_cli/domains/host.py:host_stop', 'host', False, 'optional_host'),
    ('host.logs', ('host', 'logs'), '读取并解码 GBK 平台运行日志', 'vision_cli/domains/host.py:host_logs', 'read', False, 'local'),
    ('host.windows', ('host', 'windows'), '枚举宿主或指定 PID 的顶层窗口（只读诊断）', 'vision_cli/domains/host.py:host_windows', 'read', False, 'optional_host'),
    ('host.modules', ('host', 'modules'), '列出宿主进程已加载模块（诊断 Com_dll 工厂加载失败）', 'vision_cli/domains/host.py:host_modules', 'read', False, 'optional_host'),
    ('host.screenshot', ('host', 'screenshot'), '抓取交互桌面 PNG；跨会话时通过计划任务在目标会话执行', 'vision_cli/domains/host.py:host_screenshot', 'artifact', False, 'optional_host'),
    ('host.exec_session', ('host', 'exec-session'), '在交互会话中通过临时计划任务执行命令（默认预览，加 --apply 生效）', 'vision_cli/domains/host.py:host_exec_session', 'session', True, 'local'),
    ('host.eval', ('host', 'eval'), '单命令闭环评测：启动运行 -> 多帧采样汇总 -> 抓图 -> 停止', 'vision_cli/domains/host.py:host_eval', 'host', False, 'optional_host'),
    ('host.cfg.get', ('host', 'cfg', 'get'), '读取 cfg', 'vision_cli/domains/host.py:cfg_get', 'read', False, 'local'),
    ('host.cfg.set', ('host', 'cfg', 'set'), '写入 cfg', 'vision_cli/domains/host.py:cfg_set', 'disk', True, 'local'),
    ('attr.list', ('attr', 'list'), '列出在线组件', 'vision_cli/domains/runtime.py:attr_list', 'read', False, 'host'),
    ('attr.info', ('attr', 'info'), '读取在线组件属性 schema', 'vision_cli/domains/runtime.py:attr_info', 'read', False, 'host'),
    ('attr.get', ('attr', 'get'), '读取在线属性值', 'vision_cli/domains/runtime.py:attr_get', 'read', False, 'host'),
    ('attr.sample', ('attr', 'sample'), '连续采样多个不同处理帧的运行时属性（优先 --shm 原子零撕裂，或回退计数/轮询）', 'vision_cli/domains/runtime.py:attr_sample', 'artifact', False, 'optional_host'),
    ('attr.set', ('attr', 'set'), '写入在线属性并读回校验', 'vision_cli/domains/runtime.py:attr_set', 'persist', False, 'host'),
    ('attr.cmd', ('attr', 'cmd'), '调用 WebApi execute-cmd-json 并自动二次解包响应 JSON', 'vision_cli/domains/runtime.py:attr_cmd', 'dynamic', False, 'host'),
    ('attr.checkpoint', ('attr', 'checkpoint'), '调参前保存组件在线属性快照，支持后续一键回滚', 'vision_cli/domains/runtime.py:attr_checkpoint', 'artifact', False, 'host'),
    ('attr.rollback', ('attr', 'rollback'), '从在线参数检查点一键写回恢复并严格校验', 'vision_cli/domains/runtime.py:attr_rollback', 'persist', False, 'host'),
    ('attr.checkpoint_list', ('attr', 'checkpoint-list'), '列出已保存的在线参数检查点', 'vision_cli/domains/runtime.py:attr_checkpoint_list', 'read', False, 'local'),
    ('attr.checkpoint_del', ('attr', 'checkpoint-del'), '删除指定检查点或按 --keep-last 保留最近 N 个（默认预览）', 'vision_cli/domains/runtime.py:attr_checkpoint_del', 'disk', True, 'local'),
    ('snap', ('snap',), '同步采图与指标快照', 'vision_cli/cli.py:_snap', 'artifact', False, 'optional_host'),
    ('diagnose', ('diagnose',), '四段式工程健康检查、监控探测与日志故障定位', 'vision_cli/domains/diagnose.py:diagnose_project', 'read', False, 'optional_host'),
    ('doc.search', ('doc', 'search'), '按关键词搜索 CHM 目录与本地开发文档', 'vision_cli/domains/doc.py:doc_search', 'read', False, 'local'),
    ('doc.show', ('doc', 'show'), '按标题/组件名读取清洗后的帮助文档（自动聚合 CHM 目录子页并支持分页）', 'vision_cli/domains/doc.py:doc_show', 'read', False, 'local'),
    ('cam.nic_list', ('cam', 'nic-list'), '列出本机 IPv4 网卡及网段信息', 'vision_cli/domains/cam.py:nic_list', 'read', False, 'local'),
    ('cam.nic_set', ('cam', 'nic-set'), '设置工控机指定网卡静态 IPv4（默认预览，--apply 执行并按需提权）', 'vision_cli/domains/cam.py:nic_set', 'device', True, 'local'),
    ('cam.scan', ('cam', 'scan'), '广播枚举局域网全部 MVS GigE 相机（支持跨网段发现）', 'vision_cli/domains/cam.py:cam_scan', 'read', False, 'local'),
    ('cam.preview', ('cam', 'preview'), '对在线 GigE 相机拍照保存预览图（跨网段自动临时协商同网段 IP）', 'vision_cli/domains/cam.py:cam_preview', 'device', False, 'local'),
    ('cam.configure', ('cam', 'configure'), '设置 GigE 相机静态 IPv4 + 重命名，并可选回写工程 XML', 'vision_cli/domains/cam.py:cam_configure', 'device', True, 'local'),
    ('cam.para_check', ('cam', 'para-check'), '逐项探测参数描述文件 NodeName 是否被当前 GigE 相机支持（默认只读，--apply --prune 删除不支持行）', 'vision_cli/domains/cam.py:cam_para_check', 'device', True, 'local'),
    ('cam.native_status', ('cam', 'native-status'), '通过原生 18066/运行态读取相机连接、触发与设备状态', 'vision_cli/domains/cam.py:cam_native_status', 'read', False, 'host'),
    ('cam.trigger_save', ('cam', 'trigger-save'), '备份保存运行态相机触发/曝光/增益参数快照', 'vision_cli/domains/cam.py:cam_trigger_save', 'artifact', False, 'host'),
    ('cam.trigger_restore', ('cam', 'trigger-restore'), '恢复已保存的相机触发/曝光/增益快照（默认预览，--apply 严格回写校验）', 'vision_cli/domains/cam.py:cam_trigger_restore', 'runtime', True, 'host'),
    ('comm.serial_list', ('comm', 'serial-list'), '列出本机所有 COM 串口及占用可用状态', 'vision_cli/domains/comm.py:serial_list', 'read', False, 'local'),
    ('comm.serial_test', ('comm', 'serial-test'), '测试串口打开/参数配置及可选收发回环或下位机应答', 'vision_cli/domains/comm.py:serial_test', 'device', False, 'local'),
    ('comm.tcp_test', ('comm', 'tcp-test'), 'TCP 客户端连接握手测试及可选一发一收探测', 'vision_cli/domains/comm.py:tcp_test', 'device', False, 'local'),
    ('comm.platform_list', ('comm', 'platform-list'), '通过 native PCP_GETCOMLIST(302) 列出通讯组件内的平台名', 'vision_cli/domains/comm.py:comm_platform_list', 'read', False, 'native_host'),
    ('comm.platform_attrs', ('comm', 'platform-attrs'), '通过 native PCP_GETATTRLIST(303) 列出选中平台的属性名', 'vision_cli/domains/comm.py:comm_platform_attrs', 'read', False, 'native_host'),
    ('comm.image_device_status', ('comm', 'image-device-status'), '通过 native CHECKIMGDEVICESTATUS(201) 查询设备是否运行', 'vision_cli/domains/comm.py:comm_image_device_status', 'read', False, 'native_host'),
    ('comm.xml_data', ('comm', 'xml-data'), '通过 native IOD_GETXMLDATA(300) 读取 IO/通讯组件的 XML 描述', 'vision_cli/domains/comm.py:comm_xml_data', 'read', False, 'native_host'),
    ('comm.xml_set', ('comm', 'xml-set'), '预览/写入 IO XML（IOD_SETXMLDATA 301；默认预览，--apply 落运行态并读回）', 'vision_cli/domains/comm.py:comm_xml_set', 'runtime', True, 'native_host'),
    ('comm.tcp_listen', ('comm', 'tcp-listen'), '临时 TCP 服务端监听探测（验证外部设备/PLC 能否连入本机）', 'vision_cli/domains/comm.py:tcp_listen', 'device', False, 'local'),
    ('buffer.projects', ('buffer', 'projects'), '列出全部已有采样缓冲区的工程', 'vision_cli/domains/buffer.py:buffer_projects', 'read', False, 'local'),
    ('buffer.list', ('buffer', 'list'), '列出指定工程环形缓冲区中的样本记录', 'vision_cli/domains/buffer.py:buffer_list', 'read', False, 'local'),
    ('buffer.show', ('buffer', 'show'), '查看单条缓存样本的完整字段与文件校验状态', 'vision_cli/domains/buffer.py:buffer_show', 'read', False, 'local'),
    ('buffer.pin', ('buffer', 'pin'), '锁定指定样本，确保环形淘汰永不删除', 'vision_cli/domains/buffer.py:buffer_pin', 'artifact', False, 'local'),
    ('buffer.unpin', ('buffer', 'unpin'), '解除样本锁定（重新纳入容量淘汰候选）', 'vision_cli/domains/buffer.py:buffer_pin', 'artifact', False, 'local'),
    ('buffer.ingest', ('buffer', 'ingest'), '手动导入一张图像及指标到工程缓冲区', 'vision_cli/domains/buffer.py:buffer_ingest', 'artifact', False, 'local'),
    ('buffer.prune', ('buffer', 'prune'), '收紧缓冲区容量或清理未锁定旧样本（默认预览，加 --apply 落盘）', 'vision_cli/domains/buffer.py:buffer_prune', 'disk', True, 'local'),
    ('buffer.replay', ('buffer', 'replay'), '导出缓存原图至隔离目录并可选调用离线 host eval 验证（绝不改生产工程）', 'vision_cli/domains/buffer.py:buffer_replay', 'host', True, 'optional_host'),
    ('buffer.collage', ('buffer', 'collage'), '将多张缓存样本图拼接成带 OK/NG 状态角标的网格对比图 PNG', 'vision_cli/domains/buffer.py:buffer_collage', 'artifact', False, 'local'),
    ('buffer.baseline_set', ('buffer', 'baseline-set'), '建立黄金样本回归基线与期望目标值（默认预览，加 --apply 落盘）', 'vision_cli/domains/buffer.py:buffer_baseline_set', 'disk', True, 'local'),
    ('buffer.baseline_show', ('buffer', 'baseline-show'), '查看工程黄金样本回归基线与期望目标配置', 'vision_cli/domains/buffer.py:buffer_baseline_show', 'read', False, 'local'),
    ('buffer.baseline_run', ('buffer', 'baseline-run'), '执行黄金样本回归：校验历史退化与期望目标达标情况', 'vision_cli/domains/buffer.py:buffer_baseline_run', 'host', True, 'inspection'),
    ('buffer.baseline_del', ('buffer', 'baseline-del'), '删除工程黄金样本基线配置（默认预览，加 --apply 生效）', 'vision_cli/domains/buffer.py:buffer_baseline_del', 'disk', True, 'local'),
    ('daemon.status', ('daemon', 'status'), '查看常驻 daemon 运行状态与后台采集任务', 'vision_cli/domains/daemon.py:daemon_status', 'read', False, 'local'),
    ('daemon.start', ('daemon', 'start'), '在后台拉起 vision_cli 常驻 daemon（幂等）', 'vision_cli/domains/daemon.py:daemon_start', 'session', False, 'direct'),
    ('daemon.stop', ('daemon', 'stop'), '优雅停止全部后台采集任务并关闭 daemon', 'vision_cli/domains/daemon.py:daemon_stop', 'session', False, 'direct'),
    ('daemon.run', ('daemon', 'run'), '在前台运行常驻 daemon（适合桌面终端/计划任务托管）', 'vision_cli/domains/daemon.py:daemon_run', 'session', False, 'direct'),
    ('daemon.exec', ('daemon', 'exec'), '通过已运行的常驻 daemon 进程内执行子命令', 'vision_cli/domains/daemon.py:daemon_exec', 'dynamic', False, 'direct'),
    ('daemon.install_autostart', ('daemon', 'install-autostart'), '注册 Windows 开机最高权限自启计划任务（默认预览，加 --apply 生效）', 'vision_cli/domains/daemon.py:daemon_install_autostart', 'session', True, 'local'),
    ('daemon.uninstall_autostart', ('daemon', 'uninstall-autostart'), '卸载 Windows 开机自启计划任务（默认预览，加 --apply 生效）', 'vision_cli/domains/daemon.py:daemon_uninstall_autostart', 'session', True, 'local'),
    ('collect.start', ('collect', 'start'), '在常驻 daemon 中启动后台混合采集任务', 'vision_cli/domains/daemon.py:collect_start', 'session', False, 'optional_host'),
    ('collect.stop', ('collect', 'stop'), '停止指定或全部后台采集任务', 'vision_cli/domains/daemon.py:collect_stop', 'session', False, 'local'),
    ('collect.status', ('collect', 'status'), '查看常驻采集任务队列与缓冲统计', 'vision_cli/domains/daemon.py:collect_status', 'read', False, 'local'),
    ('collect.once', ('collect', 'once'), '立即在本地执行一次非阻塞混合采集周期（不启常驻进程）', 'vision_cli/domains/daemon.py:collect_once', 'session', False, 'optional_host'),
    ('flow.run', ('flow', 'run'), '按任意 JSON 步骤序列连续执行多个 vision_cli 命令', 'vision_cli/domains/flow.py:flow_run', 'dynamic', False, 'dynamic'),
    ('flow.validate', ('flow', 'validate'), '只校验 flow 结构、引用、参数和副作用声明，不执行任何步骤', 'vision_cli/domains/flow.py:flow_validate', 'read', False, 'local'),
    ('flow.plan', ('flow', 'plan'), '生成展开后的执行计划和副作用摘要，不执行任何步骤', 'vision_cli/domains/flow.py:flow_plan', 'read', False, 'local'),
    ('flow.save', ('flow', 'save'), '校验并保存自定义 flow 宏到 <state_dir>/flows/', 'vision_cli/domains/flow.py:flow_save', 'disk', True, 'local'),
    ('flow.list', ('flow', 'list'), '列出已保存的 flow 宏', 'vision_cli/domains/flow.py:flow_list', 'read', False, 'local'),
    ('flow.show', ('flow', 'show'), '查看指定 flow 宏定义', 'vision_cli/domains/flow.py:flow_show', 'read', False, 'local'),
    ('flow.delete', ('flow', 'delete'), '删除指定 flow 宏', 'vision_cli/domains/flow.py:flow_delete', 'disk', True, 'local'),
    ('flow.inspect', ('flow', 'inspect'), '查看指定 flow run 的持久化记录与步骤结果', 'vision_cli/domains/flow.py:flow_inspect', 'read', False, 'local'),
    ('flow.resume', ('flow', 'resume'), '恢复 paused 的 flow run：从 next_step 继续且不重跑已完成步骤', 'vision_cli/domains/flow.py:flow_resume', 'dynamic', False, 'dynamic'),
    ('flow.cancel', ('flow', 'cancel'), '将非终态 flow run 标记为 cancelled（不终止正在执行的进程）', 'vision_cli/domains/flow.py:flow_cancel', 'artifact', False, 'local'),
    ('flow.runs', ('flow', 'runs'), '按更新时间倒序列出最近 flow run 摘要', 'vision_cli/domains/flow.py:flow_runs', 'read', False, 'local'),
    ('history.list', ('history', 'list'), '按时间倒序列出最近 CLI 调用与变更记录', 'vision_cli/domains/history.py:history_list', 'read', False, 'local'),
    ('history.show', ('history', 'show'), '查看单条 event_id 详情或整条 flow trace_id 时间线', 'vision_cli/domains/history.py:history_show', 'read', False, 'local'),
    ('history.stats', ('history', 'stats'), '统计 CLI 频次、错误率、耗时与输出字节画像', 'vision_cli/domains/history.py:history_stats', 'read', False, 'local'),
    ('history.clear', ('history', 'clear'), '按保留数量清理旧使用记录（默认预览，加 --apply 生效）', 'vision_cli/domains/history.py:history_clear', 'disk', True, 'local'),
    ('memo.set', ('memo', 'set'), '记录或更新一条经验笔记（支持宏观/中观/微观分层 scope，传 --key 时幂等覆盖）', 'vision_cli/domains/memo.py:memo_set', 'artifact', False, 'local'),
    ('memo.list', ('memo', 'list'), '检索经验笔记（默认同时包含置顶全局笔记）', 'vision_cli/domains/memo.py:memo_list', 'read', False, 'local'),
    ('memo.show', ('memo', 'show'), '查看单条经验笔记详情', 'vision_cli/domains/memo.py:memo_show', 'read', False, 'local'),
    ('memo.del', ('memo', 'del'), '删除一条经验笔记（默认预览，加 --apply 生效）', 'vision_cli/domains/memo.py:memo_del', 'disk', True, 'local'),
    ('memo.triggers_show', ('memo', 'triggers-show'), '查看默认及自定义的宏观/中观/微观 memo 自动透出触发规则', 'vision_cli/domains/memo.py:memo_triggers_show', 'read', False, 'local'),
    ('memo.triggers_set', ('memo', 'triggers-set'), '自定义各分层 memo 自动提示触发命令（默认预览，加 --apply 生效）', 'vision_cli/domains/memo.py:memo_triggers_set', 'disk', True, 'local'),
    ('state.status', ('state', 'status'), '汇总 `.state` 各目录文件数与体积占用', 'vision_cli/domains/state.py:state_status', 'read', False, 'local'),
    ('state.gc', ('state', 'gc'), '按保留策略回收过期 backups/checkpoints/shares/history/tune_runs/tune_workspaces/evidence（默认预览，不删 memos/flows/pin样本）', 'vision_cli/domains/state.py:state_gc', 'disk', True, 'local'),
    ('remote.ssh_bootstrap', ('remote', 'ssh-bootstrap'), '检测并按需安装 Windows OpenSSH（默认预览；--apply 需管理员；默认仅 client）', 'vision_cli/ssh_bootstrap.py:ssh_bootstrap', 'dynamic', True, 'local'),
    ('plugin.list', ('plugin', 'list'), '列出外挂插件及可用小工具动作（只读）', 'vision_cli/domains/plugin.py:plugin_list', 'read', False, 'local'),
    ('plugin.show', ('plugin', 'show'), '查看外挂插件/动作的说明、参数与危险级别（只读）', 'vision_cli/domains/plugin.py:plugin_show', 'read', False, 'local'),
    ('plugin.validate', ('plugin', 'validate'), '校验外挂插件清单与入口（只读）', 'vision_cli/domains/plugin.py:plugin_validate', 'read', False, 'local'),
    ('plugin.run', ('plugin', 'run'), '执行外挂插件动作（mutating 动作必须显式 --apply）', 'vision_cli/domains/plugin.py:plugin_run', 'dynamic', True, 'local'),
    ('plugin.market', ('plugin', 'market'), '浏览 Hub 插件市场列表（只读）', 'vision_cli/domains/plugin.py:plugin_market', 'read', False, 'local'),
    ('plugin.publish', ('plugin', 'publish'), '打包本地插件目录并发布到 Hub 插件市场（默认预览，加 --apply 上传）', 'vision_cli/domains/plugin.py:plugin_publish', 'remote', True, 'local'),
    ('plugin.install', ('plugin', 'install'), '从 Hub 插件市场安装插件（默认预览，加 --apply 下载解压）', 'vision_cli/domains/plugin.py:plugin_install', 'disk', True, 'local'),
    ('plugin.update', ('plugin', 'update'), '从 Hub 插件市场更新已安装插件（默认预览，加 --apply 替换）', 'vision_cli/domains/plugin.py:plugin_update', 'disk', True, 'local'),
    ('plugin.uninstall', ('plugin', 'uninstall'), '卸载本地插件目录（默认预览，加 --apply 删除）', 'vision_cli/domains/plugin.py:plugin_uninstall', 'disk', True, 'local'),
    ('hub.auth', ('hub', 'auth'), '配置 Hub 地址、登录或绑定默认工程/依赖仓库（默认预览，加 --apply 落盘）', 'vision_cli/domains/hub.py:hub_auth', 'remote', True, 'local'),
    ('hub.status', ('hub', 'status'), '查看本地 Hub 配置并可选探测远端健康与身份状态', 'vision_cli/domains/hub.py:hub_status', 'read', False, 'local'),
    ('hub.projects', ('hub', 'projects'), '列出可访问的 Hub 工程', 'vision_cli/domains/hub.py:hub_projects', 'read', False, 'local'),
    ('hub.repos', ('hub', 'repos'), '列出 Hub 仓库', 'vision_cli/domains/hub.py:hub_repos', 'read', False, 'local'),
    ('hub.search', ('hub', 'search'), '检索 Hub `.hub/knowledge/` 知识库（支持单仓或跨仓聚合）', 'vision_cli/domains/hub.py:hub_search', 'read', False, 'local'),
    ('hub.knowledge_tree', ('hub', 'knowledge-tree'), '列出指定 Hub 仓库的知识库目录', 'vision_cli/domains/hub.py:hub_knowledge_tree', 'read', False, 'local'),
    ('hub.knowledge_page', ('hub', 'knowledge-page'), '读取 Hub 知识库指定 Markdown 页面', 'vision_cli/domains/hub.py:hub_knowledge_page', 'read', False, 'local'),
    ('hub.publish', ('hub', 'publish'), '将本地视觉工程按标准结构打包发布到 Hub（可选 --env-root 清单；默认预览，加 --apply 提交）', 'vision_cli/domains/hub.py:hub_publish', 'remote', True, 'local'),
    ('hub.pull', ('hub', 'pull'), '从 Hub 拉取视觉工程、核对依赖并导入本地工作区（默认预览，加 --apply 落盘）', 'vision_cli/domains/hub.py:hub_pull', 'disk', True, 'local'),
    ('hub.deps_publish', ('hub', 'deps-publish'), '上传公共 Com_dll 依赖到 Hub 附件库并更新 deps-manifest.json（默认预览，加 --apply 生效）', 'vision_cli/domains/hub.py:hub_deps_publish', 'remote', True, 'local'),
    ('hub.runtime_publish', ('hub', 'runtime-publish'), '上传显式运行时制品包（默认预览，加 --apply 提交）', 'vision_cli/domains/hub.py:hub_runtime_publish', 'remote', True, 'local'),
    ('hub.runtime_pull', ('hub', 'runtime-pull'), '拉取运行时制品到隔离目录（默认预览，加 --apply 落盘）', 'vision_cli/domains/hub.py:hub_runtime_pull', 'disk', True, 'local'),
    ('hub.assemble', ('hub', 'assemble'), '将已拉取的工程和运行时组合成隔离 Workspace（默认预览，加 --apply 落盘）', 'vision_cli/domains/hub.py:hub_assemble', 'disk', True, 'local'),

    ('hub.deps_sync', ('hub', 'deps-sync'), '检查并从 Hub 公共依赖仓库同步缺失的 Com_dll（默认预览，加 --apply 落盘）', 'vision_cli/domains/hub.py:hub_deps_sync', 'disk', True, 'local'),
    ('hub.runners', ('hub', 'runners'), '列出已注册的 Hub Runner（需管理员）', 'vision_cli/domains/hub.py:hub_runners', 'read', False, 'local'),
    ('hub.runner_register', ('hub', 'runner-register'), '注册现场 Runner 并可选保存 hub_runner_* 凭据（默认预览，加 --apply 生效）', 'vision_cli/domains/hub.py:hub_runner_register', 'remote', True, 'local'),
    ('hub.runner_update', ('hub', 'runner-update'), '更新 Hub Runner 名称/平台/标签/最大并发/状态（If-Match CAS，默认预览，加 --apply 生效）', 'vision_cli/domains/hub.py:hub_runner_update', 'remote', True, 'local'),
    ('hub.runner_restore', ('hub', 'runner-restore'), '将 disabled 的 Hub Runner 恢复为 ready（默认预览，加 --apply 生效）', 'vision_cli/domains/hub.py:hub_runner_restore', 'remote', True, 'local'),
    ('hub.runner_delete', ('hub', 'runner-delete'), '永久删除已停用且无运行中任务的 Hub Runner（默认预览，加 --apply 生效）', 'vision_cli/domains/hub.py:hub_runner_delete', 'remote', True, 'local'),
    ('hub.runner_run', ('hub', 'runner-run'), '在现场工控机运行机器级 Option A Hub Runner；支持多实例注册表、任务实例路由与 --default-instance', 'vision_cli/domains/hub.py:hub_runner_run', 'dynamic', False, 'dynamic'),
    ('hub.deploy', ('hub', 'deploy'), '触发远端现场部署 Job（默认预览，加 --apply 入队，可选 --wait 拉取回执）', 'vision_cli/domains/hub.py:hub_deploy', 'remote', True, 'local'),
    ('hub.remote_diagnose', ('hub', 'remote-diagnose'), '触发远端现场健康诊断与 NG 拼图采集 Job（默认预览，加 --apply 入队）', 'vision_cli/domains/hub.py:hub_remote_diagnose', 'remote', True, 'local'),
    ('hub.jobs', ('hub', 'jobs'), '列出仓库关联的 Hub Job', 'vision_cli/domains/hub.py:hub_jobs', 'read', False, 'local'),
    ('hub.job', ('hub', 'job'), '查询或等待单个 Job 状态、日志与制品', 'vision_cli/domains/hub.py:hub_job', 'artifact', False, 'local'),
    ('hub.job_cancel', ('hub', 'job-cancel'), '取消排队或运行中的 Job（默认预览，加 --apply 请求取消）', 'vision_cli/domains/hub.py:hub_job_cancel', 'remote', True, 'local'),
    ('hub.field_diagnose', ('hub', 'field-diagnose'), '在现场收集工程诊断、缓冲 NG 拼图与基线摘要到输出目录', 'vision_cli/domains/hub.py:hub_field_diagnose', 'host', False, 'inspection'),
    ('hub.field_deploy', ('hub', 'field-deploy'), '在现场导入解压后的工程包、校验资源并产出部署报告（默认预览，加 --apply 生效）', 'vision_cli/domains/hub.py:hub_field_deploy', 'disk', True, 'local'),
    ('hub.release_publish', ('hub', 'release-publish'), '从已成功的 build Job 创建不可变 Release 快照（默认预览，加 --apply 生效）', 'vision_cli/domains/hub.py:hub_release_publish', 'remote', True, 'local'),
    ('hub.releases', ('hub', 'releases'), '列出仓库下的 Release 发布快照', 'vision_cli/domains/hub.py:hub_releases', 'read', False, 'local'),
    ('hub.env_create', ('hub', 'env-create'), '创建 Hub 部署环境并绑定目标 platform/labels（默认预览，加 --apply 生效）', 'vision_cli/domains/hub.py:hub_env_create', 'remote', True, 'local'),
    ('hub.envs', ('hub', 'envs'), '列出 Hub 部署环境', 'vision_cli/domains/hub.py:hub_envs', 'read', False, 'local'),
    ('hub.env_update', ('hub', 'env-update'), '更新 Hub 部署环境配置/状态（CAS 保护，默认预览，加 --apply 生效）', 'vision_cli/domains/hub.py:hub_env_update', 'remote', True, 'local'),
    ('hub.env_delete', ('hub', 'env-delete'), '删除 Hub 部署环境（默认预览，加 --apply 生效）', 'vision_cli/domains/hub.py:hub_env_delete', 'remote', True, 'local'),
    ('hub.ssh', ('hub', 'ssh'), '通过 Hub 短期证书打开环境 SSH 会话（--print 仅打印命令，--dry-run 仅展示计划）', 'vision_cli/domains/hub.py:hub_ssh', 'dynamic', False, 'dynamic'),
    ('hub.release_deploy', ('hub', 'release-deploy'), '将不可变 Release 部署到指定环境（执行 .hub/deploy.json + health_check）', 'vision_cli/domains/hub.py:hub_release_deploy', 'remote', True, 'local'),
    ('hub.release_rollout', ('hub', 'release-rollout'), '将 Release 批量部署到匹配的 Hub 环境（默认预览，加 --apply 入队，可选 --wait）', 'vision_cli/domains/hub.py:hub_release_rollout', 'remote', True, 'local'),
    ('hub.deployments', ('hub', 'deployments'), '列出环境的部署历史', 'vision_cli/domains/hub.py:hub_deployments', 'read', False, 'local'),
    ('hub.deployment', ('hub', 'deployment'), '查询或等待单个 Deployment 状态、关联 Job 日志与制品', 'vision_cli/domains/hub.py:hub_deployment', 'artifact', False, 'local'),
    ('hub.deployment_rollback', ('hub', 'deployment-rollback'), '从已成功部署回滚到环境上一版本（默认预览，加 --apply 生效）', 'vision_cli/domains/hub.py:hub_deployment_rollback', 'remote', True, 'local'),
    ('hub.deployment_cancel', ('hub', 'deployment-cancel'), '取消排队或运行中的部署（默认预览，加 --apply 生效）', 'vision_cli/domains/hub.py:hub_deployment_cancel', 'remote', True, 'local'),
    ('hub.deployment_reconcile', ('hub', 'deployment-reconcile'), '对账处于 unknown 状态的部署（默认预览，加 --apply 生效）', 'vision_cli/domains/hub.py:hub_deployment_reconcile', 'remote', True, 'local'),
    ('ui.launch', ('ui',), '启动 AutoVision IPC Edge 桌面控制台（PySide6 WebEngine）', 'vision_cli/domains/ui.py:ui_launch', 'session', False, 'local'),
    ('edge-update.run', ('edge-update',), '按清单校验并切换 AutoVision Edge 版本化运行包（默认预览；--apply 才下载替换；--restart 延迟重启客户端）', 'vision_cli/domains/upgrade.py:edge_update', 'dynamic', True, 'local'),
    ('upgrade.run', ('upgrade',), '从本地 zip 或 Hub Release 下载并执行中断安全的 vcli 升级（默认预览；--apply 需管理员）', 'vision_cli/domains/upgrade.py:upgrade', 'dynamic', True, 'local'),
    ('watch.status', ('watch', 'status'), '只读查看外部工程变更哨兵的 baseline 与最近事件（不写盘）', 'vision_cli/domains/watch.py:watch_status', 'read', False, 'local'),
    ('watch.scan', ('watch', 'scan'), '执行一次外部变更扫描并写出 before/after 快照、diff 与 external.change 事件（mutating）', 'vision_cli/domains/watch.py:watch_scan', 'disk', False, 'local'),
    ('watch.run', ('watch', 'run'), '前台循环监视工程变化，供 daemon/Runner 托管；支持 --once/--max-scans，Ctrl-C 优雅退出', 'vision_cli/domains/watch.py:watch_run', 'disk', False, 'direct'),
    ('automation.list', ('automation', 'list'), '列出已配置的自动跟随规则（只读）', 'vision_cli/commands/automation.py:register', 'read', False, 'local'),
    ('automation.validate', ('automation', 'validate'), '校验自动跟随规则文件（只读）', 'vision_cli/commands/automation.py:register', 'read', False, 'local'),
    ('env.inventory', ('env', 'inventory'), '只读扫描 MVP 部署目录，按 project/dependencies/machine_config/evidence/unknown 生成环境清单', 'vision_cli/domains/env.py:env_inventory', 'read', False, 'local'),
    ('env.plan', ('env', 'plan'), '读取环境清单并生成恢复计划（只读，不复制文件）', 'vision_cli/domains/env.py:env_plan', 'read', False, 'local'),
    ('env.restore', ('env', 'restore'), '按环境清单恢复 project/dependencies/machine_config 到隔离目录（默认预览，加 --apply 复制）', 'vision_cli/domains/env.py:env_restore', 'disk', True, 'local'),
    ('workspace.plan', ('workspace', 'plan'), '只读生成本地目录复制计划（不写盘）', 'vision_cli/domains/workspace.py:workspace_plan', 'read', False, 'local'),
    ('workspace.create', ('workspace', 'create'), '创建本地目录副本，默认预览；--apply 才复制', 'vision_cli/domains/workspace.py:workspace_create', 'disk', True, 'local'),
    ('workspace.verify', ('workspace', 'verify'), '只读核对工作区清单和文件 SHA-256（非宿主验证）', 'vision_cli/domains/workspace.py:workspace_verify', 'read', False, 'local'),
    ('workspace.status', ('workspace', 'status'), '只读查看工作区清单状态（不访问 Hub 或宿主）', 'vision_cli/domains/workspace.py:workspace_status', 'read', False, 'local'),
)


def _make_spec(row: tuple[Any, ...]) -> CommandSpec:
    operation, command, summary, owner, effect, apply, capability = row
    domain, _, action = operation.partition(".")
    tier, state, side_effects = _EFFECTS[effect]
    return CommandSpec(
        operation=operation, domain=domain, action=action, command=command,
        summary=summary, owner=owner, mutating=effect != "read", effect_tier=tier,
        state=state, side_effects=side_effects,
        # --apply on baseline-run only gates baseline updates, NOT evaluation.
        # host start has a separate --dry-run path, without offline --apply.
        supports_preview=(apply and operation != "buffer.baseline_run") or operation == "host.start",
        supports_apply=apply,
        # Only explicit existing recovery interfaces, not a promise of atomic undo.
        supports_rollback=operation in {"attr.set", "attr.rollback", "algo.auto_tune", "algo.live_tune", "hub.deployment_rollback"},
        capability=_CAPABILITIES[capability],
    )


def build_registry(specs: Iterable[CommandSpec]) -> Mapping[str, CommandSpec]:
    """Validate declarations and freeze them; reject duplicates rather than overwrite."""
    registry: dict[str, CommandSpec] = {}
    commands: set[tuple[str, ...]] = set()
    for spec in specs:
        if spec.operation in registry:
            raise ValueError(f"duplicate operation: {spec.operation}")
        if spec.command in commands:
            raise ValueError(f"duplicate command: {spec.command}")
        domain, _, action = spec.operation.partition(".")
        if not domain or spec.domain != domain or spec.action != action:
            raise ValueError(f"invalid operation/domain/action: {spec.operation}")
        if not spec.command or spec.command[0] != domain or not spec.summary.strip() or not spec.owner.strip():
            raise ValueError(f"missing command/summary/owner: {spec.operation}")
        if spec.mutating != bool(spec.side_effects) or spec.mutating == (spec.effect_tier == "none"):
            raise ValueError(f"inconsistent effects: {spec.operation}")
        if (spec.supports_apply or spec.supports_preview) and not spec.mutating:
            raise ValueError(f"inconsistent apply/preview: {spec.operation}")
        if spec.capability.requires_native and not spec.capability.supports_native:
            raise ValueError(f"inconsistent native capability: {spec.operation}")
        registry[spec.operation] = spec
        commands.add(spec.command)
    return MappingProxyType(dict(sorted(registry.items())))


COMMAND_REGISTRY = build_registry(_make_spec(row) for row in _COMMAND_ROWS)

_CAPABILITY_FIELDS = tuple(sorted(field.name for field in fields(CommandCapability)))
_EFFECT_TIERS = frozenset(tier for tier, _, _ in _EFFECTS.values())
_STATES = frozenset(state for _, states, _ in _EFFECTS.values() for state in states)


def get_command_spec(operation: str) -> CommandSpec:
    """Look up the exact envelope operation; unknown operations raise KeyError."""
    return COMMAND_REGISTRY[operation]


def list_command_specs(
    *, domain: str | None = None, mutating: bool | None = None,
    capability: str | None = None, effect_tier: str | None = None,
    state: str | None = None,
) -> tuple[CommandSpec, ...]:
    """Return operation-sorted immutable specs; filters combine with AND.

    ``capability`` is a boolean field name of CommandCapability and selects true
    values. ``effect_tier`` matches the conservative effect category, while
    ``state`` selects specs whose potential-state tuple contains that value.
    Unknown capability/effect_tier/state values raise ValueError, never widen
    the query.
    """
    if capability is not None and capability not in _CAPABILITY_FIELDS:
        raise ValueError(f"unknown capability: {capability}")
    if effect_tier is not None and effect_tier not in _EFFECT_TIERS:
        raise ValueError(f"unknown effect_tier: {effect_tier}")
    if state is not None and state not in _STATES:
        raise ValueError(f"unknown state: {state}")
    return tuple(
        spec for spec in COMMAND_REGISTRY.values()
        if (domain is None or spec.domain == domain)
        and (mutating is None or spec.mutating == mutating)
        and (capability is None or getattr(spec.capability, capability))
        and (effect_tier is None or spec.effect_tier == effect_tier)
        and (state is None or state in spec.state)
    )


def list_capabilities(
    *, domain: str | None = None, mutating: bool | None = None,
    capability: str | None = None, effect_tier: str | None = None,
    state: str | None = None,
) -> dict[str, Any]:
    """Machine-readable static discovery, without config, network or file writes."""
    return {
        "schema_version": SCHEMA_VERSION,
        "commands": [spec.to_dict() for spec in list_command_specs(
            domain=domain, mutating=mutating, capability=capability,
            effect_tier=effect_tier, state=state,
        )],
    }


def capability_summary() -> dict[str, Any]:
    """Deterministic, JSON-ready per-domain command/effect/capability counts.

    Domains and capability field names are sorted. This is static declaration
    metadata only: capability counts describe supported routing paths, not
    available devices, DLLs, hosts or runtime evidence.
    """
    domains: dict[str, dict[str, Any]] = {}
    totals = {
        "command_count": 0,
        "mutating_count": 0,
        "capabilities": {name: 0 for name in _CAPABILITY_FIELDS},
    }
    for domain in sorted({spec.domain for spec in COMMAND_REGISTRY.values()}):
        specs = [spec for spec in COMMAND_REGISTRY.values() if spec.domain == domain]
        capabilities = {
            name: sum(1 for spec in specs if getattr(spec.capability, name))
            for name in _CAPABILITY_FIELDS
        }
        mutating_count = sum(1 for spec in specs if spec.mutating)
        domains[domain] = {
            "command_count": len(specs),
            "mutating_count": mutating_count,
            "capabilities": capabilities,
        }
        totals["command_count"] += len(specs)
        totals["mutating_count"] += mutating_count
        for name, count in capabilities.items():
            totals["capabilities"][name] += count
    return {"schema_version": SCHEMA_VERSION, "domains": domains, "totals": totals}


def parser_command_metadata(parser: Any) -> tuple[dict[str, Any], ...]:
    """Inspect an already-built argparse tree without parsing/executing handlers.

    Parser internals are isolated here because argparse exposes no public tree
    traversal API. Alias paths are included and therefore require declarations.
    """
    import argparse

    result: list[dict[str, Any]] = []

    def visit(node: Any, command: tuple[str, ...], summary: str) -> None:
        operation = node.get_default("op")
        if operation is not None:
            result.append({
                "operation": operation, "command": command, "summary": summary,
                "supports_apply": any("--apply" in a.option_strings for a in node._actions),
            })
        elif node.get_default("handler") is not None:
            raise ValueError(f"handler without operation: {command}")
        for action in node._actions:
            if isinstance(action, argparse._SubParsersAction):
                helps = {choice.dest: choice.help for choice in action._choices_actions}
                for name, child in action.choices.items():
                    visit(child, command + (name,), helps.get(name, ""))

    visit(parser, (), "")
    return tuple(result)


def validate_parser_registry(parser: Any) -> None:
    """Raise ValueError on missing/stale/duplicate operations or help/flag drift."""
    rows = parser_command_metadata(parser)
    operations = [row["operation"] for row in rows]
    duplicates = sorted({op for op in operations if operations.count(op) > 1})
    missing = sorted(set(operations) - COMMAND_REGISTRY.keys())
    stale = sorted(COMMAND_REGISTRY.keys() - set(operations))
    problems = []
    if duplicates:
        problems.append(f"duplicate parser operations: {duplicates}")
    if missing:
        problems.append(f"missing metadata: {missing}")
    if stale:
        problems.append(f"stale metadata: {stale}")
    for row in rows:
        spec = COMMAND_REGISTRY.get(row["operation"])
        if spec is not None:
            for key in ("command", "summary", "supports_apply"):
                if row[key] != getattr(spec, key):
                    problems.append(f"{spec.operation}: {key} differs from parser")
    if problems:
        raise ValueError("; ".join(problems))


def command_index(*, domain: str | None = None) -> str:
    """Render a deterministic docs/Skill summary for comparison, never write files."""
    lines = ["| Command | Operation | Summary |", "|---|---|---|"]
    for spec in list_command_specs(domain=domain):
        summary = spec.summary.replace("|", r"\|").replace("\n", " ")
        lines.append(f"| `{' '.join(spec.command)}` | `{spec.operation}` | {summary} |")
    return "\n".join(lines) + "\n"
