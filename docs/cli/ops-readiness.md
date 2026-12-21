# L6 运维 / 治理现场就绪度（`ops-readiness`）

本文是 Hub / Runner / Deployment 治理能力的**现场验收手册**，配套自动化故障矩阵：

- 测试：`tests/test_ops_fault_matrix.py`
- 既有 Runner 韧性测试：`tests/test_hub_runner_resilience.py`
- 既有 Runner / Job / 部署闭环测试：`tests/test_hub_runner_and_jobs.py`
- 既有 Hub 域契约测试：`tests/test_hub_domain.py`
- 实现入口：`vision_cli/hub_runner.py`、`vision_cli/hub_client.py`、`vision_cli/domains/hub.py`、`vision_cli/hub_bundle.py`

本文件的定位是“哪些已经能在一台开发机上确定性验证，哪些必须上真机”，以及上真机时**按什么顺序、收集什么证据、何时可以放行**。所有命令均为现有 CLI 命令，不引入新工具或新依赖。

> 本轮不接触 `D:\vision_work\bin_win64`、不启动真实相机/PLC/MVPlatform。仿真结论不能替代真机证据。

---

## 1. 结论先行

| 范围 | 状态 | 说明 |
|---|---|---|
| Runner 进程生命周期、心跳、租约、取消、重启重领 | 仿真已覆盖 | 进程死亡后旧 attempt 结果被拒绝；新 attempt 使用更大 fencing token |
| 令牌过期 / 401 / 410 / 轮换失败 | 仿真已覆盖 | 终态错误快速失败，不无限重试；轮换写失败保留旧凭据 |
| 网络超时 / 连接重置 / 截断响应 / 429 / 5xx | 仿真已覆盖 | 映射为可重试 `HUB_UNREACHABLE`；截断响应为本轮发现并修复的真实缺陷 |
| 制品上传失败 / 部分制品 | 仿真已覆盖 | 任务标记失败，已上传部分保留为审计证据，不伪报成功 |
| 部署重复 / 并发创建、reconcile 幂等、回滚 / 取消 CAS | 仿真已覆盖 | 服务端 CAS / 活动部署冲突被显式暴露 |
| Runner 工作区与审计日志保留 | 仿真已覆盖 | 默认清理工作区；`--keep-workspace` 显式保留；服务端日志保留 |
| UAC / 杀毒 / 多用户 RDP / 断电 / 磁盘满 / 24–72h soak | **必须真机** | 依赖 Windows 会话、驱动、宿主与现场基础设施 |
| 真实 `bin_win64` 二进制替换与回退 | **尚未实现** | 当前 Hub 部署只编排 `.hub/deploy.json` 步骤与 `health_check`，不做原子替换 |
| native 18066 bridge / DLL 版本匹配 | **必须真机** | 仿真不加载真实 DLL，不能证明 ABI 匹配 |

---

## 2. 仿真已覆盖的场景矩阵

运行命令（Windows PowerShell 5.1 不支持 `&&`，逐行执行）：

```powershell
python -m unittest discover -s tests -p "test_ops_fault_matrix.py" -v
python -m unittest discover -s tests -p "test_hub_runner_resilience.py" -v
python -m unittest discover -s tests -p "test_hub_runner_and_jobs.py" -v
python -m unittest discover -s tests -p "test_hub_domain.py" -v
```

