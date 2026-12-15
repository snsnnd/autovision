"""Minimal pure-Python MVP XML block builders for built-in scaffold components.

These builders productize a hand-authored minimal camera project that runs on a
clean runtime without any donor ``Project`` template:

    通用相机组件-<n> (图像发送槽) -> 图像检测器-<m> (图像接收槽) -> 斑点分析工具-<k>

The blocks are intentionally plain strings generated with :mod:`xml_store`
helpers (``set_list`` / ``line_node`` / ``xml_escape_text``) so callers can feed
them to ``ProjectDocument.add_component(from_text=...)`` or
``ProjectDocument.set_route(line_factory_from=...)``.  Callers are responsible
for allocating globally unique instance numbers via ``xml_store.next_free_id``;
the placeholder numbers used by :func:`template_text` are never written to a
project as-is.

Compatibility note: the camera block uses the exact shape verified end-to-end on
a Dahua A5501MG20.  ``参数描述文件`` is only a filename; ``cam para-check``
probes the mapped NodeName list before deployment.
"""

from __future__ import annotations

from . import xml_store as xs
from .errors import UsageError

CAMERA_TYPE = "通用相机组件"
DETECTOR_TYPE = "图像检测器"
BLOB_TYPE = "斑点分析工具"
LINE_TYPE = "槽位连接线"
WEBAPI_TYPE = "WebApi服务"

# ``WebApi`` must be listed in 组件管理器.已使用的库文件 so a clean runtime loads
# WebApi.dll when the project opens.
WEBAPI_LIBS: tuple[str, ...] = ("BasePackage", "PowerCV", "WebApi")

# ``generic`` intentionally leaves 参数描述文件 empty so a field engineer can
# point the component at a minimal, camera-specific mapping later.
CAMERA_PARA_FILES: dict[str, str] = {
    "hik": "HikPara.xml",
    "dahua": "DahuaPara.xml",
    "generic": "",
}

# ``comp add --blank`` only supports blocks with a self-contained factory +
# instance pair.  槽位连接线 needs a concrete send/receive endpoint, so it is
# built by ``set_route`` rather than by ``comp add``.
SUPPORTED_COMP_TYPES: tuple[str, ...] = (CAMERA_TYPE, DETECTOR_TYPE, BLOB_TYPE)

_CAMERA_RECT = "(40,40),(160,160)"
_DETECTOR_RECT = "(320,120),(480,240)"
_BLOB_RECT = "(2,220),(2041,1051)"

_BLOB_DEFAULTS: tuple[tuple[str, str], ...] = (
    ("区域形状", "矩形"),
    ("是否启用", "true"),
    ("图像源", "灰度平面"),
    ("引用区域组合", ""),
    ("位置参考", "(0,0),0"),
    ("并行处理等级", "0"),
    ("检测错误屏蔽", "false"),
    ("输出图像", "二值化图像"),
    ("作为全局定位器", "false"),
    ("二值化方式", "手动二值化"),
    ("图像反相", "false"),
    ("邻域大小", "16"),
    ("邻域大小H", "16"),
    ("二值化阈值系数", "15"),
    ("彩色格式", "RGB格式"),
    ("二值化下限值", "80;"),
    ("二值化上限值", "255;"),
    ("二值化阈值范围", "30"),
    ("饱和度阈值范围", "10"),
    ("亮度阈值范围", "30"),
    ("孔洞填充", "true"),
    ("二值化选区取反", "false"),
    ("操作类型1", "腐蚀操作"),
    ("结构元素类型1", "圆形"),
    ("结构元素尺寸1_1", "10"),
    ("结构元素尺寸1_2", "3.5"),
    ("操作类型2", "膨胀操作"),
    ("结构元素类型2", "圆形"),
    ("结构元素尺寸2_1", "5"),
    ("结构元素尺寸2_2", "3.5"),
    ("边缘排除宽度", "0;0;0;0;"),
    ("筛选类型1", "面积"),
    ("筛选最小值1_1", "100"),
    ("筛选最大值1_2", "9999"),
    ("筛选类型2", "无"),
    ("筛选最小值2_1", "0"),
    ("筛选最大值2_2", "9999"),
    ("筛选类型3", "无"),
    ("筛选最小值3_1", "0"),
    ("筛选最大值3_2", "9999"),
    ("筛选类型4", "无"),
    ("筛选最小值4_1", "0"),
    ("筛选最大值4_2", "9999"),
    ("输出特征值类型1", "面积"),
    ("输出特征值类型2", "无"),
    ("输出特征值类型3", "无"),
    ("输出特征值类型4", "无"),
    ("最小斑点个数", "1"),
    ("最大斑点个数", "10"),
    ("画笔尺寸", "2"),
    ("十字标志大小", "20"),
    ("斑点融合灰度值", "0"),
)


