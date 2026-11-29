from __future__ import annotations

import contextlib
import hashlib
import io
import json
import math
import re
import time
from pathlib import Path

from . import attrops, frameops, paths, projectops, resourceops


IMAGE_EXTENSIONS = {".bmp", ".jpg", ".jpeg", ".png"}


def _number(value):
    if isinstance(value, bool):
        raise ValueError("布尔值不能当作数字")
    number = float(str(value).removesuffix(";"))
    if not math.isfinite(number):
        raise ValueError("数值必须有限")
    return number


def _load_plan(file: Path, project: str) -> dict:
    plan = json.loads(file.read_text(encoding="utf-8-sig"))
    if not isinstance(plan, dict) or plan.get("version") != 1 or plan.get("project") != project:
        raise ValueError("验收计划需要 version=1 且 project 与目标工程名一致")
    for field in ("camera", "detector", "summary"):
        if not isinstance(plan.get(field), str) or not plan[field] or any(c in plan[field] for c in ".:;\\/"):
            raise ValueError("计划缺少有效实例名: " + field)
    samples = plan.get("samples")
    if not isinstance(samples, list) or not samples:
        raise ValueError("samples 必须是非空数组")
    seen = set()
    for sample in samples:
        if not isinstance(sample, dict) or not isinstance(sample.get("file"), str):
            raise ValueError("每个样本需要 file")
        image = Path(sample["file"])
        image = (file.parent / image).resolve() if not image.is_absolute() else image.resolve()
        if image in seen or image.suffix.lower() not in IMAGE_EXTENSIONS:
            raise ValueError("重复或不支持的样本路径: " + str(image))
        seen.add(image)
        if not isinstance(sample.get("expected"), bool):
            raise ValueError("每个样本需要布尔 expected")
        digest = sample.get("sha256")
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", digest):
            raise ValueError("每个样本需要 sha256")
        if hashlib.sha256(image.read_bytes()).hexdigest() != digest.lower():
            raise ValueError("验收图片指纹发生变化: " + str(image))
        sample["file"] = str(image)
        expect = sample.get("expect", {})
        if not isinstance(expect, dict):
            raise ValueError("expect 必须是 属性地址:期望值 的对象")
        for key, value in expect.items():
            if not isinstance(key, str) or key.count(".") != 1 or any(not x for x in key.split(".")):
                raise ValueError("无效的期望属性地址: " + str(key))
            if isinstance(value, dict):
                if set(value) != {"value", "tolerance"} or _number(value["tolerance"]) < 0:
                    raise ValueError("数值期望格式为 {value:数字, tolerance:非负数字}")
                _number(value["value"])
            elif not isinstance(value, (str, bool, int, float)):
                raise ValueError("期望值只支持字符串、布尔值或有限数字")
            elif isinstance(value, (int, float)) and not isinstance(value, bool):
                _number(value)
    return plan


def _read(base: str, keys: list[str]) -> dict:
    _, data, _ = attrops._post(base + "get-attributes", {"attrNames": keys}, 3.0)
    vals = data.get("attrVals") if isinstance(data, dict) else None
    if not isinstance(vals, list) or len(vals) != len(keys) or any(not isinstance(v, str) for v in vals):
        raise ValueError("在线属性返回不完整: %r" % data)
    return dict(zip(keys, vals))


def _set(base: str, pair: str, evidence: dict):
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        rc = attrops.set_attrs(base, [pair])
    evidence["actions"].append({"pair": pair, "response": output.getvalue().strip()})
    if rc:
        raise ValueError("属性写入未确认: " + pair)
    key, value = pair.split("=", 1)
    if not attrops._same_value(value, _read(base, [key])[key]):
        raise ValueError("属性写入后状态不一致: " + pair)


def _check_chain(target: Path, plan: dict):
    blocks = dict(projectops.mvp.components(projectops.read_text(target)))
    for field, factory in (("camera", "虚拟相机设备"), ("detector", "图像检测器"), ("summary", "检测结果综合")):
        members = projectops._items(projectops.mvp.get_prop(
            projectops._own_text(blocks.get(factory, "")), "创建的组件"))
        if plan[field] not in members:
            raise ValueError("验收实例不属于指定类型: %s (%s)" % (plan[field], factory))
    edges = [(plan["camera"], "图像发送槽", plan["detector"] + ":图像接收槽"),
             (plan["detector"], "检测结果发送槽", plan["summary"] + ":检测结果接收槽位0")]
    for component, slot, endpoint in edges:
        children = dict(projectops.child_blocks(blocks[component]))
        receivers = projectops._items(projectops.mvp.get_prop(children.get(slot, ""), "接收槽位列表"))
        if endpoint not in receivers:
            raise ValueError("验收所选实例没有指定主链路由: %s:%s -> %s" % (component, slot, endpoint))