| 场景 | 测试 | 已验证的契约 |
|---|---|---|
| 心跳 401 / 409 / 410 | `test_hub_runner_resilience.test_heartbeat_terminal_status_aborts_and_skips_stale_upload` | 终止本地步骤，不上传旧日志/制品/结果 |
| 心跳瞬时故障 | `test_hub_runner_resilience.test_heartbeat_does_not_retry_terminal_and_does_not_crash_on_transient` | 非终态错误继续轮询，不误判租约丢失 |
| 心跳 socket reset + 500 后恢复 | `test_ops_fault_matrix.test_heartbeat_socket_reset_and_500_recover_then_cancel` | 真实断连/5xx 不终止任务，恢复后响应取消 |
| 租约丢失 / attempt 被回收 | `test_hub_runner_resilience.test_reclaimed_attempt_rejects_start_logs_result_without_fake_success` | start/logs/result 被拒时绝不伪报成功 |
| Runner 重启 / 新 fencing 重领 | `test_ops_fault_matrix.test_runner_restart_reclaims_with_new_fencing_and_never_replays_old_result` | 旧 attempt 结果被 410 拒绝；新 attempt fencing 递增 |
| 取消请求 | `test_hub_runner_resilience.test_cancel_requested_terminates_step_and_reports_canceled` | 终止子进程树并上报 `canceled` |
| 令牌过期 / 401 快速失败 | `test_ops_fault_matrix.test_expired_token_fails_fast_then_rotated_token_recovers` | 非可重试错误立即上抛，不进入 401 死循环 |
| 凭据轮换写失败 | `test_ops_fault_matrix.test_runner_credential_rotation_write_failure_keeps_previous_token` | 原子写失败不破坏上一份可用凭据 |
| source 端点 401 | `test_ops_fault_matrix.test_source_401_aborts_before_start_and_rejects_result` | 未 start 旧 attempt，结果上报同样被拒 |
| 网络超时 / 重置 / OSError | `test_ops_fault_matrix.test_transport_timeout_and_reset_map_to_retryable_unreachable` | 统一为 `HUB_UNREACHABLE` 且 `retryable=True` |
| 响应体截断（`IncompleteRead`） | `test_ops_fault_matrix.test_truncated_response_body_maps_to_retryable_unreachable` | 统一为可重试传输错误，不再泄漏裸 `http.client` 异常 |
| HTTP 429 / 5xx / 409 / 410 / 4xx | `test_ops_fault_matrix.test_http_status_retryability_matrix` | 429/5xx 可重试；409 冲突；410 终态；4xx 不盲目重试 |
| claim 断网恢复 | `test_hub_runner_resilience.test_run_loop_survives_claim_outage_and_recovers` | 轮询循环不因一次断网退出 |
| claim 429 / 503 重试 | `test_ops_fault_matrix.test_run_loop_retries_http_429_and_503_then_stops` | 按 `poll_seconds` 继续轮询，记录轮次 |
| 制品服务端拒绝 / 超大 / 越界路径 | `test_hub_runner_resilience.test_artifact_*` | 失败码明确，不上传非法路径 |
| 部分制品上传 | `test_hub_runner_resilience.test_partial_artifact_upload_never_reported_as_success` | 已上传部分保留，任务整体失败 |
| 制品 socket reset | `test_ops_fault_matrix.test_artifact_socket_reset_preserves_partial_audit_and_fails_job` | 部分制品 + 日志作为审计证据保留，任务失败 |
| 制品响应非 JSON | `test_ops_fault_matrix.test_artifact_non_json_response_fails_with_bad_response` | `HUB_BAD_RESPONSE`，不伪报成功 |
| 结果回传瞬时失败 | `test_ops_fault_matrix.test_transient_result_delivery_failure_marks_failed_and_never_replays` | 本地标记失败，后续轮询不重放旧结果 |
| 工作区保留策略 | `test_ops_fault_matrix.test_runner_workspace_retention_is_explicit` | 默认删除；`--keep-workspace` 保留；日志仍在服务端 |
| 重复部署 | `test_ops_fault_matrix.test_duplicate_deploy_conflict_then_recovery` | 活动部署冲突 `HUB_ACTIVE_DEPLOYMENT`，终态后可再次部署 |
| 并发重复部署 | `test_ops_fault_matrix.test_concurrent_duplicate_deploys_create_exactly_one` | 两个并发请求恰好一个成功、一个冲突 |
| reconcile 幂等 / 陈旧 CAS | `test_ops_fault_matrix.test_reconcile_preview_apply_and_idempotency` | 预览无副作用；重复观察不递增版本；陈旧版本 409 |
| 回滚预览 / CAS / 非法状态 | `test_ops_fault_matrix.test_rollback_preview_apply_and_stale_cas` | 预览不发 POST；陈旧版本 409；非成功部署不可回滚 |
| 取消预览 / 幂等 / 非法状态 | `test_ops_fault_matrix.test_cancel_preview_apply_idempotency_and_stale_cas` | 重复取消幂等；陈旧版本 409；成功部署不可取消 |
| 部署等待超时 | `test_ops_fault_matrix.test_deployment_wait_timeout_is_reported_as_check_failure` | `timed_out=True`、退出码 1、`phase=check`，不伪报成功 |

