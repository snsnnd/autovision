# Vision Harness & vcli

全新精简重构的 MVPlatform 工程 CLI（`vision_cli`）与统一 Harness（`harness`），聚焦**MVP 工程编辑、后台宿主控制、在线属性/取图、从零搭建与对比验收**。不修改 `D:\vision_work\bin_win64` 既有文件，所有备份与证据均隔离存储在 `.state/`。

## 快速使用

```powershell
cd D:\vision_work\harness

# 1. 环境自检（JSON 输出）
python -m vision_cli doctor --json

# 2. 查看可用组件与脚本目录
python -m vision_cli catalog list --json

# 3. 工程静态校验与对比
python -m vision_cli project validate test --strict --json
python -m vision_cli project diff proj_a proj_b --json

# 4. 后台无焦点/隐藏模式启动与停止 MVP
python -m vision_cli host start --project cli_gray_round2_20261127 --window minimized --run --json
python -m vision_cli host verify --project cli_gray_round2_20261127 --json
python -m vision_cli host logs --tail 30 --errors --json
python -m vision_cli host stop --discard --json

# 5. 根据声明式蓝图从零搭建并校验新工程
python -m harness build --spec blueprint.json --apply --evidence-dir .state/evidence/run1
python -m harness compare new_proj reference_proj
```

## 文档入口

文档采用分层式结构，供人和编码 Agent 按功能域加载：

- [文档总入口](docs/README.md)：总体架构、L0-L3 阅读层级和 C0-C4 耦合标记。
- [Agent 任务路由](docs/agent/README.md)：按任务定位 owner source、接口和最小测试集。
- [CLI 功能索引](docs/cli/README.md)：命令分类、公共契约和 CLI 子域文档。
- [Harness 功能索引](docs/harness/README.md)：Pipeline、Agent、工程构建、验证、可视化、UI、交付和扩展文档。

文档描述当前设计和接口边界；不代表真实宿主、模型或外部 Telemetry 已在每个环境中启用。涉及写入、启动宿主或外发数据的操作，仍需按文档中的授权和验证流程执行。

## 运行测试

```powershell
python -m unittest discover -s tests -v
```
