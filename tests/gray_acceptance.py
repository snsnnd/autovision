import argparse
import hashlib
import json
import struct
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mvpcli import cli, paths, projectops


def gray_bmp(gray, width=640, height=480):
    stride = (width + 3) & ~3
    pixels = (bytes([gray]) * width + b"\0" * (stride - width)) * height
    palette = b"".join(bytes([v, v, v, 0]) for v in range(256))
    offset = 14 + 40 + len(palette)
    data = (struct.pack("<2sIHHI", b"BM", offset + len(pixels), 0, 0, offset)
            + struct.pack("<IiiHHIIiiII", 40, width, height, 1, 8, 0, len(pixels), 0, 0, 256, 0)
            + palette + pixels)
    assert len(data) == offset + len(pixels)
    assert all(set(pixels[y * stride:y * stride + width]) == {gray} for y in range(height))
    return data


def build(project, source="test", apply=False):
    if Path(project).name != project or Path(project).suffix:
        raise SystemExit("验收工程名应为不含路径和扩展名的新名称")
    target = paths.PROJECT_DIR / (project + ".xml")
    attached = target.with_suffix("")
    if target.exists() or attached.exists():
        raise SystemExit("验收目标已存在，拒绝覆盖: %s" % target)
    source_path = paths.project_file(source)
    original = source_path.read_bytes()
    mvp = projectops.mvp
    comps = dict(mvp.components(projectops.read_text(source_path)))
    templates = {}
    for typ in ("虚拟相机设备", "图像检测器", "颜色统计工具", "检测结果综合"):
        made = [n for n in (mvp.get_prop(comps.get(typ, ""), "创建的组件") or "").split(";") if n]
        if len(made) != 1:
            raise SystemExit("验收参照 %s 需要恰好一个 %s 实例" % (source, typ))
        templates[typ] = made[0]
    if projectops._webapi_template() is None:
        raise SystemExit("验收需要现有 WebApi服务 模板")
    edges = [(templates["虚拟相机设备"] + ":图像发送槽", templates["图像检测器"] + ":图像接收槽"),
             (templates["图像检测器"] + ":检测结果发送槽", templates["检测结果综合"] + ":检测结果接收槽位0")]
    coordinates = []
    for send, recv in edges:
        matches = [mvp.get_prop(b, "区域位置") for n, b in comps.items()
                   if n.startswith("槽位连接线-") and mvp.get_prop(b, "发送槽位") == send
                   and mvp.get_prop(b, "接收槽位") == recv]
        if len(matches) != 1:
            raise SystemExit("参照工程缺少唯一主链连线: %s -> %s" % (send, recv))
        coordinates.append(matches[0])
    print("验收题: 灰度180应OK，70/245应NG；主链几何继承参照工程，仍需宿主目视核对")
    if not apply:
        print("预览未创建工程或图片；加 --apply 执行")
        return 0
    if projectops.holders():
        raise SystemExit(3)

    def command(*args):
        if source_path.read_bytes() != original:
            raise SystemExit("参照工程发生变化，停止构建；保留已生成的隔离工程供检查")
        rc = cli.main(list(args))
        if rc:
            raise SystemExit("CLI 构建失败 (%s): %s" % (rc, args))

    command("project", "new", project, "--blank", "--apply")
    attached.mkdir()
    images = attached / "images"
    images.mkdir()
    output = attached / "output"
    output.mkdir()
    samples = []
    for i, gray in enumerate((180, 70, 180, 245), 1):
        image = images / ("%02d_%d.bmp" % (i, gray))
        data = gray_bmp(gray)
        image.write_bytes(data)
        samples.append({"file": str(image), "gray": gray, "expected": gray == 180,
                        "sha256": hashlib.sha256(data).hexdigest()})
    names = {}
    for typ in ("虚拟相机设备", "图像检测器", "检测结果综合"):
        command("mvp", "comp", "add", project, typ, "--from", templates[typ],
                "--from-project", source, "--apply")
        current = dict(mvp.components(projectops.read_text(target)))
        names[typ] = (mvp.get_prop(current[typ], "创建的组件") or "").strip(";")
        name = names[typ]
        pairs = ["%s.%s.接收槽位列表=" % (name, slot)
                 for slot, block in projectops.child_blocks(current[name])
                 if mvp.get_prop(block, "接收槽位列表") is not None]
        if typ == "图像检测器":
            pairs.append(name + ".图像处理对象列表=")
        if pairs:
            command("mvp", "comp", "set", project, "--pairs", *pairs, "--apply")
    detector = names["图像检测器"]
    command("mvp", "tool", "add", project, detector, "颜色统计工具",
            "--from", templates["颜色统计工具"], "--from-project", source, "--apply")
    current = dict(mvp.components(projectops.read_text(target)))
    tool = (mvp.get_prop(current["颜色统计工具"], "创建的组件") or "").strip(";")
    command("mvp", "comp", "set", project, "--pairs",
            names["虚拟相机设备"] + ".图像文件夹路径=" + str(images),
            names["虚拟相机设备"] + ".是否循环发送=false",
            names["虚拟相机设备"] + ".定时间隔(ms)=1000",
            tool + ".中心均值=180;", tool + ".均值范围=30;",
            tool + ".中心方差=0;", tool + ".方差范围=5;",
            "组件管理器.图像存储根目录=" + str(output), "--apply")
    for send, recv, points in (
        (names["虚拟相机设备"] + ":图像发送槽", detector + ":图像接收槽", coordinates[0]),
        (detector + ":检测结果发送槽", names["检测结果综合"] + ":检测结果接收槽位0", coordinates[1]),
    ):
        command("mvp", "route", "set", project, send, recv, "--create", "--line",
                "--points", points, "--from-project", source, "--apply")
    command("mvp", "validate", project, "--strict")
    recipe = {"project": project, "source": str(source_path),
              "source_sha256": hashlib.sha256(original).hexdigest(),
              "camera": names["虚拟相机设备"], "detector": detector, "tool": tool,
              "summary": names["检测结果综合"], "samples": samples}
    (attached / "acceptance.json").write_text(json.dumps(recipe, ensure_ascii=False, indent=2), encoding="utf-8")
    (attached / "acceptance_plan.json").write_text(
        json.dumps(acceptance_plan(recipe), ensure_ascii=False, indent=2), encoding="utf-8")
    projectops.backup([project], None)
    print("已通过CLI完成隔离工程搭建及静态验收；未据此宣称真实检测通过: %s" % target)
    return 0


def acceptance_plan(recipe):
    return {"version": 1, "project": recipe["project"],
            "camera": recipe["camera"], "detector": recipe["detector"], "summary": recipe["summary"],
            "samples": [{"file": sample["file"], "sha256": sample["sha256"],
                         "expected": sample["expected"],
                         "expect": {recipe["tool"] + ".实际均值": {
                             "value": sample["gray"], "tolerance": 0.01}}}
                        for sample in recipe["samples"]]}


def verify(project, port=8090, timeout=15.0):
    plan = paths.project_file(project).with_suffix("") / "acceptance_plan.json"
    return cli.main(["mvp", "accept", project, "--plan", str(plan), "--apply",
                     "--port", str(port), "--timeout", str(timeout)])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="通过CLI搭建/实机验证灰度色块工程，不覆盖已有工程")
    parser.add_argument("project")
    parser.add_argument("--source", default="test")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true")
    mode.add_argument("--verify", action="store_true", help="仅验证已打开的隔离工程，期间启用工程和采集")
    parser.add_argument("--port", type=int, default=8090)
    args = parser.parse_args()
    raise SystemExit(verify(args.project, args.port) if args.verify else build(args.project, args.source, args.apply))