### 2.1 本轮发现并修复的真实缺陷

`vision_cli/hub_client.py:request_raw()` 原先只捕获 `URLError` / `TimeoutError` / `socket.timeout` / `OSError`。当服务端已返回 HTTP 200 头、但响应体被截断（代理超时、连接中断、半关闭）时，`http.client.IncompleteRead` 不属于上述类型，会以裸异常逃逸：

- Runner 连续轮询场景下，claim 的截断响应可能直接杀死轮询循环；
- 结果/日志上传的截断响应不会映射为 `HUB_UNREACHABLE`，错误语义不稳定。

修复方式最小：把 `http.client.HTTPException`（含 `IncompleteRead`、`BadStatusLine`）纳入传输异常分支，统一映射为可重试 `HUB_UNREACHABLE`。测试 `test_truncated_response_body_maps_to_retryable_unreachable` 固化了该行为。

---

## 3. 仿真不能证明、必须真机验证的内容

以下项目即使自动化全绿，也不能判定现场就绪：

1. **Windows 权限与会话**：UAC 提权、管理员宿主、UIPI 窗口消息、RDP/多用户会话隔离、计划任务身份。
2. **native 18066 bridge / DLL ABI**：`mvp_bridge.exe`、`MVP_BaseLib.dll`、插件 DLL 与 `bin_win64` 版本必须匹配；仿真不会加载真实 DLL。
3. **MVPlatform 宿主行为**：登录对话框、工程加载、组件启停、许可证、崩溃/重启。
4. **真实相机**：MVS Runtime、GigE 发现、跨网段临时 IP、触发/曝光、取图质量。
5. **真实 PLC / 串口**：波特率、帧格式、超时、回环/真实下位机、TCP 服务端被外部连入。
6. **杀毒 / EDR**：对 `bin_win64`、`.state`、临时目录、hook/注入行为的拦截或隔离。
7. **磁盘满 / 权限拒绝**：部分写入、备份失败、日志不可写时的真实错误路径。
8. **断电 / 断网 / 重启**：宿主、Runner、Hub 租约与 job 状态的跨进程恢复。
9. **长时间运行**：24–72h 内存、句柄、线程、日志与缓冲增长。
10. **真实二进制替换**：当前没有自动替换 `bin_win64` 的实现，部署回退只编排 Release/Job，不会原子还原现场二进制。

---

## 4. 现场检查矩阵

建议按顺序执行；每项都要把 JSON/截图/日志落到独立证据目录（见第 5 节）。表中“通过标准”是**放行条件**，不是建议。

