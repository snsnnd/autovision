"""Parser registration for editing commands (split from cli.build_parser)."""

from __future__ import annotations

import argparse

from . import CommandContext


def register(sub: argparse._SubParsersAction, common: argparse.ArgumentParser, ctx: CommandContext) -> None:
    script_dom = ctx.domain("script")
    skill_dom = ctx.domain("skill")

    # script (offline TCC C-script inspection & MVPScriptTest runner)
    sc_p = sub.add_parser("script", parents=[common], help="C 语言脚本查看与 MVPScriptTest 离线编译验证")
    sc_sub = sc_p.add_subparsers(dest="action", required=True)
    p = sc_sub.add_parser("list", parents=[common], help="列出 Com_dll 与工程目录下的 .c 脚本")
    p.add_argument("--project", help="仅过滤指定工程目录下的脚本")
    p.add_argument("--compact", action="store_true", help="精简返回（仅输出去重 scripts 与计数，省略重复分组数组）")
    p.set_defaults(op="script.list", handler=lambda a: script_dom.script_list(
        ctx.cfg(a), project=a.project, compact=a.compact
    ))

    p = sc_sub.add_parser("read", parents=[common], help="按 GBK/UTF-8 自动解码读取 .c 脚本源码")
    p.add_argument("script")
    p.add_argument("--project", help="从指定工程子目录解析相对脚本名")
    p.add_argument("--head", type=int, default=0, help="仅输出前 N 行")
    p.add_argument("--tail", type=int, default=0, help="仅输出最后 N 行")
    p.add_argument("--range", dest="line_range", help="按 1-based 行号范围读取（如 10:80）")
    p.set_defaults(op="script.read", handler=lambda a: script_dom.script_read(
        ctx.cfg(a), a.script, project=a.project, tail=a.tail, head=a.head, line_range=a.line_range
    ))

    p = sc_sub.add_parser("test", parents=[common], help="调用 MVPScriptTest.exe 对 .c 脚本进行离线编译、重定位与回调仿真")
    p.add_argument("script")
    p.add_argument("--project", help="从工程 XML 加载所属组件及关联组件属性作为预置 --attr")
    p.add_argument("--attr", action="append", dest="attrs", help="预置外部/自身属性 键=值（可重复，优先于 --project）")
    p.add_argument("--timeout", type=float, default=15.0, help="超时秒数（默认 15s）")
    p.add_argument("--compact", action="store_true", help="精简输出（省略冗长日志与属性全量表，保留关键状态）")
    p.set_defaults(op="script.test", handler=lambda a: script_dom.script_test(
        ctx.cfg(a), a.script, project=a.project, attrs=a.attrs, timeout=a.timeout, compact=a.compact
    ))

    p = sc_sub.add_parser("write", parents=[common], help="在工程子目录下安全写入/更新 .c 脚本（默认 GBK + 预编译校验）")
    p.add_argument("project")
    p.add_argument("filename", help="目标单层脚本文件名（如 pin_pitch.c）")
    p.add_argument("--content", help="脚本源码文本")
    p.add_argument("--from-file", dest="from_file", help="从本地源文件路径读取代码（传 - 从 stdin 读取）")
    p.add_argument("--from-stdin", dest="from_stdin", action="store_true", help="从标准输入 stdin 读取脚本源码（避免 PS5.1 转义）")
    p.add_argument("--encoding", default="gbk", choices=["gbk", "utf-8", "utf-8-sig"], help="输出编码（默认 gbk）")
    p.add_argument("--no-verify", "--allow-unverified-write", dest="no_verify", action="store_true",
                   help="跳过 MVPScriptTest 预编译检查（显式标记为 unverified write，自动化默认禁止）")
    p.add_argument("--attr", action="append", dest="attrs", help="预编译时附加 --attr 键=值")
    p.add_argument("--live", action="store_true",
                   help="通过运行中的 native 18066 内核写入并重设 组件源代码文件（需同时 --apply 与 --live-comp）")
    p.add_argument("--live-comp", dest="live_comp", help="--live 时脚本所属组件名")
    p.add_argument("--live-expect", dest="live_expect", action="append",
                   help="--live 运行态期望 组件.属性=值（可重复）；未达成会回滚并失败")
    p.add_argument("--live-timeout", dest="live_timeout", type=float, default=10.0)
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="script.write", handler=lambda a: script_dom.script_write(
        ctx.cfg(a), a.project, a.filename, content=a.content, from_file=a.from_file,
        from_stdin=a.from_stdin, encoding=a.encoding, verify=not a.no_verify, attrs=a.attrs, apply=a.apply,
        live=bool(getattr(a, "live", False)), live_comp=getattr(a, "live_comp", None),
        live_expect=getattr(a, "live_expect", None), live_timeout=getattr(a, "live_timeout", 10.0),
    ))

    p = sc_sub.add_parser("scaffold", parents=[common], help="生成符合 MVPScriptTest ABI 与 GBK 规范的 C 脚本骨架及可选 .ui 双件套（默认预览，加 --apply 落盘）")
    p.add_argument("project")
    p.add_argument("filename", help="目标脚本文件名（如 demo.c）")
    p.add_argument("--mode", choices=["image", "tool", "flow", "component", "atomic-shm", "shm"], default="image",
                   help="image|tool=检测器脚本(OnImageProc)，flow|component=顶层脚本组件(OnRecvData)，atomic-shm=Win32 SPSC共享内存原子包发布脚本")
    p.add_argument("--shm", help="atomic-shm 模式的 Win32 共享内存环名（默认按脚本文件名生成 Local\\vcli_atomic_<name>）")
    p.add_argument("--link-attr", dest="link_attrs", action="append", default=[],
                   help="atomic-shm 模式下同帧打包的属性名或 上游节点.属性名（可重复或逗号分隔）")
    p.add_argument("--params-json", dest="params_json", help="声明式参数 JSON（路径 / - 从 stdin 读取 / 内联 JSON）")
    p.add_argument("--with-ui", dest="with_ui", action="store_true", help="同时生成与 ADD_ATTR 同名 whatsThis 绑定的 Qt .ui 属性页")
    p.add_argument("--factory", help="QApp 中的工具/组件显示名称（默认取脚本文件名去掉后缀）")
    p.add_argument("--ui-dir", dest="ui_dir", help="属性页 .ui 输出目录（默认 .state/ui_staging/<project>，严禁指向 bin_win64）")
    p.add_argument("--main-ui", dest="main_ui", help="待挂载工具栏按钮的隔离 f_mainFrame.ui 路径（如 .state/ui_staging/f_mainFrame.ui）")
    p.add_argument("--bootstrap-ui", dest="bootstrap_ui", action="store_true", help="若 --main-ui 尚不存在，从只读模板拷贝初始化后再挂载")
    p.add_argument("--timeout", type=float, default=15.0)
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="script.scaffold", handler=lambda a: script_dom.script_scaffold(
        ctx.cfg(a), a.project, a.filename, mode=a.mode, shm=a.shm,
        link_attrs=[x.strip() for item in (a.link_attrs or []) for x in item.split(",") if x.strip()],
        params_json=a.params_json,
        with_ui=a.with_ui, factory=a.factory, ui_dir=a.ui_dir, main_ui=a.main_ui,
        bootstrap_ui=a.bootstrap_ui, apply=a.apply, timeout=a.timeout
    ))

    p = sc_sub.add_parser("ui-bind", parents=[common], help="为既有 C 脚本或声明生成/校验 <factory>.ui 并挂载 f_mainFrame.ui 工具栏按钮（默认预览）")
    p.add_argument("project")
    p.add_argument("factory", help="QApp 工厂/按钮显示名称")
    p.add_argument("--script", help="读取工程下既有 .c 脚本并自动提取 ADD_ATTR* 声明")
    p.add_argument("--params-json", dest="params_json", help="显式参数 JSON（路径 / - / 内联）")
    p.add_argument("--ui-file", dest="ui_file", help="校验指定现有 .ui 文件的 whatsThis 是否与脚本属性一致")
    p.add_argument("--ui-dir", dest="ui_dir", help="输出 <factory>.ui 目录（默认 .state/ui_staging/<project>）")
    p.add_argument("--main-ui", dest="main_ui", help="隔离 f_mainFrame.ui 路径（在 f_ImgObjToolBar 插入 QPushButton）")
    p.add_argument("--bootstrap-ui", dest="bootstrap_ui", action="store_true", help="若 --main-ui 不存在，从只读模板复制初始化")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="script.ui_bind", handler=lambda a: script_dom.script_ui_bind(
        ctx.cfg(a), a.project, a.factory, script=a.script, params_json=a.params_json,
        ui_file=a.ui_file, ui_dir=a.ui_dir, main_ui=a.main_ui, bootstrap_ui=a.bootstrap_ui,
        apply=a.apply
    ))

    p = sc_sub.add_parser("bench", parents=[common], help="基于参数矩阵/扫描或缓存图像路径批量执行 MVPScriptTest 离线回归")
    p.add_argument("script")
    p.add_argument("--project")
    p.add_argument("--cases", dest="cases_file", help="参数对象数组 JSON 文件")
    p.add_argument("--sweep", help="单参数候选扫描（格式：属性=v1,v2,v3）")
    p.add_argument("--buffer-project", dest="buffer_project", help="从环形缓冲区读取图片路径作为输入用例")
    p.add_argument("--image-attr", dest="buffer_image_attr", help="配合 --buffer-project 指定接收图像路径的脚本属性名")
    p.add_argument("--status", choices=["ok", "ng", "unknown"])
    p.add_argument("--limit", type=int, default=8)
    p.add_argument("--timeout", type=float, default=15.0)
    p.set_defaults(op="script.bench", handler=lambda a: script_dom.script_bench(
        ctx.cfg(a), a.script, project=a.project, cases_file=a.cases_file, sweep=a.sweep,
        buffer_project=a.buffer_project, buffer_image_attr=a.buffer_image_attr, status=a.status,
        limit=a.limit, timeout=a.timeout,
    ))
    # skill (progressive disclosure for agents)
    sk_p = sub.add_parser("skill", parents=[common], help="渐进式披露 Agent Skill 与动态能力上下文")
    sk_sub = sk_p.add_subparsers(dest="action", required=True)
    p = sk_sub.add_parser("list", parents=[common], help="显示 L1 精简索引与可按需展开的 topic 列表")
    p.add_argument("--compact", action="store_true", help="省略 index_markdown 全文，仅返回 topic 目录清单")
    p.add_argument("--commands", action="store_true", help="附带由 command registry 生成的机器可读命令能力")
    p.add_argument("--domain", help="只返回指定命令域的能力元数据")
    p.add_argument("--mutating", action=argparse.BooleanOptionalAction, default=None,
                   help="只返回会/不会产生副作用的命令（--mutating / --no-mutating）")
    p.add_argument("--capability", help="只返回支持指定 capability 的命令（如 supports_native / requires_host）")
    p.add_argument("--effect-tier", dest="effect_tier", help="只返回指定 effect_tier 的命令")
    p.set_defaults(op="skill.list", handler=lambda a: skill_dom.skill_list(
        ctx.cfg(a), compact=a.compact, commands=getattr(a, "commands", False),
        domain=getattr(a, "domain", None), mutating=getattr(a, "mutating", None),
        capability=getattr(a, "capability", None),
        effect_tier=getattr(a, "effect_tier", None),
    ))

    p = sk_sub.add_parser("show", parents=[common], help="按需读取指定 topic 的 L2 详细指南")
    p.add_argument("topic")
    p.set_defaults(op="skill.show", handler=lambda a: skill_dom.skill_show(ctx.cfg(a), a.topic))

    p = sk_sub.add_parser("context", parents=[common], help="动态扫描当前可用算法、宿主与目标工程摘要")
    p.add_argument("--project")
    p.add_argument("--compact", action="store_true", help="精简输出（仅返回按大类汇总与已就绪名称列表，避免全量算法清单膨胀）")
    p.set_defaults(op="skill.context", handler=lambda a: skill_dom.skill_context(
        ctx.cfg(a), project=a.project, compact=a.compact
    ))