def _prop(tag: str, value: str, nl: str) -> str:
    """Build one MVP ``<tag type="1"><Val>...`` property node."""
    escaped = xs.xml_escape_text(str(value))
    return f'<{tag} type="1">{nl}<Val>{escaped}</Val>{nl}<UILevel>0</UILevel>{nl}</{tag}>{nl}'


def _manager_block(libraries: tuple[str, ...], nl: str) -> str:
    """Minimal 组件管理器 donor block; ``add_component`` only reads its library list."""
    block = (
        f'<Component name="组件管理器" type="2">{nl}'
        + _prop("已使用的库文件", "", nl)
        + f"</Component>{nl}"
    )
    return xs.set_list(block, "已使用的库文件", list(libraries))


def _factory(comp_type: str, instance_name: str, nl: str) -> str:
    block = (
        f'<Component name="{comp_type}" type="2">{nl}'
        + _prop("用户注释", "未描述", nl)
        + _prop("区域位置", "(0,0),(0,0)", nl)
        + f'<创建的组件 type="1">{nl}<Val></Val>{nl}<UILevel>0</UILevel>{nl}</创建的组件>{nl}'
        + f"</Component>{nl}"
    )
    return xs.set_list(block, "创建的组件", [instance_name] if instance_name else [])


def camera_instance(
    name: str,
    *,
    device: str = "",
    para_file: str = "",
    connect: bool = False,
    rect: str = _CAMERA_RECT,
    nl: str = "\r\n",
) -> str:
    """Camera instance with the verified 图像发送槽 / 软触发接收槽 children."""
    send_slot = (
        f'<Component name="图像发送槽" type="2">{nl}'
        + _prop("接收槽位列表", "", nl)
        + f"</Component>{nl}"
    )
    send_slot = xs.set_list(send_slot, "接收槽位列表", [])
    trigger_slot = f'<Component name="软触发接收槽" type="2"></Component>{nl}'
    body = (
        _prop("用户注释", "未描述", nl)
        + _prop("区域位置", rect, nl)
        + _prop("选择相机设备", device, nl)
        + _prop("参数描述文件", para_file, nl)
        + _prop("连接相机", "true" if connect else "false", nl)
    )
    return f'<Component name="{name}" type="2">{nl}{body}{send_slot}{trigger_slot}</Component>{nl}'


def camera_component_text(
    *,
    instance_name: str = f"{CAMERA_TYPE}-1",
    device: str = "",
    para_file: str = "",
    connect: bool = False,
    rect: str = _CAMERA_RECT,
    nl: str = "\r\n",
) -> str:
    """Factory + instance pair suitable for ``add_component(from_text=...)``."""
    return _manager_block(("BasePackage", "PowerCV", "HKDriver", "DHDriver"), nl) + _factory(
        CAMERA_TYPE, instance_name, nl
    ) + camera_instance(
        instance_name, device=device, para_file=para_file, connect=connect, rect=rect, nl=nl
    )


