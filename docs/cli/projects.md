# CLI 工程管理：`project`

## 1. 命令总览

```text
project list
project new
project info
project validate
project resources
project sync
project diff
project backup
project restore
project rename
project delete
```

实现：`vision_cli/domains/project.py`。

## 2. `project list`

```powershell
python -m vision_cli project list --json
```

读取 `project_dir/*.xml`，输出：

```text
project_dir
projects[].name
projects[].path
projects[].size
projects[].verify_ok
projects[].components
```

只读，C3。

## 3. `project new`

```powershell
python -m vision_cli project new demo --from test --apply --json
python -m vision_cli project new demo --no-webapi --apply --json
```

职责：

- 从空骨架或模板工程创建 XML；
- 可自动添加 WebApi 服务；
- 重新计算 VerifyFileLen；
- 通过严格校验后再写盘。

注意：没有 `--apply` 时只生成预览，不创建最终工程文件。

## 4. `project info`

```powershell
python -m vision_cli project info <project> --json
```

输出工程结构摘要，包括组件、工具、路由、资源和工作区相关信息。它是 UI、Harness 和人工排查的主要离线数据源。

## 5. `project validate`

```powershell
python -m vision_cli project validate <project> --strict --json
```

严格校验包括：

- XML 解析；
- `VerifyFileLen`；
- 全局实例编号；
- 工厂登记；
- 画布组件；
- 工具链引用；
- LinkAttr；
- 路由与连线；
- 正交线坐标；
- 聚合器槽位；
- 资源关系。

输出：

```text
path
strict
ok
errors
warnings
stats
```

## 6. `project resources`

```powershell
python -m vision_cli project resources <project> --json
```

只检查显式资源，不启动宿主：

```text
Com_dll 库
图像目录
脚本源文件
其他工程资源
```

资源存在不等于运行时加载成功；在线加载需要 `host verify` 或 Harness 的 live verifier。

## 7. `project sync`

```powershell
python -m vision_cli project sync demo --plan plan.json --json
python -m vision_cli project sync demo --plan plan.json --apply --json
```

计划支持：

```json
{
  "create_blank": false,
  "ensure_webapi": true,
  "webapi_port": 8090,
  "components": [],
  "slots": [],
  "tools": [],
  "props": [],
  "links": [],
  "routes": []
}
```

执行模型：

```text
打开一个 ProjectDocument
→ 按计划在内存中修改
→ 一次严格校验
→ --apply 时一次提交
```

这是**单个 XML 文件级**的事务，不包含宿主内存、多个 XML 或外部文件的全局事务。

## 8. `project diff`

```powershell
python -m vision_cli project diff <project_a> <project_b> --json
```

进行语义对比，不只比较字节：

```text
组件
工具
属性
LinkAttr
路由
库
```

适合模板验收、构建回归和 Harness compare 阶段。

## 9. `project backup / restore / rename / delete`

四个工程级安全管理命令均遵循「默认预览、显式 `--apply` 生效、写前持有进程检查 + 自动备份」契约：

```powershell
# 备份工程 XML 与 sha256/md5 指纹到 state/backups
python -m vision_cli project backup demo --tag pre_tune --apply --json

# 从备份目录或备份 XML 恢复（恢复前先自动备份当前文件并严格校验）
python -m vision_cli project restore demo --from-backup .state/backups/<bak_dir> --apply --json

# 安全重命名（校验通过 + 备份旧文件 + 原子写入新文件后再删除旧文件）
python -m vision_cli project rename demo demo_v2 --apply --json

# 安全删除（删除前强制先备份到 state/backups）
python -m vision_cli project delete demo_v2 --apply --json
```

## 9. 共享数据模型和依赖

核心实现：

```text
RuntimeConfig
  → ProjectDocument
      → xml_store.validate_text
      → ProjectDocument.commit
```

上层调用方不应自行拼 XML。新增工程编辑动作应加入 `ProjectDocument` 或领域模块，并补充：

- 预览测试；
- `--apply` 写入测试；
- 冲突测试；
- 写后校验测试。
