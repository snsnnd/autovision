"""ACP 桥脚本：由 ACP_Console.exe 以 python_script 方式加载（接管模式）。

两种运行方式：

1) 训练模式（CLI 后台拉起时）：环境变量
     MVPCLI_JOB_FILE  任务状态 JSON 的完整路径
     MVPCLI_ALGO      算法组件名，如 YoloRotDet-5
     MVPCLI_PROJECT   可选，训练前加载的工程名
     MVPCLI_TIMEOUT   可选，秒，默认 86400
   桥脚本触发训练，轮询进度与停止标记，事件到达即落盘，结束后退出。

2) 交互模式（人工调试）：stdin 一行一条 JSON，stdout 一行一条 JSON。
     {"id":1,"cmd":"attr.get","args":{"name":"组件管理器.当前工程名称"}}

本脚本被 ACP 内嵌解释器加载，**不能 import mvpcli**，只能依赖标准库与 ACP。
"""
from __future__ import annotations

import json
import os
import sys
import time
import traceback
from pathlib import Path

_EVT = {"train": None}          # TRAIN_COMPLETE / TRAIN_TERMINATE
_ACTIONS = {
    "train":  {"trigger": "开始训练",     "abort": "中止训练",
               "progress": "训练进度",     "done": "EVENT_MAJOR_TRAIN_COMPLETE"},
    "export": {"trigger": "导出推理模型", "abort": "",
               "progress": "",             "done": "EVENT_MAJOR_EXPORT_MODEL_COMPLETE"},
    "infer":  {"trigger": "数据集推理",   "abort": "",
               "progress": "推理进度",     "done": "EVENT_MAJOR_INFER_DATASET_COMPLETE"},
}
_PROGRESS_ATTRS = ("训练进度", "推理进度", "建立数据集进度")


# ---------------------------------------------------------------- 平台回调
def on_acp_event(major_id: int, minor_id: int, data: str) -> None:
    """平台事件；GIL 已持有，只改内存标记，不做 IO。"""
    import ACP

    if major_id == ACP.EVENT_MAJOR_TRAIN_COMPLETE:
        _EVT["train"] = "complete"
    elif major_id == ACP.EVENT_MAJOR_TRAIN_TERMINATE:
        _EVT["train"] = "terminate"
    elif major_id == ACP.EVENT_MAJOR_EXPORT_MODEL_COMPLETE:
        _EVT["train"] = "complete"
    elif major_id == ACP.EVENT_MAJOR_INFER_DATASET_COMPLETE:
        _EVT["train"] = "complete"


def on_log(level: int, msg: str) -> None:
    """spdlog 线程，无 GIL：禁止访问任何 Python 对象。"""
    return