| # | 检查项 | 前置条件 | 命令 / 证据 | 通过标准 | 失败处置 |
|---|---|---|---|---|---|
| 1 | 开发机基线 | Python 3.11、仓库只读依赖齐全 | `python -m vision_cli doctor --json`；`python -m vision_cli onboard --json`；`python -m vision_cli project validate <工程> --strict --json` | 退出码 0；无 `PROJECT_INVALID` / 缺失资源；`doctor` 报告环境路径正确 | 修环境/依赖后再继续，不带病上线 |
| 2 | 工控机部署完整性 | 已安装 `bin_win64`、工程与依赖；未启动宿主 | `project acceptance <工程> --workspace <工作区> --json`；`host status --json`；`host state --json`；`daemon status --json` | acceptance `ok=true`；宿主状态明确（运行/停止）；daemon 状态可解释 | 缺文件/清单不一致则重新部署，不手工删改 |
| 3 | 宿主启停与原生链路 | 工程已就绪；允许 UAC | `host start --project <工程> --run --json`；`host native-state --json`；`host verify --json`；`host stop --json` | 启动成功、工程名一致；原生 18066 在线或 WebApi 回退可用；停止干净 | 记录 `doctor`/`host logs`；bridge 版本不匹配时不得带病验收 |
| 4 | 相机 | MVS Runtime 已装；相机上电 | `cam nic-list --json`；`cam scan --json`；`cam preview --json`；`snap --comp <相机组件> --image <图像属性> --out <证据图>.png --png --json`；`diagnose <工程> --live --json` | 目标相机被发现；预览/取图成功；图像落盘且可打开；诊断无设备错误 | 检查网段/防火墙/网卡独占；必要时 `cam configure` 预览后再 `--apply` |
| 5 | PLC / 串口 / IO | 下位机上电；串口线/网线就绪 | `comm serial-list --json`；`comm serial-test <COMx> --baud <B> --send <帧> --hex --json`；`comm tcp-test <IP> <PORT> --send <帧> --expect <回包> --json`；`comm tcp-listen <PORT> --timeout 15 --reply OK --json`；`comm platform-list --comp <通讯组件> --json`；`comm image-device-status --comp <检测器> --json` | 串口可打开；TCP 握手/收发符合协议；外部可连入监听端口；native 平台/设备状态符合预期 | 记录原始收发字节；确认端口独占、防火墙与 PLC 地址 |
| 6 | Hub 连通与认证 | Hub 地址可达；有用户令牌或账号 | `hub status --check --json`；`hub projects --json`；`hub runners --json` | `health_ready=true`；`identity_ok=true`；令牌类型正确（user/agent/runner 分离） | 401 时重新 `hub auth --apply`；不要复用 Agent/Runner 令牌 |
| 7 | Runner 注册与领取 | Hub 已注册 Runner；现场 token 已保存 | `hub runner-register <name> --platform windows-x64 --label line=<线体> --save --apply --json`；`hub runner-run --once --json`；`hub jobs <repo> --json` | Runner 可见；空队列返回 idle；有任务时成功领取并执行；日志/制品回传完整 | 检查 platform/labels 是否匹配 pipeline；401/410 时轮换 token 后重试 |
| 8 | 部署闭环 | Release 已发布；环境绑定 platform/labels | `hub release-deploy <env> --release <release_id> --apply --wait --download-artifacts <证据目录> --json`；`hub deployment <id> --logs --json`；`hub deployments <env> --json` | 部署 `succeeded`；health_check 通过；日志/制品可下载；环境当前 Release 正确 | 失败时保留 Job 日志/制品；`unknown` 先人工核查，再 `deployment-reconcile --observed ... --apply` |
| 9 | 回滚 / 取消 / 对账 | 至少一个成功部署；或存在排队/运行中部署 | `hub deployment-rollback <id> --apply --json`；`hub deployment-cancel <id> --apply --json`；`hub deployment-reconcile <id> --observed succeeded --apply --json` | 回滚生成新 Deployment 且环境指向上一 Release；取消后状态 `canceled`；对账后状态与现场一致 | 409 表示版本冲突/状态不允许；重新读取最新 Deployment，不盲重放 |
| 10 | 网络故障 | 可物理断网或阻断 Hub 端口 | 断开网络后执行 `hub runner-run --once --json`；恢复后再次执行；`hub job <id> --json`；`history list --json` | 断网时返回可重试 `HUB_UNREACHABLE`，进程不崩溃；恢复后可继续领取；不伪报成功 | 检查代理/DNS/防火墙；持续失败时保留证据并停止自动重试 |
| 11 | UAC / 管理员 | 普通用户会话；已安装宿主 | 普通权限执行 `daemon start`、`host stop --elevate`、`cam nic-set ... --apply`；再以 `VCLI_NO_ELEVATE=1` 复测 | 需要提权时只弹一次 UAC；拒绝提权时返回结构化错误；不出现无限提权循环 | 用管理员会话执行或修正计划任务身份；记录 `WinError 740/5` |
| 12 | 杀毒 / EDR | 现场安全策略已知；可临时加排除项（需审批） | 对 `bin_win64`、`.state`、Runner 工作目录执行两次 `doctor`、`project acceptance`、`hub runner-run --once`；记录 `Get-FileHash` 前后值 | 无文件被隔离/删除；哈希稳定；CLI 不被阻断；性能可接受 | 申请策略排除；不得关闭安全软件作为长期方案 |
| 13 | 多用户 / RDP | 至少两个会话或一个 RDP + 一个本地会话 | 两个会话分别执行 `host status --json`、`daemon status --json`、`state status --json`；同时尝试 `host start` | 单实例/持有进程检查生效；不出现双宿主或状态互相覆盖；错误可读 | 明确“操作会话”和“宿主会话”；避免跨会话操控窗口 |
| 14 | 凭据轮换 | 管理员可重新注册 Runner | 旧 token 执行 `hub runner-run --once`；重新 `hub runner-register ... --save --apply`；新 token 再执行 | 旧 token 401 快速失败；新 token 正常领取；本地 `runner.json` 原子替换 | 轮换失败时保留旧文件；不要手工拼接配置文件 |
| 15 | 24–72h soak | 宿主、相机、PLC、Hub、Runner 全部在线 | 持续运行 `hub runner-run --poll-seconds 5 --max-jobs ...` 或 `daemon start` + `collect start`；每 2–4h 收集 `host status`、`daemon status`、`state status`、`history stats --json`、进程内存/句柄 | 24h 无崩溃、无租约泄漏、无无限重试；内存/句柄无持续单调增长；错误率可解释；72h 为推荐目标 | 出现泄漏或状态漂移即 no-go；保留趋势数据 |
| 16 | 断电 / 断网恢复 | 可安全断电的测试工位；有备份 | soak 中断电/断网后重启；执行 `host status`、`hub job <id>`、`hub deployment <id>`、`hub runner-run --once`；核对现场实际版本 | 不出现伪成功；旧 attempt 结果被拒；新 attempt 重领；环境/Release 指针与现场一致 | 用 `deployment-reconcile` 对账；必要时回滚到已知良好 Release |
| 17 | 磁盘满 | 独立测试卷或配额；可清理 | 将临时目录填至接近满；执行 `project acceptance`、`hub runner-run --once`（含制品上传）、`attr checkpoint`/`project backup`；随后 `state gc --json` | 写入失败为结构化错误；不产生截断文件/半成品；旧备份与凭据不被破坏；`state gc` 可预览回收 | 清理磁盘后重试；禁止在系统盘直接制造满盘 |

