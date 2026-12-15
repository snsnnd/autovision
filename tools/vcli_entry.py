"""PyInstaller entrypoint for the standalone vcli executable."""

from __future__ import annotations

import os
import sys

from vision_cli.cli import main


def _run_double_click_console() -> int:
    """Launch elevated background daemon cleanly and keep console open with live controls."""
    print("正在启动 / 连接 vcli 常驻后台服务（若弹出 UAC 提权框请点允许）...", flush=True)
    rc = main(["daemon", "start"])
    print("", flush=True)
    main(["daemon", "status"])
    print("", flush=True)
    if rc == 0:
        print("说明: 常驻 daemon 已在后台静默运行；直接回车或关闭窗口不会停止后台服务。", flush=True)
        print("指令: [status] 刷新状态 | [stop] 停止后台 daemon | [help] 查看命令 | [回车] 退出窗口", flush=True)
    else:
        print(f"启动异常 (exit_code={rc})，可输入 status 查看详情或按回车关闭。", flush=True)

    while True:
        try:
            cmd = input("vcli> ").strip()
        except (EOFError, KeyboardInterrupt):
            return rc
        if not cmd or cmd.lower() in ("exit", "quit", "q"):
            return rc
        if cmd.lower() == "status":
            main(["daemon", "status"])
        elif cmd.lower() == "stop":
            main(["daemon", "stop"])
        elif cmd.lower() == "help":
            main(["--help"])
        else:
            main(cmd.split())


if __name__ == "__main__":
    # When double-clicking frozen vcli.exe with zero args, start resident elevated daemon
    # and keep a friendly interactive control console open instead of flashing & disappearing.
    if (
        getattr(sys, "frozen", False)
        and len(sys.argv) <= 1
        and os.environ.get("VCLI_NO_INTERACTIVE") != "1"
    ):
        raise SystemExit(_run_double_click_console())
    raise SystemExit(main(sys.argv[1:]))