def _matches(got: str, expected) -> bool:
    if isinstance(expected, dict):
        return abs(_number(got) - _number(expected["value"])) <= _number(expected["tolerance"])
    if isinstance(expected, bool):
        return got.lower() == str(expected).lower()
    if isinstance(expected, (int, float)):
        return _number(got) == _number(expected)
    return got == expected


def run(project: str, plan_file: str, url: str | None = None, apply: bool = False,
        timeout: float = 15.0, out: str | None = None, as_json: bool = False) -> int:
    evidence = {"project": project, "mode": "run" if apply else "preview", "passed": None,
                "records": [], "actions": [], "limitations": [
                    "仅支持不循环、内部定时触发的单虚拟相机→检测器→单输入结果综合链路",
                    "计数前后夹读和样本文件核对不是宿主提供的原子帧快照；不验证GUI锚点或外设"]}
    report = None
    rc = 0
    try:
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("timeout 必须是有限正数")
        target = paths.project_file(project)
        plan_path = Path(plan_file).resolve()
        plan_bytes = plan_path.read_bytes()
        plan = _load_plan(plan_path, target.stem)
        evidence.update(project=target.stem, plan_sha256=hashlib.sha256(plan_bytes).hexdigest(),
                        project_sha256=hashlib.sha256(target.read_bytes()).hexdigest(),
                        sample_count=len(plan["samples"]))
        ok, messages = projectops.validate_file(target, strict=True)
        evidence["static_checks"] = messages
        if not ok:
            raise ValueError("目标工程严格静态校验失败")
        _check_chain(target, plan)
        resources = resourceops.collect(str(target))
        evidence["resources"] = resources
        if not resources["ok"]:
            raise ValueError("目标工程存在缺失的必需资源")
        if not apply:
            evidence["message"] = "计划/图片指纹和工程静态校验通过；未连接宿主或改变启停，使用 --apply 实测"
        else:
            report = Path(out).resolve() if out else target.with_suffix("") / "output" / (
                "acceptance_%s_%d.json" % (time.strftime("%Y%m%d_%H%M%S"), time.time_ns()))
            if report.exists():
                raise ValueError("证据文件已存在，拒绝覆盖: " + str(report))
            report.parent.mkdir(parents=True, exist_ok=True)
            # Reserve evidence storage before touching acquisition switches.
            with report.open("x", encoding="utf-8") as stream:
                json.dump(dict(evidence, passed=False, error="验收尚未完成"), stream, ensure_ascii=False)
            evidence["report"] = str(report)
            base = attrops._need_url(url)
            _verify(base, target, plan, timeout, evidence)
    except (OSError, ValueError, TypeError, KeyError, SystemExit, AssertionError) as exc:
        evidence["passed"] = False
        evidence["error"] = str(exc)
        rc = 4 if apply else 1
    finally:
        if report is not None and evidence.get("report"):
            from . import fsutil
            try:
                fsutil.write_text(report, json.dumps(evidence, ensure_ascii=False, indent=2))
            except OSError as exc:
                evidence["passed"] = False
                evidence["report_error"] = str(exc)
                rc = 5
    if as_json:
        print(json.dumps(evidence, ensure_ascii=False, indent=2))
    else:
        print(evidence.get("message") or ("逐图验收通过" if evidence["passed"] else "逐图验收失败: " + evidence.get("error", "未知")))
        for row in evidence["records"]:
            print("  %s: 期望%s，%s" % (Path(row["file"]).name,
                  "OK" if row["expected"] else "NG", "通过" if row["passed"] else "未通过"))
        if evidence.get("report"):
            print("证据: " + evidence["report"])
    return rc


