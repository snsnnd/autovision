"""Parser registration for field commands (split from cli.build_parser)."""

from __future__ import annotations

import argparse

from . import CommandContext


def register(sub: argparse._SubParsersAction, common: argparse.ArgumentParser, ctx: CommandContext) -> None:
    doc_dom = ctx.domain("doc")
    cam_dom = ctx.domain("cam")
    comm_dom = ctx.domain("comm")
    buf_dom = ctx.domain("buffer")

    # doc (Level-3 CHM help & bin_dir/文档 on-demand retrieval)
    doc_p = sub.add_parser("doc", parents=[common], help="Level-3 本地帮助手册（CHM/自建文档）按需检索与单页清洗读取")
    doc_sub = doc_p.add_subparsers(dest="action", required=True)
    p = doc_sub.add_parser("search", parents=[common], help="按关键词搜索 CHM 目录与本地开发文档")
    p.add_argument("query")
    p.add_argument("--source", choices=["all", "chm", "user"], default="all")
    p.add_argument("--limit", type=int, default=15)
    p.set_defaults(op="doc.search", handler=lambda a: doc_dom.doc_search(
        ctx.cfg(a), a.query, source=a.source, limit=a.limit
    ))

    p = doc_sub.add_parser("show", parents=[common], help="按标题/组件名读取清洗后的帮助文档（自动聚合 CHM 目录子页并支持分页）")
    p.add_argument("target")
    p.add_argument("--source", choices=["all", "chm", "user"], default="all")
    p.add_argument("--attr", help="仅过滤包含指定属性/关键词的行")
    p.add_argument("--max-chars", type=int, default=4000, help="最大返回字符数（0 表示不截断，默认 4000）")
    p.add_argument("--offset", type=int, default=0, help="分页起始字符偏移（默认 0）")
    p.add_argument("--head", type=int, default=0, help="仅读取前 N 行（与 script read --head 一致）")
    p.add_argument("--tail", type=int, default=0, help="仅读取最后 N 行（与 script read --tail 一致）")
    p.add_argument("--full", action="store_true", help="完整返回不截断（等价 --max-chars 0）")
    p.set_defaults(op="doc.show", handler=lambda a: doc_dom.doc_show(
        ctx.cfg(a), a.target, source=a.source, attr=a.attr,
        max_chars=a.max_chars, offset=a.offset, head=a.head, tail=a.tail, full=a.full
    ))
    # cam (Windows NIC static IP + Hikvision MVS GigE scan/preview/ip/rename + optional XML bind)
    cam_p = sub.add_parser("cam", parents=[common], help="工控机网卡 IP 与海康 MVS GigE 相机识别、配静态 IP、重命名及绑定")
    cam_sub = cam_p.add_subparsers(dest="action", required=True)
    p = cam_sub.add_parser("nic-list", parents=[common], help="列出本机 IPv4 网卡及网段信息")
    p.set_defaults(op="cam.nic_list", handler=lambda a: cam_dom.nic_list(ctx.cfg(a)))

    p = cam_sub.add_parser("nic-set", parents=[common], help="设置工控机指定网卡静态 IPv4（默认预览，--apply 执行并按需提权）")
    p.add_argument("interface", help="网卡名（如 以太网）")
    p.add_argument("ip", help="目标静态 IPv4")
    p.add_argument("--mask", default="255.255.255.0")
    p.add_argument("--prefix", type=int)
    p.add_argument("--gateway")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="cam.nic_set", handler=lambda a: cam_dom.nic_set(
        ctx.cfg(a), a.interface, a.ip, mask=a.mask, prefix=a.prefix, gateway=a.gateway, apply=a.apply
    ))

    p = cam_sub.add_parser("scan", parents=[common], help="广播枚举局域网全部 MVS GigE 相机（支持跨网段发现）")
    p.set_defaults(op="cam.scan", handler=lambda a: cam_dom.cam_scan(ctx.cfg(a)))

    p = cam_sub.add_parser("preview", parents=[common], help="对在线 GigE 相机拍照保存预览图（跨网段自动临时协商同网段 IP）")
    p.add_argument("--out-dir", dest="out_dir", help="预览图保存目录（默认 state/evidence/cam_previews）")
    p.add_argument("--serial")
    p.add_argument("--mac")
    p.add_argument("--index", type=int)
    p.add_argument("--temp-ip", dest="temp_ip", default="auto", help="跨网段抓图临时 IP 策略：auto / none / 指定IP")
    p.add_argument("--timeout-ms", dest="timeout_ms", type=int, default=2000)
    p.set_defaults(op="cam.preview", handler=lambda a: cam_dom.cam_preview(
        ctx.cfg(a), out_dir=a.out_dir, serial=a.serial, mac=a.mac, index=a.index,
        temp_ip=a.temp_ip, timeout_ms=a.timeout_ms
    ))

    p = cam_sub.add_parser("configure", parents=[common], help="设置 GigE 相机静态 IPv4 + 重命名，并可选回写工程 XML")
    p.add_argument("--serial")
    p.add_argument("--mac")
    p.add_argument("--index", type=int)
    p.add_argument("--ip")
    p.add_argument("--mask", default="255.255.255.0")
    p.add_argument("--gateway", default="0.0.0.0")
    p.add_argument("--name", help="目标自定义相机名 UserDefinedName（<=15 字节）")
    p.add_argument("--bind-project", dest="bind_project", help="可选：同步写回工程 XML 的 <选择相机设备>")
    p.add_argument("--comp", help="配合 --bind-project 指定目标相机组件名（如 通用相机组件-3）")
    p.add_argument("--para-file", dest="para_file", help="可选：覆盖 通用相机组件.参数描述文件（如 HikPara.xml）")
    p.add_argument("--keep-unsupported-para", dest="keep_unsupported_para", action="store_true",
                   help="--apply 时不裁剪参数文件中当前相机不支持的属性行，仅报告警告")
    p.add_argument("--para-strict", dest="para_strict", action="store_true",
                   help="存在不支持的参数节点时在写入相机/XML 前直接失败")
    p.add_argument("--no-cache", dest="no_cache", action="store_true",
                   help="忽略 field_checks 中的参数探测缓存，强制重新打开相机")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="cam.configure", handler=lambda a: cam_dom.cam_configure(
        ctx.cfg(a), serial=a.serial, mac=a.mac, index=a.index, ip=a.ip, mask=a.mask,
        gateway=a.gateway, name=a.name, bind_project=a.bind_project, comp=a.comp,
        para_file=a.para_file,
        keep_unsupported_para=bool(getattr(a, "keep_unsupported_para", False)),
        para_strict=bool(getattr(a, "para_strict", False)),
        use_cache=not bool(getattr(a, "no_cache", False)),
        apply=a.apply
    ))

    p = cam_sub.add_parser("para-check", parents=[common],
                           help="逐项探测参数描述文件 NodeName 是否被当前 GigE 相机支持（默认只读，--apply --prune 删除不支持行）")
    target_grp = p.add_mutually_exclusive_group(required=True)
    target_grp.add_argument("--serial")
    target_grp.add_argument("--mac")
    target_grp.add_argument("--index", type=int)
    p.add_argument("--para-file", dest="para_file", required=True, help="相机参数描述 XML 路径（如 DahuaPara.xml）")
    p.add_argument("--comp", help="可选：关联的通用相机组件名（仅记录在输出中）")
    p.add_argument("--prune", action="store_true", help="预览裁剪不支持属性行；与 --apply 同用时原子重写并备份")
    p.add_argument("--no-cache", dest="no_cache", action="store_true",
                   help="忽略 field_checks 参数探测缓存，强制重新打开相机")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="cam.para_check", handler=lambda a: cam_dom.cam_para_check(
        ctx.cfg(a), serial=a.serial, mac=a.mac, index=a.index,
        para_file=a.para_file, comp=a.comp, prune=a.prune, apply=a.apply,
        no_cache=bool(getattr(a, "no_cache", False)),
    ))

    p = cam_sub.add_parser("native-status", parents=[common], help="通过原生 18066/运行态读取相机连接、触发与设备状态")
    p.add_argument("--comp", help="指定相机组件名（省略则自动探测全部相机/图像源组件）")
    p.add_argument("--url")
    p.set_defaults(op="cam.native_status", handler=lambda a: cam_dom.cam_native_status(
        ctx.cfg(a), comp=a.comp, url=a.url
    ))

    p = cam_sub.add_parser("trigger-save", parents=[common], help="备份保存运行态相机触发/曝光/增益参数快照")
    p.add_argument("comp", help="目标相机组件名（如 海康相机设备-1）")
    p.add_argument("--name", help="快照自定义标签")
    p.add_argument("--url")
    p.set_defaults(op="cam.trigger_save", handler=lambda a: cam_dom.cam_trigger_save(
        ctx.cfg(a), a.comp, name=a.name, url=a.url
    ))

    p = cam_sub.add_parser("trigger-restore", parents=[common], help="恢复已保存的相机触发/曝光/增益快照（默认预览，--apply 严格回写校验）")
    p.add_argument("snapshot_id", help="快照 ID 或 JSON 路径")
    p.add_argument("--no-strict", dest="no_strict", action="store_true", help="关闭写入前类型/范围预检")
    p.add_argument("--apply", action="store_true")
    p.add_argument("--url")
    p.set_defaults(op="cam.trigger_restore", handler=lambda a: cam_dom.cam_trigger_restore(
        ctx.cfg(a), a.snapshot_id, strict=not a.no_strict, apply=a.apply, url=a.url
    ))
    # comm (Lightweight TCP & Win32 Serial communication self-test)
    comm_p = sub.add_parser("comm", parents=[common], help="现场通讯轻量自测工具（串口占用/收发 + TCP Client/Server 探测）")
    comm_sub = comm_p.add_subparsers(dest="action", required=True)
    p = comm_sub.add_parser("serial-list", parents=[common], help="列出本机所有 COM 串口及占用可用状态")
    p.set_defaults(op="comm.serial_list", handler=lambda a: comm_dom.serial_list(ctx.cfg(a)))

    p = comm_sub.add_parser("serial-test", parents=[common], help="测试串口打开/参数配置及可选收发回环或下位机应答")
    p.add_argument("port", help="串口号（如 COM3）")
    p.add_argument("--baud", type=int, default=9600)
    p.add_argument("--data-bits", dest="data_bits", type=int, default=8)
    p.add_argument("--parity", default="N", choices=["N", "E", "O", "M", "S"])
    p.add_argument("--stop-bits", dest="stop_bits", default="1", choices=["1", "1.5", "2"])
    p.add_argument("--send", help="可选：发送测试报文（省略则仅验证独占打开与参数设置）")
    p.add_argument("--hex", action="store_true", help="按十六进制字符串解析 --send / --expect")
    p.add_argument("--timeout", type=float, default=1.5)
    p.add_argument("--expect", help="可选：校验回包中必须包含的文本或十六进制子串")
    p.set_defaults(op="comm.serial_test", handler=lambda a: comm_dom.serial_test(
        ctx.cfg(a), a.port, baud=a.baud, data_bits=a.data_bits, parity=a.parity,
        stop_bits=a.stop_bits, send=a.send, as_hex=a.hex, timeout=a.timeout, expect=a.expect
    ))

    p = comm_sub.add_parser("tcp-test", parents=[common], help="TCP 客户端连接握手测试及可选一发一收探测")
    p.add_argument("host")
    p.add_argument("port", type=int)
    p.add_argument("--send", help="可选：握手后发送测试报文")
    p.add_argument("--hex", action="store_true")
    p.add_argument("--timeout", type=float, default=2.0)
    p.add_argument("--expect", help="可选：校验回包中必须包含的文本或十六进制子串")
    p.set_defaults(op="comm.tcp_test", handler=lambda a: comm_dom.tcp_test(
        ctx.cfg(a), a.host, a.port, send=a.send, as_hex=a.hex, timeout=a.timeout, expect=a.expect
    ))

    p = comm_sub.add_parser("platform-list", parents=[common],
                            help="通过 native PCP_GETCOMLIST(302) 列出通讯组件内的平台名")
    p.add_argument("--comp", required=True, help="通讯/PCP 组件名")
    p.set_defaults(op="comm.platform_list", handler=lambda a: comm_dom.comm_platform_list(
        ctx.cfg(a), a.comp
    ))

    p = comm_sub.add_parser("platform-attrs", parents=[common],
                            help="通过 native PCP_GETATTRLIST(303) 列出选中平台的属性名")
    p.add_argument("--comp", required=True)
    p.add_argument("--platform", required=True)
    p.set_defaults(op="comm.platform_attrs", handler=lambda a: comm_dom.comm_platform_attrs(
        ctx.cfg(a), a.comp, a.platform
    ))

    p = comm_sub.add_parser("image-device-status", parents=[common],
                            help="通过 native CHECKIMGDEVICESTATUS(201) 查询设备是否运行")
    p.add_argument("--comp", required=True, help="图像检测器/设备组件名")
    p.set_defaults(op="comm.image_device_status", handler=lambda a: comm_dom.comm_image_device_status(
        ctx.cfg(a), a.comp
    ))

    p = comm_sub.add_parser("xml-data", parents=[common],
                            help="通过 native IOD_GETXMLDATA(300) 读取 IO/通讯组件的 XML 描述")
    p.add_argument("--comp", required=True)
    p.set_defaults(op="comm.xml_data", handler=lambda a: comm_dom.comm_xml_data(
        ctx.cfg(a), a.comp
    ))

    p = comm_sub.add_parser("xml-set", parents=[common],
                            help="预览/写入 IO XML（IOD_SETXMLDATA 301；默认预览，--apply 落运行态并读回）")
    p.add_argument("--comp", required=True)
    p.add_argument("--xml-file", dest="xml_file")
    p.add_argument("--xml-text", dest="xml_text")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="comm.xml_set", handler=lambda a: comm_dom.comm_xml_set(
        ctx.cfg(a), a.comp, xml_text=a.xml_text, xml_file=a.xml_file, apply=a.apply
    ))

    p = comm_sub.add_parser("tcp-listen", parents=[common], help="临时 TCP 服务端监听探测（验证外部设备/PLC 能否连入本机）")
    p.add_argument("port", type=int)
    p.add_argument("--host", default="0.0.0.0")
    p.add_argument("--timeout", type=float, default=15.0)
    p.add_argument("--reply", help="可选：收到连接后返回给对端的测试报文")
    p.add_argument("--hex", action="store_true")
    p.add_argument("--count", type=int, default=1, help="等待接收的连接数（默认 1）")
    p.set_defaults(op="comm.tcp_listen", handler=lambda a: comm_dom.tcp_listen(
        ctx.cfg(a), a.port, host=a.host, timeout=a.timeout, reply=a.reply, as_hex=a.hex, count=a.count
    ))
    # buffer (Bounded ring buffer consumer, pin curation, and isolated replay)
    buf_p = sub.add_parser("buffer", parents=[common], help="环形采样缓冲区消费、固定锁定与隔离回放")
    buf_sub = buf_p.add_subparsers(dest="action", required=True)

    p = buf_sub.add_parser("projects", parents=[common], help="列出全部已有采样缓冲区的工程")
    p.set_defaults(op="buffer.projects", handler=lambda a: buf_dom.buffer_projects(ctx.cfg(a)))

    p = buf_sub.add_parser("list", parents=[common], help="列出指定工程环形缓冲区中的样本记录")
    p.add_argument("project", nargs="?", help="工程名（省略则列出全部已有缓冲区概览）")
    p.add_argument("--status", choices=["ok", "ng", "unknown"], help="按判定结果筛选")
    p.add_argument("--camera", dest="camera_id", help="按相机/数据源筛选")
    pin_grp = p.add_mutually_exclusive_group()
    pin_grp.add_argument("--pinned", action="store_true", help="仅看已固定记录")
    pin_grp.add_argument("--unpinned", action="store_true", help="仅看未固定记录")
    p.add_argument("--limit", type=int, default=30)
    p.add_argument("--oldest", action="store_true", help="按从旧到新顺序返回")
    p.set_defaults(op="buffer.list", handler=lambda a: buf_dom.buffer_list(
        ctx.cfg(a),
        a.project,
        status=a.status,
        camera_id=a.camera_id,
        pinned=True if a.pinned else (False if a.unpinned else None),
        limit=a.limit,
        oldest=a.oldest,
    ))

    p = buf_sub.add_parser("show", parents=[common], help="查看单条缓存样本的完整字段与文件校验状态")
    p.add_argument("project")
    p.add_argument("capture_id")
    p.set_defaults(op="buffer.show", handler=lambda a: buf_dom.buffer_show(ctx.cfg(a), a.project, a.capture_id))

    p = buf_sub.add_parser("pin", parents=[common], help="锁定指定样本，确保环形淘汰永不删除")
    p.add_argument("project")
    p.add_argument("capture_id")
    p.add_argument("--by", dest="pinned_by", default="user")
    p.add_argument("--note")
    p.set_defaults(op="buffer.pin", handler=lambda a: buf_dom.buffer_pin(
        ctx.cfg(a), a.project, a.capture_id, pinned=True, pinned_by=a.pinned_by, note=a.note
    ))

    p = buf_sub.add_parser("unpin", parents=[common], help="解除样本锁定（重新纳入容量淘汰候选）")
    p.add_argument("project")
    p.add_argument("capture_id")
    p.add_argument("--note")
    p.set_defaults(op="buffer.unpin", handler=lambda a: buf_dom.buffer_pin(
        ctx.cfg(a), a.project, a.capture_id, pinned=False, note=a.note
    ))

    p = buf_sub.add_parser("ingest", parents=[common], help="手动导入一张图像及指标到工程缓冲区")
    p.add_argument("project")
    p.add_argument("--image", required=True)
    p.add_argument("--camera", dest="camera_id", default="manual")
    p.add_argument("--status", default="unknown")
    p.add_argument("--sync-status", dest="sync_status", default="unverified")
    p.add_argument("--inspection-id", dest="inspection_id")
    p.add_argument("--seq", dest="source_sequence", type=int)
    p.add_argument("--metrics-json", dest="metrics_json")
    p.add_argument("--pinned", action="store_true")
    p.add_argument("--note")
    p.add_argument("--run-id", dest="run_id")
    p.set_defaults(op="buffer.ingest", handler=lambda a: buf_dom.buffer_ingest(
        ctx.cfg(a),
        a.project,
        image=a.image,
        camera_id=a.camera_id,
        status=a.status,
        sync_status=a.sync_status,
        inspection_id=a.inspection_id,
        source_sequence=a.source_sequence,
        metrics_json=a.metrics_json,
        pinned=a.pinned,
        note=a.note,
        run_id=a.run_id,
    ))

    p = buf_sub.add_parser("prune", parents=[common], help="收紧缓冲区容量或清理未锁定旧样本（默认预览，加 --apply 落盘）")
    p.add_argument("project")
    p.add_argument("--max-items", dest="max_items", type=int)
    p.add_argument("--max-bytes", dest="max_bytes", type=int)
    p.add_argument("--clear-unpinned", dest="clear_unpinned", action="store_true")
    p.add_argument("--only-ok", dest="only_ok", action="store_true")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="buffer.prune", handler=lambda a: buf_dom.buffer_prune(
        ctx.cfg(a),
        a.project,
        max_items=a.max_items,
        max_bytes=a.max_bytes,
        clear_unpinned=a.clear_unpinned,
        only_ok=a.only_ok,
        apply=a.apply,
    ))

    p = buf_sub.add_parser("replay", parents=[common], help="导出缓存原图至隔离目录并可选调用离线 host eval 验证（绝不改生产工程）")
    p.add_argument("project")
    p.add_argument("capture_ids", nargs="*", help="可选：显式指定要回放的 capture_id 列表")
    p.add_argument("--status", choices=["ok", "ng", "unknown"])
    p.add_argument("--pinned-only", dest="pinned_only", action="store_true")
    p.add_argument("--limit", type=int, default=20)
    p.add_argument("--camera-comp", dest="camera_comp")
    p.add_argument("--out-dir", dest="out_dir")
    p.add_argument("--execute", action="store_true", help="隔离包就绪后运行 host eval（宿主运行中会安全拒绝）")
    p.add_argument("--attrs", help="配合 --execute：逗号分隔统计属性")
    p.add_argument("--snap", action="append", default=[], help="配合 --execute：组件:路径")
    p.add_argument("--wait", type=float, default=0.0)
    p.add_argument("--window", choices=["minimized", "normal", "hidden"], default="minimized")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="buffer.replay", handler=lambda a: buf_dom.buffer_replay(
        ctx.cfg(a),
        a.project,
        a.capture_ids,
        status=a.status,
        pinned_only=a.pinned_only,
        limit=a.limit,
        camera_comp=a.camera_comp,
        out_dir=a.out_dir,
        execute=a.execute,
        attrs=[x.strip() for x in a.attrs.split(",") if x.strip()] if a.attrs else None,
        snaps=a.snap,
        wait=a.wait,
        window_mode=a.window,
        apply=a.apply,
    ))

    p = buf_sub.add_parser("collage", parents=[common], help="将多张缓存样本图拼接成带 OK/NG 状态角标的网格对比图 PNG")
    p.add_argument("project")
    p.add_argument("--status", choices=["ok", "ng", "unknown"])
    p.add_argument("--pinned-only", dest="pinned_only", action="store_true")
    p.add_argument("--limit", type=int, default=9)
    p.add_argument("--cols", type=int, default=3)
    p.add_argument("--width", dest="cell_width", type=int, default=320)
    p.add_argument("--height", dest="cell_height", type=int, default=240)
    p.add_argument("--out")
    p.set_defaults(op="buffer.collage", handler=lambda a: buf_dom.buffer_collage(
        ctx.cfg(a),
        a.project,
        status=a.status,
        pinned_only=a.pinned_only,
        limit=a.limit,
        cols=a.cols,
        cell_width=a.cell_width,
        cell_height=a.cell_height,
        out=a.out,
    ))

    p = buf_sub.add_parser("baseline-set", parents=[common], help="建立黄金样本回归基线与期望目标值（默认预览，加 --apply 落盘）")
    p.add_argument("project")
    p.add_argument("capture_ids", nargs="*", help="可选：指定缓冲区 capture_id 列表")
    p.add_argument("--from-pinned", dest="from_pinned", action="store_true", help="从缓冲区已锁定(pinned)样本导入")
    p.add_argument("--status", choices=["ok", "ng", "unknown"], help="按状态筛选缓冲区样本")
    p.add_argument("--limit", type=int, default=50)
    p.add_argument("--spec", help="显式用例规范 JSON（路径 / - / 内联）")
    p.add_argument("--targets-json", dest="targets_json", help="期望目标规则 JSON（{指标:{target,tol}|{min,max}|{eq}}，路径 / - / 内联）")
    p.add_argument("--script", help="绑定的默认离线评估 C 脚本")
    p.add_argument("--image-attr", dest="image_attr", help="向脚本注入图像路径的属性名")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="buffer.baseline_set", handler=lambda a: buf_dom.buffer_baseline_set(
        ctx.cfg(a), a.project, capture_ids=a.capture_ids or None, from_buffer_pinned=a.from_pinned,
        status=a.status, limit=a.limit, spec=a.spec, targets_json=a.targets_json,
        script=a.script, image_attr=a.image_attr, apply=a.apply
    ))

    p = buf_sub.add_parser("baseline-show", parents=[common], help="查看工程黄金样本回归基线与期望目标配置")
    p.add_argument("project")
    p.set_defaults(op="buffer.baseline_show", handler=lambda a: buf_dom.buffer_baseline_show(
        ctx.cfg(a), a.project
    ))

    p = buf_sub.add_parser("baseline-run", parents=[common], help="执行黄金样本回归：校验历史退化与期望目标达标情况")
    p.add_argument("project")
    p.add_argument("--mode", choices=["auto", "script", "native", "host", "metrics"], default="auto",
                   help="回归执行器: auto=自动, script=离线C脚本, native=无头MVP_BaseLib沙盒, host=离线完整XML回放, metrics=外部实测JSON")
    p.add_argument("--script", help="覆盖基线评估所用离线 C 脚本")
    p.add_argument("--algo", help="配合 --mode native 指定评估用的内置算子类型")
    p.add_argument("--libs", default="BasePackage;PowerCV;", help="配合 --mode native 加载的组件库列表")
    p.add_argument("--image-attr", dest="image_attr", help="覆盖图像路径输入属性名")
    p.add_argument("--attr", action="append", dest="attrs", help="额外覆盖参数 属性=值")
    p.add_argument("--eval-attrs", dest="eval_attrs", help="配合 --mode host: 逗号分隔采样属性 组件.属性")
    p.add_argument("--status-attr", dest="status_attr", help="配合 --mode host/native: 判定 OK/NG 的属性")
    p.add_argument("--camera-comp", dest="camera_comp", help="配合 --mode host: 虚拟相机组件名")
    p.add_argument("--window", choices=["minimized", "normal", "hidden"], default="minimized")
    p.add_argument("--metrics-file", dest="metrics_file", help="直接传入外部/在线实测结果 JSON（路径 / - / 内联）")
    p.add_argument("--update-baseline", dest="update_baseline", action="store_true", help="配合 --apply 将本次观测刷新为新的 baseline_observed")
    p.add_argument("--save-history", dest="save_history", action="store_true", help="写入 history 审计日志")
    p.add_argument("--timeout", type=float, default=15.0)
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="buffer.baseline_run", handler=lambda a: buf_dom.buffer_baseline_run(
        ctx.cfg(a), a.project, mode=a.mode, script=a.script, algo=a.algo, libs=a.libs, image_attr=a.image_attr,
        attrs=a.attrs, eval_attrs=[x.strip() for x in a.eval_attrs.split(",") if x.strip()] if a.eval_attrs else None,
        status_attr=a.status_attr, camera_comp=a.camera_comp, window_mode=a.window,
        metrics_file=a.metrics_file, update_baseline=a.update_baseline,
        apply=a.apply, save_history=a.save_history, timeout=a.timeout
    ))

    p = buf_sub.add_parser("baseline-del", parents=[common], help="删除工程黄金样本基线配置（默认预览，加 --apply 生效）")
    p.add_argument("project")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="buffer.baseline_del", handler=lambda a: buf_dom.buffer_baseline_del(
        ctx.cfg(a), a.project, apply=a.apply
    ))
