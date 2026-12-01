# Harness 验证、验收与参数优化

## 1. Verifier 层

主要 verifier：

```text
ProjectVerifier       静态工程/XML/资源
HostVerifier          宿主进程、工程身份、WebApi、组件树
SnapshotVerifier      图像/指标/帧快照
PixelAuditVerifier    图像区域和像素规则
BusinessOracle        业务判定
```

实现：`harness/verifiers.py`。

Verifier 输出应保持：

```text
status
passed
summary
data
unknowns
evidence
```

## 2. Hard Baseline 与 Soft Advisory

### Hard Baseline

必须通过：

```text
XML 结构
VerifyFileLen
资源依赖
路由/连线
工程身份
必要的宿主条件
```

失败时不应进入自动部署。

### Soft Advisory

可以报告但不一定阻塞：

```text
样本覆盖不完整
业务 oracle 不确定
参数候选差异
图像质量建议
```

默认需要 `pending_human_review`，不能直接当成通过。

## 3. AcceptanceSpec

`AcceptanceSpec` 描述：

```text
样本
期望输出
允许 NG 比例
需要观测的属性
可调参数
```

`SampleEvaluator` 产生：

```text
TP/TN/FP/FN
通过率
NG 率
快照
失败阶段
```

## 4. ParameterOptimizer

优化器负责候选试验，不负责永久部署。

标准流程：

```text
读取 tunable 参数
→ 生成候选
→ WriteGuard 记录旧值
→ 在线写入
→ 采样
→ 计算评估
→ 恢复旧值
→ 选择 best candidate
```

Pi 指导优化是可选环节；确定性 grid search 不应依赖 Agent。

## 5. 人工批准

人工批准前应展示：

```text
advisory_report
样本/图像
推荐参数
工程 diff
监控配置
```

批准入口：

```powershell
python -m harness approve <project> \
  --from-evidence <evidence_dir> \
  --param "组件.属性=值"
```

`approve` 之后才由 `ProjectDeployer` 固化 XML 和交付包。

## 6. 验证耦合

- C1：纯结构 verifier。
- C2：通过 `CliExecutor` 调 CLI。
- C3：工程 XML、样本、证据文件。
- C4：宿主/WebApi/图像/Agent。

每个 verifier 必须说明 live dependency；不能把 mock 结果标记为真实在线验证。

## 7. 扩展规则

新增 verifier 必须定义：

```text
输入数据
检查条件
未知状态如何处理
失败等级
输出 schema
证据文件
是否阻塞部署
```