> 说明：第 15 项若只做 24h，必须在报告中注明“未完成 72h soak”，不能写成“72h 通过”。

---

## 5. 证据包与采集命令

### 5.1 建议目录

证据统一放在隔离目录（不要写 `bin_win64`，不要提交到版本库）：

```text
.state/evidence/ops-YYYYMMDD_HHMMSS/
├─ env/            doctor.json, onboard.json, versions.txt
├─ project/        validate.json, acceptance.json, resources.json
├─ host/           status.json, state.json, native-state.json, logs.txt
├─ devices/        cam-scan.json, cam-preview.png, comm-serial.json, comm-tcp.json
├─ hub/            status.json, runners.json, jobs.json, deployment.json
├─ faults/         network-loss.json, uac-denied.json, disk-full.json
├─ soak/           status-<time>.json, history-stats.json, process-<time>.txt
└─ notes.md        操作者、时间、工位、工程、Release、结论
```

### 5.2 PowerShell 采集片段（PS 5.1 无 `&&`）

```powershell
$ev = Join-Path ".state\evidence" ("ops-" + (Get-Date -Format "yyyyMMdd_HHmmss"))
New-Item -ItemType Directory -Force (Join-Path $ev "env"), (Join-Path $ev "project"), (Join-Path $ev "host"), (Join-Path $ev "hub") | Out-Null

python -m vision_cli doctor --json       | Set-Content (Join-Path $ev "env\doctor.json") -Encoding utf8
python -m vision_cli onboard --json      | Set-Content (Join-Path $ev "env\onboard.json") -Encoding utf8
python -m vision_cli project validate Demo --strict --json | Set-Content (Join-Path $ev "project\validate.json") -Encoding utf8
python -m vision_cli project acceptance Demo --workspace .state\workspace --json | Set-Content (Join-Path $ev "project\acceptance.json") -Encoding utf8
python -m vision_cli host status --json  | Set-Content (Join-Path $ev "host\status.json") -Encoding utf8
python -m vision_cli host state --json   | Set-Content (Join-Path $ev "host\state.json") -Encoding utf8
python -m vision_cli hub status --check --json | Set-Content (Join-Path $ev "hub\status.json") -Encoding utf8
python -m vision_cli hub runners --json  | Set-Content (Join-Path $ev "hub\runners.json") -Encoding utf8
python -m vision_cli state status --json | Set-Content (Join-Path $ev "env\state-status.json") -Encoding utf8
python -m vision_cli history stats --json | Set-Content (Join-Path $ev "env\history-stats.json") -Encoding utf8
```

