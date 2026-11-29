"""ACP（ACPlatform 2.5）训练平台的离线能力。

数据源只有工程文件，不启动 ACP：
    Project/<名>.prj     GBK 编码 JSON，顶层键 "组件管理器"
    Project/<名>/<组件>/ 数据集图片与 images_info.json

启动 ACP 的在线能力见 acp_bridge.py（以 python_script 方式被加载）。
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path

from . import acpjob, fsutil, paths

_MGR = "组件管理器"
_SKIP_ATTR = ("用户注释", "区域形状", "区域位置", "是否启用", "加载的组件库")


def prj_path(name: str) -> Path:
    p = Path(name)
    if p.suffix == ".prj":
        return p if p.is_absolute() else paths.ACP_PRJ_DIR / p
    return paths.ACP_PRJ_DIR / (name + ".prj")


def load_prj(name: str) -> dict:
    path = prj_path(name)
    if not path.exists():
        raise SystemExit("工程不存在: %s" % path)
    raw = path.read_bytes()
    for enc in ("gbk", "utf-8-sig", "utf-8"):
        try:
            return json.loads(raw.decode(enc))
        except (UnicodeDecodeError, json.JSONDecodeError):
            continue
    raise SystemExit("无法解析工程文件（未知编码或格式）: %s" % path)


def _manager(prj: dict) -> dict:
    return prj.get(_MGR) or {}


def _val(node) -> str:
    return ((node or {}).get("val") or "").strip()


def libs(prj: dict) -> list[str]:
    raw = _val(_manager(prj).get("加载的组件库"))
    return [x for x in raw.split(";") if x]


def components(prj: dict) -> tuple[list[str], list[str]]:
    """返回 (工厂名, 实例名)；实例名以 -数字 结尾。"""
    factories, instances = [], []
    for name, node in _manager(prj).items():
        if name in _SKIP_ATTR:
            continue
        if not isinstance(node, dict):
            continue
        tail = name.rsplit("-", 1)[-1]
        (instances if tail.isdigit() else factories).append(name)
    return sorted(factories), sorted(instances)


def list_projects(as_json: bool = False) -> int:
    if not paths.ACP_PRJ_DIR.exists():
        raise SystemExit("ACP 工程目录不存在: %s" % paths.ACP_PRJ_DIR)
    rows = []
    for p in sorted(paths.ACP_PRJ_DIR.glob("*.prj")):
        try:
            prj = load_prj(p.stem)
            _f, inst = components(prj)
            rows.append({"name": p.stem, "components": len(inst),
                         "libs": libs(prj), "size": p.stat().st_size})
        except SystemExit:
            rows.append({"name": p.stem, "components": None, "libs": [],
                         "size": p.stat().st_size})
    if as_json:
        print(json.dumps({"count": len(rows), "projects": rows},
                         ensure_ascii=False, indent=2))
        return 0
    print("%-20s %8s %10s  %s" % ("工程", "组件", "字节", "组件库"))
    for r in rows:
        print("%-20s %8s %10d  %s" % (
            r["name"],
            "-" if r["components"] is None else r["components"],
            r["size"], ";".join(r["libs"])))
    print("共 %d 个工程" % len(rows))
    return 0


def project_info(name: str, as_json: bool = False) -> int:
    path = prj_path(name)
    prj = load_prj(name)
    factories, instances = components(prj)
    mgr = _manager(prj)
    attrs = {k: _val(v) for k, v in mgr.items()
             if k not in _SKIP_ATTR and isinstance(v, dict) and _val(v)}
    data = {"project": path.stem, "path": str(path),
            "libs": libs(prj),
            "factories": factories, "instances": instances,
            "attrs": attrs}
    if as_json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0
    print("工程     : %s" % path.stem)
    print("路径     : %s" % path)
    print("组件库   : %s" % (";".join(data["libs"]) or "(空)"))
    print("工厂 %d 个: %s" % (len(factories), ", ".join(factories) or "-"))
    print("实例 %d 个: %s" % (len(instances), ", ".join(instances) or "-"))
    if attrs:
        print("其他属性:")
        for k, v in attrs.items():
            print("  %-18s = %s" % (k, v))
    return 0


def attr_get(name: str, key: str, as_json: bool = False) -> int:
    """离线读属性：key 形如 "组件.属性" 或单独的属性名（限组件管理器）。"""
    prj = load_prj(name)
    if "." in key:
        com, attr = key.split(".", 1)
        # 组件实例都在 "组件管理器" 下；顶层只有 VerifyFileLen 之类
        node = (prj.get(com) or {}).get(attr)
        if node is None:
            node = (_manager(prj).get(com) or {}).get(attr)
        if node is None:
            print("不存在: %s（组件 %s 没有属性 %s）" % (key, com, attr))
            return 4
    else:
        com, attr = _MGR, key
        node = _manager(prj).get(attr)
        if node is None:
            print("不存在: %s（组件管理器没有属性 %s）" % (attr, attr))
            return 4
    value = _val(node)
    if as_json:
        print(json.dumps({"component": com, "attribute": attr, "value": value},
                         ensure_ascii=False, indent=2))
    else:
        print("%s.%s = %s" % (com, attr, value))
    return 0


# ---------------------------------------------------------------- 桥脚本
_BRIDGE = Path(__file__).resolve().parent / "acp_bridge.py"
_BACKUP = paths.BACKUP_DIR / "acp" / "ACP_Console.yaml"


def _yaml_info() -> tuple[bytes, str, str, str]:
    """返回 (原始字节, 文本, 编码, 换行)；解不出来就报错，避免按错编码回写。"""
    raw = paths.ACP_YAML.read_bytes()
    enc = "utf-8-sig" if raw.startswith(b"\xef\xbb\xbf") else "utf-8"
    try:
        text = raw.decode(enc)
    except UnicodeDecodeError:
        enc = "gbk"
        try:
            text = raw.decode(enc)
        except UnicodeDecodeError:
            raise SystemExit("无法解码 %s（既不是 UTF-8 也不是 GBK）" % paths.ACP_YAML)
    return raw, text, enc, ("\r\n" if "\r\n" in text else "\n")


def _yaml_text() -> str:
    return _yaml_info()[1]


def _yaml_script(text: str) -> str:
    for line in text.splitlines():
        if line.strip().startswith("python_script:"):
            return line.split(":", 1)[1].strip().strip('"')
    return "(未设置)"


def bridge_status() -> int:
    if not paths.ACP_YAML.exists():
        print("找不到 %s" % paths.ACP_YAML)
        return 4
    cur = _yaml_script(_yaml_text())
    print("配置     : %s" % paths.ACP_YAML)
    print("当前脚本 : %s" % cur)
    print("桥脚本   : %s" % _BRIDGE)
    print("状态     : %s" % ("已安装" if Path(cur) == _BRIDGE else "未安装"))
    return 0


def bridge_install(apply: bool = False) -> int:
    if not paths.ACP_YAML.exists():
        print("找不到 %s" % paths.ACP_YAML)
        return 4
    raw, text, enc, nl = _yaml_info()
    old = _yaml_script(text)
    new_line = 'python_script: "%s"' % _BRIDGE.as_posix()
    lines = [new_line if ln.strip().startswith("python_script:") else ln
             for ln in text.splitlines()]
    print("# %s" % paths.ACP_YAML)
    print("  python_script: %s  ->  %s" % (old, _BRIDGE.as_posix()))
    if not apply:
        print("\n预览未写盘。确认后加 --apply（会先备份）。")
        return 0
    _BACKUP.parent.mkdir(parents=True, exist_ok=True)
    # 只备份第一次安装前的原始内容：二次 install 不能把已改过的 yaml 当原始态，
    # 否则 uninstall 永远回不到最初的配置（C-ACP-BACKUP）
    if not _BACKUP.exists():
        _BACKUP.write_bytes(raw)
    body = nl.join(lines)
    if text.endswith(("\n", "\r")):
        body += nl
    fsutil.write_bytes(paths.ACP_YAML, body.encode(enc))
    print("OK 已写入（%s，换行 %s）；备份: %s"
          % (enc, "CRLF" if nl == "\r\n" else "LF", _BACKUP))
    return 0


def bridge_uninstall() -> int:
    if not _BACKUP.exists():
        print("没有备份可还原: %s" % _BACKUP)
        return 4
    fsutil.write_bytes(paths.ACP_YAML, _BACKUP.read_bytes())
    # 还原后消费掉备份：之后再 install 会以当前（已还原的）内容作为新的原始态
    _BACKUP.unlink()
    print("OK 已还原 %s（来自备份，备份已消费）" % paths.ACP_YAML)
    return 0


# ---------------------------------------------------------------- 一次性桥调用
def _bridge_once(cmds: list[dict], timeout: float = 240.0) -> list[dict]:
    """启动一次 ACP，按顺序执行命令后退出（用于短动作，如改属性并保存）。"""
    import time as _t

    env = os.environ.copy()
    env.pop("MVPCLI_JOB_FILE", None)
    proc = subprocess.Popen([str(paths.ACP_EXE)], cwd=str(paths.ACP_DIR),
                            env=env, stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, encoding="utf-8", errors="replace")
    payload = "\n".join(json.dumps(c, ensure_ascii=False) for c in cmds) + "\n"
    try:
        out, _ = proc.communicate(payload, timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        raise SystemExit("ACP 调用超时（%.0f 秒）" % timeout)
    res = []
    for line in out.splitlines():
        line = line.strip()
        if line.startswith("{"):
            try:
                res.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return res
def _bridge_ready() -> bool:
    if not paths.ACP_YAML.exists():
        return False
    return Path(_yaml_script(_yaml_text())) == _BRIDGE


def _action_start(kind: str, algo: str, project: str = "",
                  out: str = "", as_json: bool = False,
                  extra_env: dict | None = None) -> int:
    if kind in ("train", "infer"):
        from . import elevate, taskgate
        if not elevate.is_admin() and not taskgate.exists():
            print("此类任务需要创建软链接（Windows 限制），普通权限会失败。")
            print("请先安装一次免 UAC 通道：")
            print("  mvpcli system task-install --apply   （需管理员执行一次）")
            return 5
    if not paths.ACP_EXE.exists():
        print("找不到 ACP_Console.exe: %s" % paths.ACP_EXE)
        return 5
    if not _bridge_ready():
        print("桥脚本未安装。先执行：")
        print("  mvpcli acp bridge install --apply")
        return 5
    running = acpjob.latest()
    if running is not None:
        running = _reconcile(running)     # 死作业先归并成 lost，不能永久挡住 start
    if running and running.get("state") in ("pending", "running"):
        print("已有任务在跑: %s（先 stop 或等它结束）" % running["id"])
        return 4

    job = acpjob.create(kind, algo=algo, project=project, out=out or None,
                        state="pending")
    job_path = acpjob.path_of(job["id"])
    log = job_path.with_suffix(".log")

    env = os.environ.copy()
    env.update({"MVPCLI_JOB_FILE": str(job_path), "MVPCLI_ALGO": algo})
    if project:
        env["MVPCLI_PROJECT"] = project
    if extra_env:
        env.update(extra_env)

    flags = 0
    if sys.platform == "win32":
        flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    with open(log, "wb") as fh:
        try:
            proc = subprocess.Popen([str(paths.ACP_EXE)], cwd=str(paths.ACP_DIR),
                                    env=env, stdin=subprocess.DEVNULL,
                                    stdout=fh, stderr=subprocess.STDOUT,
                                    creationflags=flags)
        except OSError as e:
            # 启动失败必须落到 failed，不能留下永远 pending 的记录挡住后续任务
            acpjob.patch(job["id"], state="failed", error="启动失败: %s" % e)
            print("启动 ACP 失败: %s" % e)
            return 5
    acpjob.set_meta(job["id"], pid=proc.pid, log=str(log))
    rc = proc.poll()
    if rc is not None:
        acpjob.patch(job["id"], state="failed",
                     error="ACP 启动后立即退出（退出码 %s）" % rc)
        print("ACP 启动后立即退出（退出码 %s），详见 %s" % (rc, log))
        return 5

    if as_json:
        print(json.dumps({"job_id": job["id"], "kind": kind, "algo": algo,
                          "pid": proc.pid, "state": "pending", "log": str(log)},
                         ensure_ascii=False, indent=2))
    else:
        print("已启动%s任务: %s" % ({"train": "训练", "export": "导出", "infer": "推理"}.get(kind, kind),
                                  job["id"]))
        print("  算法 : %s" % algo)
        print("  进程 : %d" % proc.pid)
        print("  日志 : %s" % log)
        print("  查询 : mvpcli acp train status %s" % job["id"])
    return 0


def train_start(algo: str, project: str = "", as_json: bool = False,
                set_pairs: str = "", restore: bool = False) -> int:
    env = {}
    if set_pairs:
        env["MVPCLI_SET"] = set_pairs
    if restore:
        env["MVPCLI_RESTORE"] = "1"
    return _action_start("train", algo, project, as_json=as_json, extra_env=env)


def eval_start(algo: str, project: str = "", as_json: bool = False,
               set_pairs: str = "", restore: bool = False) -> int:
    env = {}
    if set_pairs:
        env["MVPCLI_SET"] = set_pairs
    if restore:
        env["MVPCLI_RESTORE"] = "1"
    return _action_start("infer", algo, project, as_json=as_json, extra_env=env)


def export_start(algo: str, project: str = "", out: str = "",
                 as_json: bool = False) -> int:
    if not project:
        print("导出需要指定 --project（产物路径 = Project/<工程>/<算法>/infer_model/infer.onnx）")
        return 2
    model = paths.ACP_PRJ_DIR / project / algo / "infer_model" / "infer.onnx"
    before = None
    if model.exists():
        st = model.stat()
        before = {"size": st.st_size, "mtime": st.st_mtime}
    rc = _action_start("export", algo, project, out, as_json,
                       extra_env={"MVPCLI_MODEL_PATH": str(model)})
    if rc == 0:
        job = acpjob.latest("export")
        if job:
            acpjob.patch(job["id"], artifact_before=before,
                         artifact_path=str(model))
    return rc


def action_stop(job_id: str = "") -> int:
    job = acpjob.load(job_id) if job_id else acpjob.latest()
    if job is None:
        print("没有任务记录")
        return 4
    job = _reconcile(job)               # 进程已死的记录顺手清理掉
    if job.get("state") not in ("pending", "running"):
        print("任务已结束（%s），无需停止" % job.get("state"))
        return 0
    if job.get("pid") and not _pid_alive(job["pid"]):
        print("任务进程已不存在，记录已清理: %s" % job["id"])
        return 0
    acpjob.stop_flag(job["id"]).write_text("1", encoding="utf-8")
    print("已发出停止请求: %s（桥脚本会在 2 秒内响应）" % job["id"])
    return 0


def _pid_alive(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        import psutil
        return psutil.pid_exists(pid)
    except Exception:  # noqa: BLE001
        return False


def _job_age(job: dict) -> float:
    """记录创建至今的秒数；时间戳缺失/异常时返回 0（视为刚建，不急着判死）。"""
    try:
        return max(0.0, time.time() - time.mktime(
            time.strptime(job.get("created_at", ""), "%Y-%m-%dT%H:%M:%S")))
    except (TypeError, ValueError):
        return 0.0


def _reconcile(job: dict) -> dict:
    """把 pid 已死（或元数据丢失过久）的 pending/running 归并成 lost；
    不覆盖桥刚写入的终态（C08/C09）。"""
    if job.get("state") not in ("pending", "running"):
        return job
    if job.get("pid"):
        if _pid_alive(job["pid"]):
            return job
        fresh = acpjob.load(job["id"]) or job
        if fresh.get("state") not in ("pending", "running"):
            return fresh                 # 桥已写 done/failed，保留终态而不是改成 lost
        if _pid_alive(fresh.get("pid")):
            return fresh
        fresh["state"] = "lost"
        fresh["error"] = fresh.get("error") or "进程已退出，未留下终态"
        acpjob.save(fresh)
        return fresh
    # 没有 pid：正常启动后几秒内父进程就会补 meta；长时间仍没有说明启动元数据
    # 丢了（旧版本/文件被删），继续当 running 会永久挡住后续任务（C-ACP-STUCK）
    if _job_age(job) < 60:
        return job
    fresh = acpjob.load(job["id"]) or job
    if fresh.get("state") not in ("pending", "running") or fresh.get("pid"):
        return fresh
    fresh["state"] = "lost"
    fresh["error"] = fresh.get("error") or "没有进程记录，启动元数据已丢失"
    acpjob.save(fresh)
    return fresh


def _show(job: dict, as_json: bool) -> int:
    job = _reconcile(job)
    if as_json:
        print(json.dumps(job, ensure_ascii=False, indent=2))
        return 0
    print("任务     : %s（%s）" % (job["id"], job.get("kind")))
    print("状态     : %s" % job.get("state"))
    for k in ("algo", "project", "out", "pid", "started_at", "finished_at", "error"):
        if job.get(k) not in (None, ""):
            print("%-9s: %s" % (k, job[k]))
    if job.get("progress"):
        print("进度     : %s" % job["progress"])
    if job.get("result"):
        print("结果     : %s" % job["result"])
    if job.get("log"):
        print("日志     : %s" % job["log"])
    return 0


def train_status(job_id: str = "", as_json: bool = False) -> int:
    job = acpjob.load(job_id) if job_id else acpjob.latest()
    if job is None:
        print("没有任务记录")
        return 4
    return _show(job, as_json)


def train_stop(job_id: str = "") -> int:
    return action_stop(job_id)


# ---------------------------------------------------------------- MVP 联动
def link_mvp(project: str, mvp_project: str, as_json: bool = False) -> int:
    """核对 MVP 工程里的 ACP 推理工具所引用的算法组件是否有可用模型。"""
    from . import projectops

    prj = load_prj(project)
    _f, instances = components(prj)
    xmlns = projectops.read_text(paths.project_file(mvp_project))

    refs: dict[str, list[str]] = {}
    for m in re.finditer(r'<Component name="(ACP2?推理工具[^"]*)"', xmlns):
        name = m.group(1)
        blk = xmlns[m.start(): xmlns.find("</Component>", m.start())]
        lists = []
        for attr in ("输出AI组件", "用于定位的AI组件"):
            mm = re.search(r"<%s[^>]*>\s*<Val>([^<]*)</Val>" % attr, blk)
            if mm:
                lists += [x.strip() for x in mm.group(1).split(";") if x.strip()]
        if lists:
            refs[name] = sorted(set(lists))

    rows = []
    for tool, comps in refs.items():
        for comp in comps:
            base = paths.ACP_PRJ_DIR / project / comp / "infer_model" / "infer.onnx"
            rows.append({"tool": tool, "component": comp,
                         "in_project": comp in instances,
                         "model": str(base), "model_exists": base.exists(),
                         "size": base.stat().st_size if base.exists() else 0})

    bad = [r for r in rows if not (r["in_project"] and r["model_exists"])]
    if as_json:
        print(json.dumps({"mvp_project": mvp_project, "acp_project": project,
                          "count": len(rows), "ok": not bad, "rows": rows},
                         ensure_ascii=False, indent=2))
        return 0 if not bad else 4

    if not rows:
        print("MVP 工程 %s 里没有引用 ACP 组件的推理工具" % mvp_project)
        return 4
    print("%-24s %-18s %-8s %s" % ("MVP 工具", "ACP 组件", "模型", "大小"))
    for r in rows:
        flag = "OK" if (r["in_project"] and r["model_exists"]) else "缺失"
        print("%-24s %-18s %-8s %s" % (
            r["tool"], r["component"], flag,
            "%.1fMB" % (r["size"] / 1048576) if r["size"] else "-"))
    print("\n共 %d 个引用，%d 个有问题" % (len(rows), len(bad)))
    return 0 if not bad else 4


def job_wait(job_id: str = "", timeout: float = 600.0,
             interval: float = 2.0, as_json: bool = False) -> int:
    """阻塞直到任务进入终态（done/failed/aborted/lost），避免上层 sleep 轮询。"""
    import time as _t

    job = acpjob.load(job_id) if job_id else acpjob.latest()
    if job is None:
        print("没有任务记录")
        return 4
    end = _t.time() + timeout
    while _t.time() < end:
        fresh = acpjob.load(job["id"])
        if fresh:
            job = _reconcile(fresh)
        if job.get("state") not in ("pending", "running"):
            _show(job, as_json)
            # 显示与任务成功语义分离：只有 done 才算成功，failed/aborted/lost 返回非零
            return 0 if job.get("state") == "done" else 4
        _t.sleep(interval)
    print("等待超时（%.0f 秒），任务仍在 %s" % (timeout, job.get("state")))
    return 1


def job_list(as_json: bool = False) -> int:
    jobs = acpjob.all_jobs()
    if as_json:
        print(json.dumps({"count": len(jobs), "jobs": jobs},
                         ensure_ascii=False, indent=2))
        return 0
    if not jobs:
        print("还没有任务记录")
        return 0
    print("%-20s %-6s %-9s %-10s %s" % ("ID", "类型", "状态", "算法", "更新时间"))
    for j in jobs:
        print("%-20s %-6s %-9s %-10s %s" % (
            j.get("id"), j.get("kind"), j.get("state"),
            j.get("algo") or "-", j.get("updated_at")))
    return 0



def attr_all(name: str, component: str, as_json: bool = False) -> int:
    """离线列出某组件的全部属性（来自 .prj）。"""
    prj = load_prj(name)
    node = _manager(prj).get(component)
    if not isinstance(node, dict):
        print("工程里没有组件: %s" % component)
        return 4
    attrs = {k: _val(v) for k, v in node.items() if isinstance(v, dict)}
    if as_json:
        print(json.dumps({"component": component, "count": len(attrs),
                          "attributes": attrs}, ensure_ascii=False, indent=2))
        return 0
    print("组件 : %s（%d 个属性）" % (component, len(attrs)))
    for k, v in attrs.items():
        print("  %-16s = %s" % (k, v))
    return 0


def dataset_split(name: str, component: str, ratio: int,
                  lock: bool, apply: bool) -> int:
    path = prj_path(name)
    prj = load_prj(name)
    node = _manager(prj).get(component)
    if not isinstance(node, dict):
        print("工程里没有组件: %s" % component)
        return 4
    old = _val(node.get("训练集占比")) or "(未设置)"
    print("# 目标: %s" % path)
    print("  组件       : %s" % component)
    print("  训练集占比 : %s -> %d" % (old, ratio))
    if lock:
        print("  锁定样本划分: %s -> true" % (_val(node.get("锁定样本划分")) or "false"))
    if not apply:
        print("\n预览未写盘。确认后加 --apply（会先备份）。")
        return 0

    baseline = path.read_bytes()             # 预览时读到的原始字节，落盘前复核
    _BACKUP.parent.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    bak_dir = _BACKUP.parent / ("%s_%s_%s" % (stamp, path.stem, uuid.uuid4().hex[:6]))
    bak_dir.mkdir(parents=True, exist_ok=False)
    bak = bak_dir / (path.stem + ".prj")
    bak.write_bytes(baseline)

    if path.read_bytes() != baseline:
        raise SystemExit("工程文件在读取后被修改，已中止写入；备份在 %s" % bak_dir)

    node.setdefault("训练集占比", {})["val"] = str(ratio)
    if lock:
        node.setdefault("锁定样本划分", {})["val"] = "true"
    # 保持 ACP 自己的写法（4 空格缩进 + CRLF），避免把工程压成单行后难以对比
    raw = json.dumps(prj, ensure_ascii=False, indent=4).replace("\n", "\r\n") + "\r\n"
    fsutil.write_bytes(path, raw.encode("gbk"))
    try:
        check = json.loads(path.read_bytes().decode("gbk"))
        got = ((check.get(_MGR) or {}).get(component) or {}).get("训练集占比", {}).get("val")
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        print("写后校验失败，已回滚: %s" % exc)
        fsutil.write_bytes(path, bak.read_bytes())
        return 1
    if str(got) != str(ratio):
        print("写后读回不一致（%s），已回滚" % got)
        fsutil.write_bytes(path, bak.read_bytes())
        return 1
    print("OK 已写入；备份: %s（读回 %s）" % (bak, got))
    print("提示：下次训练会按新比例重新建数据集；锁定后不会自动重划。")
    return 0


def _train_config(name: str, component: str) -> dict | None:
    p = paths.ACP_PRJ_DIR / Path(name).stem / component / "train_config.json"
    if not p.exists():
        return None
    raw = p.read_bytes()
    for enc in ("utf-8-sig", "gbk"):
        try:
            return json.loads(raw.decode(enc))
        except (UnicodeDecodeError, json.JSONDecodeError):
            continue
    return None


def _label_counts(cfg: dict) -> tuple[dict, int, int]:
    """返回 (标签->框数, 图片数, 已标注图片数)。"""
    anno = cfg.get("m_mapDSAnnoInfo") or []
    views = cfg.get("m_mapDSViewInfo") or []
    counts, annotated = {}, 0
    for item in anno:
        boxes = item.get("value") or []
        if boxes:
            annotated += 1
        for b in boxes:
            nm = (b or {}).get("label_name") or "?"
            counts[nm] = counts.get(nm, 0) + 1
    return counts, len(views), annotated


def dataset_info(name: str, component: str, as_json: bool = False) -> int:
    """优先解析 <组件>/train_config.json（真实标注），否则回退到目录统计。"""
    cfg = _train_config(name, component)
    if cfg is not None:
        counts, images, annotated = _label_counts(cfg)
        labels = [x.get("key") for x in (cfg.get("m_mapDSLabelInfo") or [])]
        node = (_manager(load_prj(name)).get(component) or {})
        split = {k: _val(node.get(k)) for k in
                 ("训练集占比", "锁定样本划分", "样本总数", "训练样本数", "验证样本数", "数据源")}
        out = {"component": component, "source": "train_config.json",
               "images": images, "annotated": annotated, "boxes": sum(counts.values()),
               "labels": labels, "label_counts": counts, "split": split}
        if as_json:
            print(json.dumps(out, ensure_ascii=False, indent=2))
            return 0
        print("组件     : %s（train_config.json）" % component)
        print("图片     : %d 张，已标注 %d 张" % (images, annotated))
        print("标注框   : %d 个" % sum(counts.values()))
        print("标签表   : %s" % (", ".join(labels) or "-"))
        if counts:
            print("分布     : %s" % ", ".join("%s=%d" % kv for kv in
                                            sorted(counts.items(), key=lambda x: -x[1])))
        if split.get("训练集占比"):
            print("划分     : 训练集占比 %s%%，训练 %s / 验证 %s（锁定=%s）" % (
                split["训练集占比"], split.get("训练样本数") or "-",
                split.get("验证样本数") or "-", split.get("锁定样本划分") or "false"))
        return 0

    base = paths.ACP_PRJ_DIR / Path(name).stem / component
    if not base.exists():
        print("没有该组件的目录: %s" % base)
        return 4
    images = [p for p in base.rglob("*") if p.suffix.lower() in
              (".png", ".jpg", ".jpeg", ".bmp", ".tif", ".tiff")]
    out = {"component": component, "source": "directory", "dir": str(base),
           "images": len(images), "annotated": 0, "boxes": 0,
           "labels": [], "label_counts": {}}
    if as_json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0
    print("组件     : %s（仅目录统计，无 train_config.json）" % component)
    print("目录     : %s" % base)
    print("图片     : %d 张" % len(images))
    return 0


def eval_result(name: str, component: str, as_json: bool = False) -> int:
    """读取最近一次推理结果（离线）。

    来源是 train_config.json，只在“保存工程”时写盘，所以可能比刚跑完的推理旧；
    在线结果请用 `acp job wait` 的 result。
    """
    cfg = _train_config(name, component)
    if cfg is None:
        print("没有 train_config.json: %s" % component)
        return 4
    cfg_path = paths.ACP_PRJ_DIR / Path(name).stem / component / "train_config.json"
    import time as _t
    mtime = _t.strftime("%Y-%m-%d %H:%M:%S",
                        _t.localtime(cfg_path.stat().st_mtime))
    preds = cfg.get("m_mapDSPredictResult") or []
    images = sum(1 for p in preds if (p.get("value") or []))
    counts, conf = {}, []
    for p in preds:
        for b in (p.get("value") or []):
            nm = (b or {}).get("label_name") or "?"
            counts[nm] = counts.get(nm, 0) + 1
            c = (b or {}).get("confidence_patition")
            if isinstance(c, (int, float)):
                conf.append(c)
    out = {"component": component, "images_with_pred": images,
           "total_boxes": sum(counts.values()), "label_counts": counts,
           "conf_avg": round(sum(conf) / len(conf), 1) if conf else None,
           "source": str(cfg_path), "saved_at": mtime}
    if as_json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0
    print("组件       : %s" % component)
    print("有预测的图 : %d 张" % images)
    print("预测框     : %d 个" % sum(counts.values()))
    if counts:
        print("分布       : %s" % ", ".join("%s=%d" % kv for kv in
                                          sorted(counts.items(), key=lambda x: -x[1])))
    if out["conf_avg"] is not None:
        print("平均置信度 : %.1f" % out["conf_avg"])
    print("落盘时间   : %s（保存工程时写入，可能旧于最近一次推理）" % mtime)
    return 0