def detector_instance(
    name: str,
    *,
    tools: tuple[str, ...] | list[str] = (),
    rect: str = _DETECTOR_RECT,
    image_width: int = 640,
    image_height: int = 480,
    nl: str = "\r\n",
) -> str:
    """Image detector instance with 图像接收槽 / 检测结果发送槽 children."""
    own = (
        _prop("用户注释", "未描述", nl)
        + _prop("区域位置", rect, nl)
        + _prop("自定义属性", "", nl)
        + f'<图像处理对象列表 type="1">{nl}<Val></Val>{nl}<UILevel>0</UILevel>{nl}</图像处理对象列表>{nl}'
        + _prop("上送图像限速", "5", nl)
        + _prop("启用检测", "true", nl)
        + _prop("启用并行处理", "false", nl)
        + _prop("并行最大线程数", "4", nl)
        + _prop("图像自动保存策略", "不保存", nl)
        + _prop("文件名附加信息", "", nl)
        + _prop("输出图像", "初始图像", nl)
        + _prop("启用标定坐标系", "false", nl)
        + _prop("工作平面高度补偿(mm)", "0", nl)
        + _prop("启用坐标转换", "false", nl)
        + _prop("坐标转换算法", "相似变换", nl)
        + _prop("映射点对列表", "", nl)
        + _prop("角度正方向", "X正向转到Y正向", nl)
        + _prop("禁用平面角度转换", "false", nl)
        + _prop("角度补偿", "0", nl)
        + _prop("角度比例系数", "1", nl)
        + _prop("目标点求逆", "0;0;", nl)
        + _prop("选择结果显示图像工具", "", nl)
        + f'<结果图像显示工具列表 type="1">{nl}<Val></Val>{nl}<UILevel>0</UILevel>{nl}</结果图像显示工具列表>{nl}'
        + _prop("像元尺寸(微米)", "7.4", nl)
        + _prop("镜头焦距(毫米)", "8", nl)
        + _prop("单像素长度", "1", nl)
        + _prop("坐标原点X", "0", nl)
        + _prop("坐标原点Y", "0", nl)
        + _prop("X轴反向", "false", nl)
        + _prop("Y轴反向", "false", nl)
    )
    own = xs.set_list(own, "图像处理对象列表", list(tools))
    own = xs.set_list(own, "结果图像显示工具列表", [])

    def _slot(slot_name: str, props: list[tuple[str, str]], *, with_receivers: bool = False) -> str:
        body = _prop("用户注释", "未描述", nl) + _prop("区域位置", "(0,0),(0,0)", nl)
        if with_receivers:
            body += _prop("接收槽位列表", "", nl)
        else:
            body += _prop("多线程模式", "false", nl) + _prop("接收FIFO深度", "2", nl)
        body += "".join(_prop(k, v, nl) for k, v in props)
        slot = f'<Component name="{slot_name}" type="2">{nl}{body}</Component>{nl}'
        if with_receivers:
            slot = xs.set_list(slot, "接收槽位列表", [])
        return slot

    image_props = [
        ("图像宽度", str(image_width)),
        ("图像高度", str(image_height)),
        ("像素存储格式", "8位黑白图像"),
    ]
    slots = _slot("图像接收槽", image_props) + _slot("检测结果发送槽", image_props, with_receivers=True)
    return f'<Component name="{name}" type="2">{nl}{own}{slots}</Component>{nl}'


def detector_component_text(
    *,
    instance_name: str = f"{DETECTOR_TYPE}-1",
    tools: tuple[str, ...] | list[str] = (),
    rect: str = _DETECTOR_RECT,
    nl: str = "\r\n",
) -> str:
    return _manager_block(("BasePackage", "PowerCV"), nl) + _factory(
        DETECTOR_TYPE, instance_name, nl
    ) + detector_instance(instance_name, tools=tools, rect=rect, nl=nl)


def blob_tool_instance(
    name: str,
    *,
    rect: str = _BLOB_RECT,
    nl: str = "\r\n",
) -> str:
    body = _prop("用户注释", "未描述", nl) + _prop("区域位置", rect, nl)
    body += "".join(_prop(tag, value, nl) for tag, value in _BLOB_DEFAULTS)
    return f'<Component name="{name}" type="2">{nl}{body}</Component>{nl}'


def blob_tool_text(
    *,
    instance_name: str = f"{BLOB_TYPE}-1",
    rect: str = _BLOB_RECT,
    nl: str = "\r\n",
) -> str:
    return _manager_block(("BasePackage", "PowerCV"), nl) + _factory(
        BLOB_TYPE, instance_name, nl
    ) + blob_tool_instance(instance_name, rect=rect, nl=nl)


def line_factory_text(*, instance_name: str = "", nl: str = "\r\n") -> str:
    """Factory-only text consumed by ``ProjectDocument.set_route(line_factory_from=...)``."""
    return _factory(LINE_TYPE, instance_name, nl)


