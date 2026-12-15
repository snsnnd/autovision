"""Observability-by-design: generate MVP/QApp monitoring profiles, UI bindings, and triage guides."""

from __future__ import annotations

import re
from typing import Any

from . import catalog
from .config import RuntimeConfig
from . import xml_store as xs

_CAPTURE_TYPES = (
    "虚拟相机设备",
    "TCP相机设备",
    "海康相机设备",
    "海康线阵相机设备",
    "通用相机组件",
    "大华相机设备",
    "Basler相机设备",
    "大华双目3D相机",
    "海康RGBD3D相机",
    "定时触发器",
)
_DETECTOR_TYPES = (
    "图像检测器",
    "并行图像检测器",
    "三维深度图像检测器",
    "带标定的图像检测器",
    "黑白格标定的图像检测器",
    "点阵标定的图像检测器",
    "经典标定的图像检测器",
)
_AGG_TYPES = ("检测结果综合",)
_OUTPUT_TYPES = (
    "C语言脚本组件",
    "PCP平台接口组件",
    "TCP服务器通讯组件",
    "TCP客户端通讯组件",
    "UDP通讯组件",
    "串口通讯组件",
    "OPC_DA客户端组件",
    "OPC_UA客户端组件",
    "三菱PLC接口组件",
    "数据保存组件",
)


def _stage_of(comp_type: str) -> str | None:
    if any(t in comp_type for t in _CAPTURE_TYPES) or "相机" in comp_type:
        return "capture"
    if any(t in comp_type for t in _DETECTOR_TYPES):
        return "process"
    if comp_type in _AGG_TYPES:
        return "aggregate"
    if comp_type in _OUTPUT_TYPES or "通讯" in comp_type or "接口" in comp_type:
        return "output"
    return None