# ---------------------------------------------------------------- 工具
def _out(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _save(job_path: Path, job: dict) -> None:
    job["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    tmp = job_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(job, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(job_path)


_PROGRESS_ATTRS = ("训练进度", "推理进度", "建立数据集进度")
# 训练没有“训练进度”属性，只能靠这几项拼出可读进度
_TRAIN_DETAIL = ("当前训练轮数", "训练总轮数", "本轮迭代进度",
                 "训练剩余时间", "本次迭代误差")


def _progress(ACP, algo: str, kind: str):
    names = list(_PROGRESS_ATTRS)
    if kind == "train":
        names += [n for n in _TRAIN_DETAIL if n not in names]
    out = {}
    for name in names:
        try:
            val = ACP.getAttrVal("%s.%s" % (algo, name)).strip()
        except Exception:  # noqa: BLE001
            continue
        if val:
            out[name] = val
    return out or None


# ---------------------------------------------------------------- 动作模式
def _artifact() -> dict:
    """导出结束后核对产物（路径由 CLI 通过环境变量给出）。"""
    p = os.environ.get("MVPCLI_MODEL_PATH", "")
    if not p:
        return {"checked": False}
    path = Path(p)
    if not path.exists():
        return {"checked": True, "exists": False, "path": p}
    st = path.stat()
    return {"checked": True, "exists": True, "path": p,
            "size": st.st_size,
            "mtime": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(st.st_mtime))}


def _action_mode(ACP) -> bool:
    job_path = Path(os.environ["MVPCLI_JOB_FILE"])
    algo = os.environ["MVPCLI_ALGO"]
    project = os.environ.get("MVPCLI_PROJECT", "")
    timeout = float(os.environ.get("MVPCLI_TIMEOUT", "86400"))

    job = json.loads(job_path.read_text(encoding="utf-8"))
    kind = job.get("kind", "train")
    act = _ACTIONS.get(kind, _ACTIONS["train"])
    stop_file = job_path.with_suffix(".stop")
    if stop_file.exists():
        stop_file.unlink()

    def finish(state: str, error: str | None = None) -> None:
        job["state"] = state
        job["error"] = error
        job["finished_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        if os.environ.get("MVPCLI_RESTORE") == "1" and job.get("set_before"):
            for key, val in job["set_before"].items():
                try:
                    ACP.setAttrVal(key, val)
                except Exception:  # noqa: BLE001
                    pass
        _save(job_path, job)

    try:
        if project:
            ACP.loadProject(project)
        # 训练前覆盖参数（如 训练总轮数=1），并记录原值以便还原
        pairs = [x for x in os.environ.get("MVPCLI_SET", "").split(";") if "=" in x]
        if pairs:
            before = {}
            for pair in pairs:
                key, val = pair.split("=", 1)
                key = key.strip()
                if "." not in key:
                    key = "%s.%s" % (algo, key)
                try:
                    before[key] = ACP.getAttrVal(key)
                    ACP.setAttrVal(key, val.strip())
                except Exception as exc:  # noqa: BLE001
                    before[key] = "<err:%s>" % exc
            job["set_before"] = before
            _save(job_path, job)

        ok = ACP.setAttrVal("%s.%s" % (algo, act["trigger"]), "true")
        if ok is False:
            finish("failed", "触发失败：%s.%s" % (algo, act["trigger"]))
            return True
        job["state"] = "running"
        job["started_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        _save(job_path, job)

        deadline = time.time() + timeout
        while time.time() < deadline:
            time.sleep(2)
            prog = _progress(ACP, algo, kind)
            if prog:
                job["progress"] = prog
            if stop_file.exists() and act["abort"]:
                ACP.setAttrVal("%s.%s" % (algo, act["abort"]), "true")
                finish("aborted")
                return True
            if _EVT["train"] == "complete":
                if kind == "infer":
                    try:
                        # 预测结果挂在算法组件名下（getAnnotationInfo 同样如此）；
                        # 数据源组件的命名空间是空的，仅作兜底。
                        preds, used = {}, algo
                        for nm in (algo, ACP.getAttrVal("%s.数据源" % algo).strip()):
                            if not nm:
                                continue
                            pr = ACP.getPredictInfo(nm)
                            if pr and (any(pr.values()) or not preds):
                                preds, used = pr, nm
                            if any(preds.values()):
                                break
                        boxes = sum(len(v) for v in preds.values())
                        job["result"] = {
                            "dataset": used,
                            "images": len(preds),
                            "images_with_pred": sum(1 for v in preds.values() if v),
                            "boxes": boxes,
                        }
                        if not boxes:
                            job["result"]["hint"] = (
                                "预测为空：常见原因是 置信度阈值（当前 %s）把低分框全部滤掉"
                                % ACP.getAttrVal("%s.置信度阈值" % algo).strip())
                    except Exception as exc:  # noqa: BLE001
                        job["result"] = {"error": str(exc)}
                elif kind == "export":
                    job["result"] = _artifact()
                finish("done")
                return True
            if _EVT["train"] == "terminate":
                finish("aborted")
                return True
            _save(job_path, job)
        finish("failed", "timeout")
        return True
    except Exception as exc:  # noqa: BLE001
        finish("failed", "%s: %s" % (type(exc).__name__, exc))
        return True


# ---------------------------------------------------------------- 交互模式
def _dispatch(ACP, cmd: str, args: dict):
    if cmd == "ping":
        return {"version": getattr(ACP, "__version__", None)}
    if cmd == "project.load":
        ACP.loadProject(args.get("name", ""))
        return True
    if cmd == "project.save":
        name = args.get("name") or ACP.getAttrVal("组件管理器.当前工程名称").strip()
        ACP.saveProject(name)
        return True
    if cmd == "project.current":
        return ACP.getAttrVal("组件管理器.当前工程名称").strip()
    if cmd == "attr.get":
        return ACP.getAttrVal(args["name"])
    if cmd == "attr.options":
        return ACP.getAttrOptions(args["name"])
    if cmd == "attr.set":
        return bool(ACP.setAttrVal(args["name"], str(args["value"])))
    if cmd == "attr.find":
        out = {}
        for name in args.get("names") or []:
            try:
                out[name] = ACP.getAttrVal(name)
            except Exception as exc:  # noqa: BLE001
                out[name] = "<err:%s>" % exc
        return out
    if cmd == "project.setattr":
        ok = bool(ACP.setAttrVal(args["name"], str(args["value"])))
        if ok and args.get("save"):
            name = args.get("project") or ACP.getAttrVal("组件管理器.当前工程名称").strip()
            ACP.saveProject(name)
        return ok
    if cmd == "dataset.files":
        files = ACP.getDatasetFiles(args["component"])
        return {"count": len(files), "files": list(files)[:50]}
    if cmd == "dataset.pred":
        return {"predicts": {k: len(v) for k, v in
                             ACP.getPredictInfo(args["component"]).items()}}
    raise KeyError("unknown cmd: %s" % cmd)


def main() -> bool:
    import ACP

    if os.environ.get("MVPCLI_JOB_FILE"):
        return _action_mode(ACP)

    _out({"event": "ready"})
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        req_id = None
        try:
            req = json.loads(line)
            req_id = req.get("id")
            cmd = req.get("cmd", "")
            if cmd in ("quit", "exit"):
                break
            data = _dispatch(ACP, cmd, req.get("args") or {})
            _out({"id": req_id, "status": "ok", "data": data})
        except Exception as exc:  # noqa: BLE001
            _out({"id": req_id, "status": "error",
                  "code": type(exc).__name__, "message": str(exc),
                  "trace": traceback.format_exc(limit=3)})
    return True


if __name__ == "__main__":
    main()