每个命令单独检查 `$LASTEXITCODE`：

```powershell
python -m vision_cli doctor --json | Set-Content "$ev\env\doctor.json" -Encoding utf8
if ($LASTEXITCODE -ne 0) { Write-Host "doctor FAILED: $LASTEXITCODE" }
```

### 5.3 审计与保留

- 所有 CLI 调用写入 `<state_dir>/history/events.jsonl`，用 `history list` / `history show <event_id>` / `history stats` 取证。
- Runner 任务日志保存在 Hub 端；本地调试用 `hub runner-run --once --keep-workspace` 保留 attempt 工作区。
- `state status` 查看各状态域占用；`state gc --json` 默认只预览，确认后 `--apply`。
- 默认保留：backups 10、checkpoints 20、shares 5、history 500、tune_runs 20、tune_workspaces 3、evidence 50；`state gc` **不会删除** memos/flows/pin 样本。
- 已安装的 Edge（存在 `current.txt`）在 Daemon / 桌面桥后台每小时自动执行一次保留清理：每日 MVP 日志默认保留 14 天且总量不超过 200 MiB（始终保留当天日志），旧 runtime release 只保留当前及最近 2 个，监测 `samples.db` 按 `samples_max_rows`（默认 200,000）裁剪并执行 WAL checkpoint，超限异步抓图默认保留 30 天；可在 `<state_dir>/retention.json` 覆盖 `interval_s/log_keep_days/log_max_bytes/releases_keep/samples_max_rows/captures_keep_days`。开发目录 `.state` 与原始 `bin_win64/log` 不会被自动清理。
- 现场证据目录应在验收结束后归档，不要依赖 `.state` 长期保存。

---

## 6. Go / No-Go 标准

### 6.1 P0（任一失败即 No-Go）

1. `project validate --strict` 与 `project acceptance` 通过；工作区清单完整。
2. 宿主可启动、登录、加载目标工程、停止；无重复宿主。
3. native 18066 或明确可用的 WebApi 回退；`host native-state` / `diagnose --live` 通过。
4. 目标相机发现、预览、取图成功；图像可打开且尺寸/内容合理。
5. PLC/串口/TCP 收发符合协议；外部连接可建立。
6. Hub 认证、Runner 注册/领取、Job 日志与制品回传可用。
7. Release 部署、health_check、回滚、取消、对账在真机至少各成功一次。
8. 断网/断电/磁盘满/401 场景**不伪报成功**、不崩溃、不产生半成品文件。
9. 审计证据完整（命令 JSON、日志、错误码、时间、操作者）。
10. 24h soak 通过（推荐 72h）；无持续内存/句柄/线程增长，无租约泄漏。

### 6.2 Conditional（可带条件放行）

- native 18066 不可用但 WebApi 回退覆盖当前工程所需全部属性/取图能力：需列出未覆盖能力并由现场负责人签字。
- 真实二进制替换尚未实现：只批准“构建 + health_check + 人工替换/回退”的流程，不宣称自动部署替换。
- 杀毒/EDR 需要排除项：批准临时排除策略并记录策略编号与到期时间。
- 72h soak 未完成但 24h 通过：标注风险，限定上线窗口，补齐后转正式放行。