def analyze_project_observability(cfg: RuntimeConfig, project: str) -> dict[str, Any]:
    """Build a 4-stage MVP/QApp monitoring plan and triage rulebook from project XML + tool UI schemas."""
    proj_path = cfg.resolve_project_file(project)
    text = xs.read_text(proj_path)
    comps = xs.top_component_map(text)
    mgr = comps.get("组件管理器", "")
    libs = xs.get_list(mgr, "已使用的库文件") if mgr else []
    instance_to_factory: dict[str, str] = {}
    for fname, fblk in comps.items():
        fown = xs.own_text(fblk)
        if "<创建的组件" in fown:
            for inst in xs.get_list(fown, "创建的组件"):
                instance_to_factory[inst] = fname

    stages: dict[str, list[dict[str, Any]]] = {
        "capture": [],
        "process": [],
        "aggregate": [],
        "output": [],
    }
    webapi_attrs: list[str] = ["组件管理器.当前工程名称", "组件管理器.工作状态"]
    output_display_lines: list[str] = []
    editable_param_lines: list[str] = []
    heartbeat_attr: str | None = None

    for name, blk in comps.items():
        if name == "组件管理器" or name.startswith("槽位连接线-"):
            continue
        own = xs.own_text(blk)
        if "<创建的组件" in own:
            continue
        m = xs.INST_RE.match(name)
        comp_type = instance_to_factory.get(name) or (m.group(1) if m else name)
        stage = _stage_of(comp_type)
        if stage is None:
            continue

        props = dict(xs.props_of(own))
        probe_attrs: list[str] = []

        if stage == "capture":
            if "图像文件夹路径" in props:
                editable_param_lines.append(f"{name}.图像文件夹路径")
            if "触发间隔" in props:
                editable_param_lines.append(f"{name}.触发间隔")
            if "定时间隔" in props or "定时间隔(ms)" in props:
                key = "定时间隔(ms)" if "定时间隔(ms)" in props else "定时间隔"
                editable_param_lines.append(f"{name}.{key}")
            probe_attrs.extend(["发送帧数", "是否启用"])
            if "相机" in comp_type:
                webapi_attrs.append(f"{name}.发送帧数")
            stages["capture"].append({"component": name, "type": comp_type, "probe_attrs": probe_attrs})

        elif stage == "process":
            tools = xs.get_list(own, "图像处理对象列表")
            tool_entries: list[dict[str, Any]] = []
            det_attrs = ["是否合格", "总处理时间"]
            webapi_attrs.append(f"{name}.是否合格")
            output_display_lines.append(f"{name}.是否合格={name}_合格")

            for tname in tools:
                tm = xs.INST_RE.match(tname)
                ttype = instance_to_factory.get(tname) or (tm.group(1) if tm else tname)
                t_blk = comps.get(tname, "")
                t_own = xs.own_text(t_blk)
                t_props = dict(xs.props_of(t_own))
                ui_outputs: list[str] = []
                try:
                    info = catalog.show_type(cfg, ttype)
                    ui_outputs = list((info.get("ui_schema") or {}).get("outputs") or [])
                except Exception:
                    pass
                for k in ("合格分数", "均值范围", "中心均值", "最小阈值", "最大阈值", "最小边缘强度", "边缘平滑强度"):
                    if k in t_props:
                        editable_param_lines.append(f"{tname}.{k}")
                chosen_outputs = ui_outputs[:4] if ui_outputs else ["检测结果", "处理时间(us)"]
                for out_attr in chosen_outputs:
                    webapi_attrs.append(f"{tname}.{out_attr}")
                    output_display_lines.append(f"{tname}.{out_attr}={tname}_{out_attr}")
                tool_entries.append({
                    "component": tname,
                    "type": ttype,
                    "probe_attrs": chosen_outputs,
                    "links": [
                        f"{k} <- {lm.group(1).strip()}"
                        for k, _ in xs.props_of(t_own)
                        if (lm := re.search(rf"<{re.escape(k)}\b[^>]*>[\s\S]*?<LinkAttr>([\s\S]*?)</LinkAttr>", t_own))
                    ],
                })
            stages["process"].append({
                "component": name,
                "type": comp_type,
                "probe_attrs": det_attrs,
                "tools": tool_entries,
            })

        elif stage == "aggregate":
            agg_attrs = ["检测总数", "不合格数"]
            heartbeat_attr = heartbeat_attr or f"{name}.检测总数"
            for a in agg_attrs:
                webapi_attrs.append(f"{name}.{a}")
            output_display_lines.append(f"{name}.检测总数=检测总数")
            output_display_lines.append(f"{name}.不合格数=不合格数")
            stages["aggregate"].append({
                "component": name,
                "type": comp_type,
                "probe_attrs": agg_attrs,
                "input_slot_count": props.get("输入槽位个数"),
            })

        elif stage == "output":
            child_names = [sn for sn, _ in xs.child_blocks(blk)]
            custom_attrs = [a for a in ("OK", "NG", "FrameToggle", "写入状态") if a in own]
            probe_attrs = custom_attrs or child_names[:4] or ["连接下位机"]
            for a in custom_attrs[:3]:
                webapi_attrs.append(f"{name}.{a}")
                output_display_lines.append(f"{name}.{a}={name}_{a}")
            stages["output"].append({"component": name, "type": comp_type, "probe_attrs": probe_attrs})

    if heartbeat_attr is None and stages["process"]:
        heartbeat_attr = f"{stages['process'][0]['component']}.是否合格"

    dedup_webapi = list(dict.fromkeys(webapi_attrs))
    dedup_display = list(dict.fromkeys(output_display_lines))
    dedup_editable = list(dict.fromkeys(editable_param_lines))

    monitor_profile = {
        "project": proj_path.stem,
        "interval_s": 5,
        "heartbeat_attr": heartbeat_attr,
        "expect": {
            "process": ["MVPlatform", "MVP_QApp"],
            "data_silence_s": 60,
            "ng_rate_max": 0.3,
            "ng_values": ["false", "NG", "0"],
            "ng_regex": "",
            "log_patterns": ["错误", "异常", "超时", "不能找到", "失败", "拒绝", "写数据出错"],
            "rss_mb_max": 3000,
            "webapi": "WebApi" in libs or "WebApi服务" in text,
            "webapi_attrs": dedup_webapi[:24],
        },
        "telemetry": {
            "public_probe_url": "https://www.baidu.com",
            "enabled_when_online": True,
            "server_url": "",
        },
        "stage_probes": stages,
    }

    triage_rules = [
        {
            "stage": "capture",
            "symptom": "心跳/检测总数长期不变（data_silence_s 超时）或无图像刷新",
            "check_targets": [x["component"] for x in stages["capture"]],
            "next_action": "检查虚拟相机目录/物理相机触发模式、定时间隔与相机发送槽路由。",
        },
        {
            "stage": "process",
            "symptom": "检测总数在涨但 NG 率突增、定位分数偏低或测量异常",
            "check_targets": [x["component"] for x in stages["process"]],
            "next_action": "依次查看定位工具匹配分数/位置参考 LinkAttr、ROI 区域与上下游阈值参数。",
        },
        {
            "stage": "aggregate",
            "symptom": "上游检测器有输出但综合组件不触发输出",
            "check_targets": [x["component"] for x in stages["aggregate"]],
            "next_action": "检查 检测结果综合 的 输入槽位个数、等待所有输入 与 最大时间间隔。",
        },
        {
            "stage": "output",
            "symptom": "视觉判定正常但下位机/PLC/外部设备无响应",
            "check_targets": [x["component"] for x in stages["output"]],
            "next_action": "核对串口/COM 口配对、PCP/PLC IOAddress 与 C 脚本发送计数，并查 logs --errors。",
        },
    ]

    return {
        "project": proj_path.stem,
        "libraries": libs,
        "monitor_profile": monitor_profile,
        "qapp_bindings": {
            "output_display_lines": dedup_display,
            "editable_param_lines": dedup_editable,
        },
        "triage_rules": triage_rules,
    }