def _verify(base: str, target: Path, plan: dict, timeout: float, evidence: dict):
    camera, detector, summary = (plan[k] for k in ("camera", "detector", "summary"))
    identity, state = "组件管理器.当前工程名称", "组件管理器.工作状态"
    switch, sent = camera + ".启停开关", camera + ".发送帧数"
    total, ng = summary + ".检测总数", summary + ".不合格数"
    current, passed, result = camera + ".当前文件", detector + ".是否合格", summary + ".当前结果"

    def same_project():
        if _read(base, [identity])[identity].casefold() != target.name.casefold():
            raise ValueError("WebApi 当前工程不是目标，未改变其启停状态")

    same_project()
    settings_keys = [identity, state, "组件管理器.启停开关", switch, sent, camera + ".是否循环发送",
                     camera + ".触发模式", camera + ".定时间隔(ms)", camera + ".图片数量",
                     camera + ".图像文件夹路径", summary + ".输入槽位个数"]
    check_keys = list(dict.fromkeys([total, ng, current, passed, result] + [
        key for sample in plan["samples"] for key in sample.get("expect", {})]))
    grouped = {}
    for key in settings_keys + check_keys:
        comp, attr = key.split(".", 1)
        grouped.setdefault(comp, set()).add(attr)
    for comp, required in grouped.items():
        meta = attrops.attr_meta(base, comp)
        missing = required - meta.keys()
        if missing:
            raise ValueError("在线组件 %s 缺少属性: %s" % (comp, ", ".join(sorted(missing))))
    settings = _read(base, settings_keys)
    if (settings[switch] != "false" or settings[camera + ".是否循环发送"] != "false"
            or settings[camera + ".触发模式"] != "内部定时触发"
            or _number(settings[camera + ".定时间隔(ms)"]) < 500
            or int(settings[camera + ".图片数量"]) != len(plan["samples"])
            or int(settings[summary + ".输入槽位个数"]) != 1
            or int(settings[sent]) != 0):
        raise ValueError("需要单输入综合、不循环、内部定时>=500ms、图片数一致且尚未送图；请关闭重开验收工程")
    folder = Path(settings[camera + ".图像文件夹路径"])
    if not folder.is_absolute():
        folder = paths.BIN / folder
    folder = folder.resolve()
    images = {p.resolve() for p in folder.iterdir() if p.is_file() and p.suffix.lower() in IMAGE_EXTENSIONS}
    if images != {Path(s["file"]) for s in plan["samples"]}:
        raise ValueError("相机目录文件集合与验收样本不一致")
    same_project()
    _set(base, "组件管理器.启停开关=true", evidence)
    deadline = time.monotonic() + timeout
    while _read(base, [state])[state] != "正在运行":
        if time.monotonic() >= deadline:
            raise ValueError("等待工程进入运行态超时")
        time.sleep(0.05)
    baseline = _read(base, [total, ng])
    count, bad = int(baseline[total]), int(baseline[ng])
    evidence["baseline"] = baseline
    try:
        same_project()
        _set(base, switch + "=true", evidence)
        for sample in plan["samples"]:
            while time.monotonic() < deadline:
                same_project()
                snapshot = _read(base, check_keys)
                observed = int(snapshot[total])
                if observed == count:
                    time.sleep(0.05)
                    continue
                row = {"file": sample["file"], "expected": sample["expected"],
                       "passed": False, "values": snapshot}
                evidence["records"].append(row)
                if observed != count + 1:
                    raise ValueError("计数跳帧，无法逐图证明")
                stable = _read(base, [total])
                if stable[total] != snapshot[total]:
                    raise ValueError("读取期间结果变化，拒绝跨帧证据")
                if Path(snapshot[current]).resolve() != Path(sample["file"]):
                    raise ValueError("样本次序不符")
                bad += int(not sample["expected"])
                if (snapshot[passed] != str(sample["expected"]).lower()
                        or snapshot[result] != ("合格" if sample["expected"] else "不合格")
                        or int(snapshot[ng]) != bad):
                    raise ValueError("检测结果或综合计数不符")
                for key, expected in sample.get("expect", {}).items():
                    if not _matches(snapshot[key], expected):
                        raise ValueError("%s 期望%r，实际%r" % (key, expected, snapshot[key]))
                row["frame_identity"] = frameops.derive_frame_identity(
                    component=summary,
                    counter_attributes=["检测总数"],
                    before={total: str(count)},
                    after_wait={total: snapshot[total]},
                    after_image=stable,
                    image={
                        "attribute": current,
                        "role": "input_sample",
                        "width": None,
                        "height": None,
                        "sha256": sample["sha256"].lower(),
                    },
                    wait=0.0,
                    fresh=True,
                )
                row["frame_identity"]["basis"]["sample_file"] = sample["file"]
                row["frame_identity"]["basis"]["sample_sha256"] = sample["sha256"].lower()
                row["frame_identity"]["basis"]["image_role"] = "input_sample"
                row["passed"] = True
                count = observed
                break
            else:
                raise ValueError("等待新检测结果超时，已完成%d张" % len(evidence["records"]))
    finally:
        try:
            same_project()
            _set(base, switch + "=false", evidence)
        except (SystemExit, ValueError, OSError) as exc:
            evidence["cleanup_error"] = str(exc)
            raise
    final = _read(base, [total, ng, sent])
    if int(final[total]) != count or int(final[ng]) != bad or int(final[sent]) != len(plan["samples"]):
        raise ValueError("停采集后计数不一致或出现额外帧")
    if hashlib.sha256(target.read_bytes()).hexdigest() != evidence["project_sha256"]:
        raise ValueError("验收期间磁盘工程发生变化")
    for sample in plan["samples"]:
        if hashlib.sha256(Path(sample["file"]).read_bytes()).hexdigest() != sample["sha256"].lower():
            raise ValueError("验收期间样本文件发生变化: " + sample["file"])
    evidence["final"] = final
    evidence["passed"] = True
