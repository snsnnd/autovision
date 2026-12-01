# Harness 蓝图、自动布局与工程构建

## 1. Blueprint 数据模型

实现：`harness/blueprint.py -> ProjectBlueprint`。

核心结构：

```json
{
  "project": "demo",
  "default_from_project": "donor",
  "ensure_webapi": true,
  "webapi_port": 8090,
  "overwrite": false,
  "nodes": [],
  "edges": [],
  "runtime_checks": {}
}
```

节点：

```text
alias
type
from_project/from_instance
rect/canvas
props
links
tools
```

边：

```text
source: alias:slot
target: alias:slot
slot_type
create
points
```

## 2. `ProjectBuilder`

职责：

1. 解析 Blueprint；
2. 检查目标工程和 overwrite；
3. 从 catalog 查找类型和模板；
4. 分配全局唯一编号；
5. 解析 alias 到实例名；
6. 计算 DAG 画布布局；
7. 计算正交线；
8. 生成 CLI `project sync` plan；
9. 通过 `CliExecutor` 执行；
10. 运行静态/在线校验；
11. 写证据。

构建器不应直接启动 Agent；Agent 在 Loop 上层。

## 3. 三层连接一致性

每条连接必须同步：

```text
发送槽的接收槽位列表
槽位连接线实例
槽位连接线工厂的创建列表
```

`route` 和 `ProjectBuilder` 都必须遵循该规则。

## 4. 多输入聚合

目标为 `检测结果综合` 的多个输入槽位时，Builder 应自动扩容：

```text
检测结果接收槽位0
检测结果接收槽位1
...
```

同时更新：

```text
输入槽位个数
槽位工厂列表
路由
```

## 5. 应用和校验

`BuildOutcome` 至少区分：

```text
ok
applied
instance_map
static_verify
runtime_verify
evidence_dir
error
```

静态构建不代表宿主加载成功；live verify 必须单独记录。

## 6. 耦合

- C1：Blueprint 和 layout。
- C2：`CliExecutor`/`project sync`。
- C3：模板 XML、DLL、目标工程。
- C4：allow_live 时的宿主、WebApi、样本。

## 7. 扩展点

新增 Blueprint 字段时必须同步：

- `ProjectBlueprint.from_mapping()`；
- 编译 plan；
- `BuildOutcome`（如影响结果）；
- Blueprint schema 文档；
- 错误处理；
- 构建和回归测试。