### 6.3 No-Go（禁止上线）

- `bin_win64` / DLL / bridge 版本不匹配且无匹配版本。
- 需要频繁 UAC 弹窗或非管理员无法稳定运行。
- 杀毒软件持续隔离/删除运行文件或阻断 CLI。
- 部署失败后无法回滚到已知良好 Release，或环境指针与现场不一致。
- 任何场景出现“失败被上报为成功”“旧 attempt 覆盖新 attempt”“部分制品被当成完整制品”。
- 无审计证据或无法复现问题。

### 6.4 签字字段

```text
工位/线体:            __________
工程 / Commit / Release: __________
工控机编号 / Windows 版本: __________
相机 / PLC / 串口型号:  __________
执行人 / 复核人:        __________
开始 / 结束时间:        __________
24h/72h soak:         通过 / 未完成
结论:                 GO / CONDITIONAL / NO-GO
遗留风险与负责人:       __________
```

---

## 7. 已知限制与后续工作

1. **native 18066 bridge / DLL 版本匹配**
   - `mvp_bridge.exe` 必须与现场 `MVP_BaseLib.dll`、插件 DLL 和 MVPlatform 版本匹配。
   - 仿真只验证 Python 侧错误处理，不加载真实 DLL。
   - 若 bridge 不可用，WebApi 回退可能不覆盖全部属性、Shape 或取图路径；需在真机逐项列出缺口。

2. **尚无真实部署替换**
   - `hub release-deploy` 编排的是 `.hub/deploy.json` 步骤 + `health_check`，不是对运行中 `bin_win64` 的原子替换。
   - `deployment-rollback` 创建新的回滚 Deployment；现场二进制/配置的备份与还原仍需人工或外部脚本保证。
   - 因此本手册只对“构建产物、部署编排、健康检查、状态对账”背书，不对“零停机二进制替换”背书。

3. **凭据轮换是手工流程**
   - 当前没有 refresh token 或自动轮换；Runner 收到 401/410 后快速失败，需要管理员重新注册并 `--save`。
   - 轮换写文件是原子的；写失败保留旧凭据，但旧凭据若已被服务端吊销，Runner 会持续快速失败，直到人工更新。

4. **重试是固定间隔，不是指数退避**
   - `claim` 重试间隔由 `--poll-seconds` 决定；心跳间隔由 `--heartbeat-seconds` 决定。
   - 终态错误（401/403/404/409/410 等）不重试；429/5xx/网络错误才继续轮询。
   - 现场应根据 Hub 容量设置间隔，避免故障时形成请求风暴。

5. **制品上传是单次、无断点续传**
   - 部分制品会保留在 Hub 作为审计证据，但任务整体失败，不自动续传。
   - 大制品接近 100 MiB 上限时应拆分或在 pipeline 内压缩。

6. **状态保留有默认上限**
   - `state gc` 默认保留有限数量的 backups/checkpoints/shares/history/tune_runs/tune_workspaces/evidence。
   - 长期审计需要把关键证据导出到独立归档，而不是依赖 `.state` 无限增长。

7. **本轮仿真不覆盖**
   - Windows UAC/EDR 真实拦截、RDP 会话切换、计划任务身份、驱动级相机/PLC 异常、真实断电时序、文件系统配额/满盘行为。
   - 这些项目必须按第 4 节矩阵在工控机上完成，不能以单测通过替代。

---

## 8. 复现与回归

```powershell
# 本轮新增故障矩阵
python -m unittest discover -s tests -p "test_ops_fault_matrix.py" -v

# 既有 Runner 韧性与 Job/部署闭环
python -m unittest discover -s tests -p "test_hub_runner_resilience.py" -v
python -m unittest discover -s tests -p "test_hub_runner_and_jobs.py" -v

# Hub 客户端 / 域契约回归
python -m unittest discover -s tests -p "test_hub_domain.py" -v
python -m unittest discover -s tests -p "test_hub_commit_batching.py" -v
```

自动化全绿只表示“协议与故障处理逻辑在隔离环境中成立”；**GO 判定仍以第 4 节真机证据和第 6 节签字为准**。