def line_instance_text(
    name: str,
    *,
    source: str,
    target: str,
    slot_type: str = "1",
    points: str,
    nl: str = "\r\n",
) -> str:
    return xs.line_node(name, source, target, slot_type, points, nl=nl)


def webapi_factory_text(*, instance_name: str = f"{WEBAPI_TYPE}-1", nl: str = "\r\n") -> str:
    """Factory block for ``WebApi服务`` with the verified Chinese property names."""
    body = (
        _prop("用户注释", "MVP的WebApi接口", nl)
        + _prop("区域位置", "(0,0),(0,0)", nl)
        + f'<创建的组件 type="1">{nl}<Val></Val>{nl}<UILevel>0</UILevel>{nl}</创建的组件>{nl}'
    )
    block = f'<Component name="{WEBAPI_TYPE}" type="2">{nl}{body}</Component>{nl}'
    return xs.set_list(block, "创建的组件", [instance_name] if instance_name else [])


def webapi_instance(
    name: str,
    *,
    port: int = 8090,
    data_dir: str = "log/",
    start_service: bool = True,
    nl: str = "\r\n",
) -> str:
    """``WebApi服务`` instance serving HTTP on ``port``; starts with the project."""
    body = (
        _prop("用户注释", "API探针：MVP WebApi HTTP服务", nl)
        + _prop("区域位置", "(0,0),(0,0)", nl)
        + _prop("服务端口号", str(int(port)), nl)
        + _prop("数据文件目录", data_dir, nl)
        + _prop("启动服务", "true" if start_service else "false", nl)
        + _prop("WS回环测试", "false", nl)
        + _prop("输出调试信息", "false", nl)
        + _prop("ws收发源于本地属性", "false", nl)
        + f'<ws接收字符串 type="1">{nl}<Val/>{nl}<UILevel>0</UILevel>{nl}</ws接收字符串>{nl}'
        + _prop("ws发送字符串", "test-测试", nl)
    )
    return f'<Component name="{name}" type="2">{nl}{body}</Component>{nl}'


def webapi_template_text(port: int = 8090) -> str:
    """Return a self-contained minimal project with one ``WebApi服务`` instance.

    This is the fallback used when a clean minimal runtime has no donor project
    XML (``<bin_dir>/Project`` empty).  The text includes a ``组件管理器``
    skeleton, the factory, and one instance with ``启动服务=true`` so it can be
    fed to ``ProjectDocument.ensure_webapi(..., port=...)``.
    """
    nl = "\r\n"
    body = (
        _manager_block(WEBAPI_LIBS, nl)
        + webapi_factory_text(nl=nl)
        + webapi_instance(f"{WEBAPI_TYPE}-1", port=port, nl=nl)
    )
    return _checked(xs.recalc_verify_len(f'<VerifyFileLen>{"0" * 16}</VerifyFileLen>{nl}{body}'))



def _checked(text: str) -> str:
    """Fail fast when a builder emits malformed top-level component blocks."""
    xs.top_component_map(text)
    return text


def template_text(
    comp_type: str,
    *,
    camera_device: str = "",
    camera_para_file: str = "",
    camera_connect: bool = False,
    detector_tools: tuple[str, ...] | list[str] = (),
    nl: str = "\r\n",
) -> str:
    """Return a factory + placeholder-instance pair for ``comp add --blank``.

    Placeholder numbers (``-1``) are only used to satisfy
    ``ProjectDocument.add_component`` source parsing; the actual instance number
    is allocated from the destination project via ``next_free_id``.
    """
    if comp_type == CAMERA_TYPE:
        return _checked(camera_component_text(
            device=camera_device,
            para_file=camera_para_file,
            connect=camera_connect,
            nl=nl,
        ))
    if comp_type == DETECTOR_TYPE:
        return _checked(detector_component_text(tools=detector_tools, nl=nl))
    if comp_type == BLOB_TYPE:
        return _checked(blob_tool_text(nl=nl))
    supported = "、".join(SUPPORTED_COMP_TYPES)
    raise UsageError(
        f"内置最小模板不支持组件类型: {comp_type}（支持: {supported}）；"
        "其他类型请指定 --from-project 供体工程"
    )
