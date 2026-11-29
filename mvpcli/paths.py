# -*- coding: utf-8 -*-
"""固定路径与三个目标软件的注册表。

所有路径均由本文件推导，禁止在别处硬编码盘符：
    CLI_DIR   = D:/vision_work/bin_win64/VisionCLI
    BIN       = D:/vision_work/bin_win64        (MVP/QApp 运行目录)
    ROOT      = D:/vision_work                  (工程根，project_guard 的 --root)
"""
from __future__ import annotations

from pathlib import Path

CLI_DIR = Path(__file__).resolve().parent.parent
BIN = CLI_DIR.parent
ROOT = BIN.parent

PROJECT_DIR = BIN / "Project"
LOG_DIR = BIN / "log"
PYLIB = BIN / "pyLib"
QAPP_TEST = BIN / "QAppScriptTest"

# 内置工具：优先用 VisionCLI 自带副本（tools/ 下），缺失时回落到 bin_win64 下的原始目录
TOOLS_DIR = CLI_DIR / "tools"
TOOLKIT = (TOOLS_DIR / "agenttoolkit") if (TOOLS_DIR / "agenttoolkit").is_dir() \
    else (BIN / "AgentToolkit")
UITEMPLATE = (TOOLS_DIR / "uitemplate") if (TOOLS_DIR / "uitemplate").is_dir() \
    else (BIN / "UITemplate")

# 任务记录统一放在 VisionCLI/.jobs 下（gate=提权网关，sessions=模拟器会话，acp=训练作业）
JOBS_DIR = CLI_DIR / ".jobs"
GATE_DIR = JOBS_DIR / "gate"
SESSIONS_DIR = JOBS_DIR / "sessions"
ACP_JOBS_DIR = JOBS_DIR / "acp"
PCP_EDITOR_DIR = ROOT / "PCPlatform"
VIRPCP_DIR = ROOT / "VirPCP"

# ACP 训练平台（独立安装，可通过环境变量 MVPCLI_ACP_DIR 覆盖）
import os as _os

ACP_DIR = Path(_os.environ.get("MVPCLI_ACP_DIR") or r"D:\ACP\ACP2.5.v524")
ACP_EXE = ACP_DIR / "ACP_Console.exe"
ACP_YAML = ACP_DIR / "ACP_Console.yaml"
ACP_PRJ_DIR = ACP_DIR / "Project"

# 所有备份统一落在此处，避免污染运行目录
BACKUP_DIR = CLI_DIR / ".backups"

# project_guard.py 的持有进程白名单（写工程前必须全部关闭）
HOLDER_NAMES = ("MVPlatform", "MVP_QApp", "MVP_Console", "MVP_ParaTuning", "PCPlatform", "VirQt")

# 注册表：
#   process   = 需要匹配的进程名（不含扩展名，比较时忽略大小写）
#   exe       = 首选可执行文件
#   alt       = 备选可执行文件（按顺序探测，第一个存在者生效）
#   launcher  = 若给出，则用它启动（内部会补齐 DLL 搜索路径），exe 仅作存在性检查
#   cwd       = 启动工作目录（必须是 exe 所在目录，否则相对路径资源找不到）
#   cfg       = 主配置文件（None 表示该程序没有可封装的配置文件）
APPS: dict[str, dict] = {
    "mvp": {
        "label": "MVP 视觉工程平台",
        "process": ["MVPlatform"],
        "exe": BIN / "MVPlatform.exe",
        "launcher": BIN / "start_mvplatform_acp.cmd",
        "cwd": BIN,
        "cfg": BIN / "MVPlatform.cfg",
        "group": "app",
    },
    "console": {
        "label": "MVP 精简运行入口",
        "process": ["MVP_Console"],
        "exe": BIN / "MVP_Console.exe",
        "cwd": BIN,
        "cfg": BIN / "MVP_Console.cfg",
        "group": "app",
    },
    "pcp": {
        "label": "PCP 工程编辑器",
        "process": ["PCPlatform"],
        "exe": PCP_EDITOR_DIR / "PCPlatform.exe",
        "alt": [BIN / "PCPlatform.exe"],
        "cwd": PCP_EDITOR_DIR,
        "cfg": None,
        "group": "app",
    },
    "virpcp": {
        "label": "PCP 虚拟下位机",
        "process": ["VirQt"],
        "exe": VIRPCP_DIR / "VirQt.exe",
        "cwd": VIRPCP_DIR,
        "cfg": VIRPCP_DIR / "configs.xml",
        "group": "app",
    },
    "qapp": {
        "label": "QApp 操作员界面",
        "process": ["MVP_QApp"],
        "exe": BIN / "MVP_QApp.exe",
        "cwd": BIN,
        "cfg": BIN / "MVP_QApp.cfg",
        "group": "app",
    },
    "sim": {
        "label": "QApp 界面脚本模拟器",
        "process": ["QAppSimulator"],
        "exe": BIN / "QAppSimulator.exe",
        "cwd": BIN,
        "cfg": None,
        "group": "tool",
    },
}

# 三个主软件（用户要求的封装范围）
PRIMARY = ("mvp", "pcp", "qapp")


def resolve_exe(key: str) -> Path:
    spec = APPS[key]
    for cand in [spec["exe"], *(spec.get("alt") or [])]:
        if Path(cand).exists():
            return Path(cand)
    return Path(spec["exe"])


def require_exe(key: str) -> Path:
    exe = resolve_exe(key)
    if not exe.exists():
        raise SystemExit("找不到可执行文件: %s（请确认目录结构未变动）" % exe)
    return exe


def spec(key: str) -> dict:
    if key not in APPS:
        raise SystemExit("未知软件标识: %s（可选: %s）" % (key, ", ".join(APPS)))
    return APPS[key]


def project_file(name: str) -> Path:
    """接受 'test' / 'test.xml' / 绝对路径，返回工程 XML 路径。"""
    p = Path(name)
    if p.is_absolute():
        if not p.exists():
            raise SystemExit("工程文件不存在: %s" % p)
        return p
    if p.suffix.lower() != ".xml":
        p = p.with_suffix(".xml")
    full = PROJECT_DIR / p
    if not full.exists():
        raise SystemExit("工程不存在: %s（可用 `mvpcli project list` 查看）" % full)
    return full


def add_toolkit_path() -> None:
    """把内置的 AgentToolkit 目录加入 sys.path（TOOLKIT 已自动指向 VisionCLI/tools/agenttoolkit）。"""
    import sys

    p = str(TOOLKIT)
    if TOOLKIT.is_dir() and p not in sys.path:
        sys.path.insert(0, p)
