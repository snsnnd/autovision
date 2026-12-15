# CLI 结构编辑：`comp`、`tool`、`route`

## 1. `comp`：顶层组件

```text
comp list <project>
comp info <project> <comp> [--compact]
comp add <project> <type> [--from-project ...]
comp del <project> <comp>
comp move <project> <comp> [--rect ...]
comp get <project> <component.property>
comp set <project> <component.property=value> [...]
comp link <project> <component.property> [source|--clear]
```

职责：

- 顶层组件实例读取和编辑；
- 组件属性读写（写入 `<Val>`/`<LinkAttr>` 自动转义 `& < >`，读取时自动还原）；
- 对配置了 `.c` 源文件的脚本组件，静态提取 `main()` 中的 `ADD_ATTR*`、只读属性与初值到 `script_attributes`；
- 画布位置；
- LinkAttr；
- 组件工厂和实例关系。

工厂块和编号实例必须保持同步。所有修改最终通过 `ProjectDocument.commit()`。

## 2. `tool`：检测器内部工具链

```text
tool list <project> [detector]
tool info <project> <tool> [--compact]
tool add <project> <detector> <type>
tool del <project> <detector> <tool> [--keep-component]
tool move <project> <detector> <tool> <pos>
tool set <project> <component.property=value> [...]
```

工具不是画布顶层节点，而是检测器的图像处理对象。添加工具时通常需要：

```text
从模板工程复制工具实例（跨工程克隆 C语言脚本对象 时自动将 ROI 重置为检测器接收槽尺寸、清空供体源码/路径并将 输出图像 默认切换为 图像处理结果）
→ 加入检测器工具列表
→ 设置真实属性
→ 校验库和工具引用
```

`--all` 和 `--select` 用于批量工具属性修改，但仍然是一个工程 XML 提交。

## 3. `route`：真实路由和画布线

```text
route list <project>
route trace <project> [--target <comp>]
route check <project>
route set <project> <source> <targets...>
route clear <project> <source>
route slot-add <project> <component>
```

(`route trace` 沿槽位连接线反向追踪算子/检测器的上游相机或图像源组件，发现多候选源时不盲猜并显式返回 `ambiguous`。)

一条连接有三层数据必须同步：

```text
1. 发送槽的 接收槽位列表
2. 槽位连接线-N 实例
3. 槽位连接线 工厂的 创建的组件列表
```

`--line` 表示同时生成画布线（工程缺少 `槽位连接线` 工厂块时自动从目录模板引入）；`--points` 格式为 `n,(x1,y1),(x2,y2),...`（省略 `--points` 时若发送/接收组件按左向右排布会自动生成正交点序列）。

常用槽位类型：

```text
1 = Image
2 = Trigger
3 = Int
4 = String
6 = Bool
10 = MemBlock
```

## 4. 多输入聚合器

对 `检测结果综合` 添加第二个输入前，应先增加槽位：

```powershell
python -m vision_cli route slot-add <project> <检测结果综合-N> \
  --from-slot 检测结果接收槽位0 \
  --as 检测结果接收槽位1 \
  --apply --json
```

然后再设置多目标路由。

## 5. 写入模型

所有这些命令默认只生成预览：

```text
comp add/del/move/set/link
tool add/del/move/set
route set/clear/slot-add
```

真正写盘必须：

```text
--apply
```

写入前会检查：

- 宿主持有进程；
- baseline 外部修改；
- 备份一致性；
- 严格 XML 校验。

## 6. 耦合关系

```text
comp/tool/route
  → xml_store.ProjectDocument
  → xml_store.validate_text
  → project_dir/*.xml
```

- C0：参数解析。
- C1：领域函数和 `ProjectDocument`。
- C3：XML、模板、DLL 和工程资源。
- 不应直接依赖 Harness、Agent、UI 或 WebApi。

## 7. 测试最低要求

新增结构编辑能力至少覆盖：

```text
preview 不写盘
apply 写盘
写后严格校验
外部 baseline 冲突
宿主持有时拒绝写入
错误路由/错误工具/错误属性
```
