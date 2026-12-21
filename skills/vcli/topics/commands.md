# Vision CLI Skill 命令索引（自动生成）

> 由 `vision_cli/command_registry.py` 的 `COMMAND_REGISTRY` 自动生成，请勿手工编辑。
> 重新生成：`python scripts/generate_command_index.py --write --target all`
> 共 252 个 operation；这里只保留 Command/Operation/Effect/Summary，完整 capability 请用 `python -m vision_cli skill list --commands --json` 按需过滤。

| Command | Operation | Effect | Summary |
|---|---|---|---|
| `algo add` | `algo.add` | `applied_to_disk` | 向检测器挂载算法工具并配置参数/链接 |
| `algo auto-tune` | `algo.auto_tune` | `dynamic` | 在常驻 native session 中按多种搜索策略调参（顺序/自适应/多保真度）；默认仅预览 |
| `algo bench` | `algo.bench` | `applied_to_disk` | 通过原生 MVP_BaseLib 无头沙盒毫秒级批跑单个内置算子并导出渲染图 |
| `algo info` | `algo.info` | `none` | 查看算法默认参数、LinkAttr、CHM 文档与在线 schema |
| `algo list` | `algo.list` | `none` | 按组件库或类别列出 MVP 内置视觉算法工具 |
| `algo live-tune` | `algo.live_tune` | `dynamic` | 在运行中的宿主上搜索组件参数（默认仅预览；--confirm-live 才写入并先 checkpoint） |
| `algo template-attach` | `algo.template_attach` | `applied_to_disk` | 将 .mem 模板写入工程同名目录并同步 XML <模板列表>/<Pt0-模板图像>（默认预览，加 --apply 落盘） |
| `algo template-inspect` | `algo.template_inspect` | `applied_to_disk` | 解码 MVPlatform 二进制 .mem 模板协议并可选导出预览 PNG |
| `algo template-make` | `algo.template_make` | `applied_to_disk` | 生成 shape(双平面掩码) 或 ncc(多帧对齐平均+降噪) .mem 模板 |
| `algo tune-runs compare` | `algo.tune_runs_compare` | `none` | 对比两次 tune 运行记录的参数/目标/指标/最佳结果差异 |
| `algo tune-runs list` | `algo.tune_runs_list` | `none` | 列出 <state_dir>/tune_runs 下的运行记录摘要（支持 --kind/--limit） |
| `algo tune-runs report` | `algo.tune_runs_report` | `applied_to_disk` | 生成单次 tune 运行的 Markdown/JSON 报告（--out 原子写文件） |
| `algo tune-runs show` | `algo.tune_runs_show` | `none` | 查看单次 tune 运行记录的 manifest 与 report（支持 --compact） |
| `algo tune-runs trend` | `algo.tune_runs_trend` | `none` | 按时间顺序汇总 tune 运行趋势并给出相邻运行简单增量 |
| `attr checkpoint` | `attr.checkpoint` | `applied_to_disk` | 调参前保存组件在线属性快照，支持后续一键回滚 |
| `attr checkpoint-del` | `attr.checkpoint_del` | `applied_to_disk` | 删除指定检查点或按 --keep-last 保留最近 N 个（默认预览） |
| `attr checkpoint-list` | `attr.checkpoint_list` | `none` | 列出已保存的在线参数检查点 |
| `attr cmd` | `attr.cmd` | `dynamic` | 调用 WebApi execute-cmd-json 并自动二次解包响应 JSON |
| `attr get` | `attr.get` | `none` | 读取在线属性值 |
| `attr info` | `attr.info` | `none` | 读取在线组件属性 schema |
| `attr list` | `attr.list` | `none` | 列出在线组件 |
| `attr rollback` | `attr.rollback` | `conditional` | 从在线参数检查点一键写回恢复并严格校验 |
| `attr sample` | `attr.sample` | `applied_to_disk` | 连续采样多个不同处理帧的运行时属性（优先 --shm 原子零撕裂，或回退计数/轮询） |
| `attr set` | `attr.set` | `conditional` | 写入在线属性并读回校验 |
| `automation list` | `automation.list` | `none` | 列出已配置的自动跟随规则（只读） |
| `automation validate` | `automation.validate` | `none` | 校验自动跟随规则文件（只读） |
| `buffer baseline-del` | `buffer.baseline_del` | `applied_to_disk` | 删除工程黄金样本基线配置（默认预览，加 --apply 生效） |
| `buffer baseline-run` | `buffer.baseline_run` | `conditional` | 执行黄金样本回归：校验历史退化与期望目标达标情况 |
| `buffer baseline-set` | `buffer.baseline_set` | `applied_to_disk` | 建立黄金样本回归基线与期望目标值（默认预览，加 --apply 落盘） |
| `buffer baseline-show` | `buffer.baseline_show` | `none` | 查看工程黄金样本回归基线与期望目标配置 |
| `buffer collage` | `buffer.collage` | `applied_to_disk` | 将多张缓存样本图拼接成带 OK/NG 状态角标的网格对比图 PNG |
| `buffer ingest` | `buffer.ingest` | `applied_to_disk` | 手动导入一张图像及指标到工程缓冲区 |
| `buffer list` | `buffer.list` | `none` | 列出指定工程环形缓冲区中的样本记录 |
| `buffer pin` | `buffer.pin` | `applied_to_disk` | 锁定指定样本，确保环形淘汰永不删除 |
| `buffer projects` | `buffer.projects` | `none` | 列出全部已有采样缓冲区的工程 |
| `buffer prune` | `buffer.prune` | `applied_to_disk` | 收紧缓冲区容量或清理未锁定旧样本（默认预览，加 --apply 落盘） |
| `buffer replay` | `buffer.replay` | `conditional` | 导出缓存原图至隔离目录并可选调用离线 host eval 验证（绝不改生产工程） |
| `buffer show` | `buffer.show` | `none` | 查看单条缓存样本的完整字段与文件校验状态 |
| `buffer unpin` | `buffer.unpin` | `applied_to_disk` | 解除样本锁定（重新纳入容量淘汰候选） |
| `cam configure` | `cam.configure` | `conditional` | 设置 GigE 相机静态 IPv4 + 重命名，并可选回写工程 XML |
| `cam native-status` | `cam.native_status` | `none` | 通过原生 18066/运行态读取相机连接、触发与设备状态 |
| `cam nic-list` | `cam.nic_list` | `none` | 列出本机 IPv4 网卡及网段信息 |
| `cam nic-set` | `cam.nic_set` | `conditional` | 设置工控机指定网卡静态 IPv4（默认预览，--apply 执行并按需提权） |
| `cam para-check` | `cam.para_check` | `conditional` | 逐项探测参数描述文件 NodeName 是否被当前 GigE 相机支持（默认只读，--apply --prune 删除不支持行） |
| `cam preview` | `cam.preview` | `conditional` | 对在线 GigE 相机拍照保存预览图（跨网段自动临时协商同网段 IP） |
| `cam scan` | `cam.scan` | `none` | 广播枚举局域网全部 MVS GigE 相机（支持跨网段发现） |
| `cam trigger-restore` | `cam.trigger_restore` | `applied_to_host_runtime` | 恢复已保存的相机触发/曝光/增益快照（默认预览，--apply 严格回写校验） |
| `cam trigger-save` | `cam.trigger_save` | `applied_to_disk` | 备份保存运行态相机触发/曝光/增益参数快照 |
| `catalog list` | `catalog.list` | `none` | 列出可用组件/工具/脚本类型（支持分类与精简汇总） |
| `catalog native-refresh` | `catalog.native_refresh` | `applied_to_disk` | 通过原生内核探测并刷新 native_catalog_cache.json |
| `catalog show` | `catalog.show` | `none` | 查看指定类型的属性、槽位与模板工程 |
| `collect once` | `collect.once` | `conditional` | 立即在本地执行一次非阻塞混合采集周期（不启常驻进程） |
| `collect start` | `collect.start` | `conditional` | 在常驻 daemon 中启动后台混合采集任务 |
| `collect status` | `collect.status` | `none` | 查看常驻采集任务队列与缓冲统计 |
| `collect stop` | `collect.stop` | `conditional` | 停止指定或全部后台采集任务 |
| `comm image-device-status` | `comm.image_device_status` | `none` | 通过 native CHECKIMGDEVICESTATUS(201) 查询设备是否运行 |
| `comm platform-attrs` | `comm.platform_attrs` | `none` | 通过 native PCP_GETATTRLIST(303) 列出选中平台的属性名 |
| `comm platform-list` | `comm.platform_list` | `none` | 通过 native PCP_GETCOMLIST(302) 列出通讯组件内的平台名 |
| `comm serial-list` | `comm.serial_list` | `none` | 列出本机所有 COM 串口及占用可用状态 |
| `comm serial-test` | `comm.serial_test` | `conditional` | 测试串口打开/参数配置及可选收发回环或下位机应答 |
| `comm tcp-listen` | `comm.tcp_listen` | `conditional` | 临时 TCP 服务端监听探测（验证外部设备/PLC 能否连入本机） |
| `comm tcp-test` | `comm.tcp_test` | `conditional` | TCP 客户端连接握手测试及可选一发一收探测 |
| `comm xml-data` | `comm.xml_data` | `none` | 通过 native IOD_GETXMLDATA(300) 读取 IO/通讯组件的 XML 描述 |
| `comm xml-set` | `comm.xml_set` | `applied_to_host_runtime` | 预览/写入 IO XML（IOD_SETXMLDATA 301；默认预览，--apply 落运行态并读回） |
| `comp add` | `comp.add` | `applied_to_disk` | 新增组件实例 |
| `comp del` | `comp.del` | `applied_to_disk` | 删除组件实例 |
| `comp get` | `comp.get` | `none` | 读取离线组件属性值 |
| `comp info` | `comp.info` | `none` | 查看组件全部属性与子槽位 |
| `comp link` | `comp.link` | `applied_to_disk` | 设置或清除离线属性链接 <LinkAttr> |
| `comp list` | `comp.list` | `none` | 列出组件 |
| `comp move` | `comp.move` | `applied_to_disk` | 修改组件画布坐标框 |
| `comp set` | `comp.set` | `applied_to_disk` | 修改离线组件属性值 |
| `daemon exec` | `daemon.exec` | `dynamic` | 通过已运行的常驻 daemon 进程内执行子命令 |
| `daemon install-autostart` | `daemon.install_autostart` | `conditional` | 注册 Windows 开机最高权限自启计划任务（默认预览，加 --apply 生效） |
| `daemon run` | `daemon.run` | `conditional` | 在前台运行常驻 daemon（适合桌面终端/计划任务托管） |
| `daemon start` | `daemon.start` | `conditional` | 在后台拉起 vision_cli 常驻 daemon（幂等） |
| `daemon status` | `daemon.status` | `none` | 查看常驻 daemon 运行状态与后台采集任务 |
| `daemon stop` | `daemon.stop` | `conditional` | 优雅停止全部后台采集任务并关闭 daemon |
| `daemon uninstall-autostart` | `daemon.uninstall_autostart` | `conditional` | 卸载 Windows 开机自启计划任务（默认预览，加 --apply 生效） |
| `diagnose` | `diagnose` | `none` | 四段式工程健康检查、监控探测与日志故障定位 |
| `doc search` | `doc.search` | `none` | 按关键词搜索 CHM 目录与本地开发文档 |
| `doc show` | `doc.show` | `none` | 按标题/组件名读取清洗后的帮助文档（自动聚合 CHM 目录子页并支持分页） |
| `doctor` | `doctor` | `applied_to_disk` | 检查运行环境、DLL 与工程持有进程（支持 --repair-webapi） |
| `doctor session` | `doctor.session` | `none` | 只读诊断当前用户会话/完整性级别/窗口站/OpenSSH/宿主是否同会话 |
| `edge-update` | `edge-update.run` | `dynamic` | 按清单校验并切换 AutoVision Edge 版本化运行包（默认预览；--apply 才下载替换；--restart 延迟重启客户端） |
| `env inventory` | `env.inventory` | `none` | 只读扫描 MVP 部署目录，按 project/dependencies/machine_config/evidence/unknown 生成环境清单 |
| `env plan` | `env.plan` | `none` | 读取环境清单并生成恢复计划（只读，不复制文件） |
| `env restore` | `env.restore` | `applied_to_disk` | 按环境清单恢复 project/dependencies/machine_config 到隔离目录（默认预览，加 --apply 复制） |
| `experiment dataset build` | `experiment.dataset_build` | `applied_to_disk` | 从图片构建 manifest，可选分层 split 与原子写出 |
| `experiment dataset coverage` | `experiment.dataset_coverage` | `none` | 标签/split/元数据分层覆盖度与不平衡报告 |
| `experiment dataset leakage` | `experiment.dataset_leakage` | `none` | 检测跨 split/路径的 SHA-256 泄漏 |
| `experiment dataset split` | `experiment.dataset_split` | `applied_to_disk` | 对已有 manifest 做确定性分层 split |
| `experiment dataset validate` | `experiment.dataset_validate` | `none` | 校验 manifest 路径、大小、哈希与重复 |
| `experiment decision` | `experiment.decision` | `none` | 对一次 tune run 给出显著性/风险/部署结论（不推荐下一步实验） |
| `experiment drift` | `experiment.drift` | `none` | 比较基线 profile 与近期样本，输出漂移判定 |
| `experiment lineage` | `experiment.lineage` | `none` | 查看 study 的 trial 血缘/环/悬空父节点 |
| `experiment study create` | `experiment.study_create` | `applied_to_disk` | 创建 study（项目/算法/数据集/环境/代码血缘） |
| `experiment study list` | `experiment.study_list` | `none` | 列出 study |
| `experiment study show` | `experiment.study_show` | `none` | 查看单个 study |
| `experiment study update` | `experiment.study_update` | `applied_to_disk` | 更新 study 可变字段 |
| `experiment transfer` | `experiment.transfer` | `none` | 比较 sandbox/isolated 与 live tune run 的迁移一致性 |
| `experiment trial add` | `experiment.trial_add` | `applied_to_disk` | 新增 trial（可关联 tune run） |
| `experiment trial link` | `experiment.trial_link` | `applied_to_disk` | 把已有 tune run 关联到 trial |
| `experiment trial list` | `experiment.trial_list` | `none` | 列出 study 的 trial |
| `experiment trigger evaluate` | `experiment.trigger_evaluate` | `applied_to_disk` | 根据近期 buffer/collect records 评估并记录 retune/dataset 触发 |
| `experiment trigger list` | `experiment.trigger_list` | `none` | 列出已记录的触发 |
| `flow cancel` | `flow.cancel` | `applied_to_disk` | 将非终态 flow run 标记为 cancelled（不终止正在执行的进程） |
| `flow delete` | `flow.delete` | `applied_to_disk` | 删除指定 flow 宏 |
| `flow inspect` | `flow.inspect` | `none` | 查看指定 flow run 的持久化记录与步骤结果 |
| `flow list` | `flow.list` | `none` | 列出已保存的 flow 宏 |
| `flow plan` | `flow.plan` | `none` | 生成展开后的执行计划和副作用摘要，不执行任何步骤 |
| `flow resume` | `flow.resume` | `dynamic` | 恢复 paused 的 flow run：从 next_step 继续且不重跑已完成步骤 |
| `flow run` | `flow.run` | `dynamic` | 按任意 JSON 步骤序列连续执行多个 vision_cli 命令 |
| `flow runs` | `flow.runs` | `none` | 按更新时间倒序列出最近 flow run 摘要 |
| `flow save` | `flow.save` | `applied_to_disk` | 校验并保存自定义 flow 宏到 <state_dir>/flows/ |
| `flow show` | `flow.show` | `none` | 查看指定 flow 宏定义 |
| `flow validate` | `flow.validate` | `none` | 只校验 flow 结构、引用、参数和副作用声明，不执行任何步骤 |
| `history clear` | `history.clear` | `applied_to_disk` | 按保留数量清理旧使用记录（默认预览，加 --apply 生效） |
| `history list` | `history.list` | `none` | 按时间倒序列出最近 CLI 调用与变更记录 |
| `history show` | `history.show` | `none` | 查看单条 event_id 详情或整条 flow trace_id 时间线 |
| `history stats` | `history.stats` | `none` | 统计 CLI 频次、错误率、耗时与输出字节画像 |
| `host cfg get` | `host.cfg.get` | `none` | 读取 cfg |
| `host cfg set` | `host.cfg.set` | `applied_to_disk` | 写入 cfg |
| `host eval` | `host.eval` | `conditional` | 单命令闭环评测：启动运行 -> 多帧采样汇总 -> 抓图 -> 停止 |
| `host exec-session` | `host.exec_session` | `conditional` | 在交互会话中通过临时计划任务执行命令（默认预览，加 --apply 生效） |
| `host login` | `host.login` | `conditional` | 确认运行中 MVPlatform 的启动登录对话框 |
| `host logs` | `host.logs` | `none` | 读取并解码 GBK 平台运行日志 |
| `host modules` | `host.modules` | `none` | 列出宿主进程已加载模块（诊断 Com_dll 工厂加载失败） |
| `host native-open` | `host.native_open` | `conditional` | 通过 当前工程名称 打开/切换工程并读回校验 |
| `host native-path` | `host.native_path` | `none` | 通过 COMMANAGER_GETPATHINFO(209) 读取 app/工程/子牌号目录 |
| `host native-save` | `host.native_save` | `conditional` | 通过 保存当前工程 保存并校验文件（默认当前工程名） |
| `host native-start` | `host.native_start` | `conditional` | 通过 启停开关 启动工程并校验工作状态 |
| `host native-state` | `host.native_state` | `none` | 通过 native 18066 读取当前工程/工作状态/组件列表 |
| `host native-stop` | `host.native_stop` | `conditional` | 通过 启停开关 停止工程并校验工作状态 |
| `host open` | `host.open` | `conditional` | 向运行中的 MVPlatform 发送打开工程指令并校验加载 |
| `host screenshot` | `host.screenshot` | `applied_to_disk` | 抓取交互桌面 PNG；跨会话时通过计划任务在目标会话执行 |
| `host start` | `host.start` | `conditional` | 启动宿主并支持后台无焦点/隐藏运行 |
| `host state` | `host.state` | `none` | 汇总宿主进程、WebApi、当前工程、工作状态与待固化计划 |
| `host status` | `host.status` | `none` | 查询当前 exe 对应的宿主进程状态 |
| `host stop` | `host.stop` | `conditional` | 优雅停止宿主并自动固化待写入的属性计划 |
| `host verify` | `host.verify` | `none` | 核验宿主进程、工程身份、WebApi 与组件树 |
| `host windows` | `host.windows` | `none` | 枚举宿主或指定 PID 的顶层窗口（只读诊断） |
| `hub assemble` | `hub.assemble` | `applied_to_disk` | 将已拉取的工程和运行时组合成隔离 Workspace（默认预览，加 --apply 落盘） |
| `hub auth` | `hub.auth` | `conditional` | 配置 Hub 地址、登录或绑定默认工程/依赖仓库（默认预览，加 --apply 落盘） |
| `hub deploy` | `hub.deploy` | `conditional` | 触发远端现场部署 Job（默认预览，加 --apply 入队，可选 --wait 拉取回执） |
| `hub deployment` | `hub.deployment` | `applied_to_disk` | 查询或等待单个 Deployment 状态、关联 Job 日志与制品 |
| `hub deployment-cancel` | `hub.deployment_cancel` | `conditional` | 取消排队或运行中的部署（默认预览，加 --apply 生效） |
| `hub deployment-reconcile` | `hub.deployment_reconcile` | `conditional` | 对账处于 unknown 状态的部署（默认预览，加 --apply 生效） |
| `hub deployment-rollback` | `hub.deployment_rollback` | `conditional` | 从已成功部署回滚到环境上一版本（默认预览，加 --apply 生效） |
| `hub deployments` | `hub.deployments` | `none` | 列出环境的部署历史 |
| `hub deps-publish` | `hub.deps_publish` | `conditional` | 上传公共 Com_dll 依赖到 Hub 附件库并更新 deps-manifest.json（默认预览，加 --apply 生效） |
| `hub deps-sync` | `hub.deps_sync` | `applied_to_disk` | 检查并从 Hub 公共依赖仓库同步缺失的 Com_dll（默认预览，加 --apply 落盘） |
| `hub env-create` | `hub.env_create` | `conditional` | 创建 Hub 部署环境并绑定目标 platform/labels（默认预览，加 --apply 生效） |
| `hub env-delete` | `hub.env_delete` | `conditional` | 删除 Hub 部署环境（默认预览，加 --apply 生效） |
| `hub env-update` | `hub.env_update` | `conditional` | 更新 Hub 部署环境配置/状态（CAS 保护，默认预览，加 --apply 生效） |
| `hub envs` | `hub.envs` | `none` | 列出 Hub 部署环境 |
| `hub field-deploy` | `hub.field_deploy` | `applied_to_disk` | 在现场导入解压后的工程包、校验资源并产出部署报告（默认预览，加 --apply 生效） |
| `hub field-diagnose` | `hub.field_diagnose` | `conditional` | 在现场收集工程诊断、缓冲 NG 拼图与基线摘要到输出目录 |
| `hub job` | `hub.job` | `applied_to_disk` | 查询或等待单个 Job 状态、日志与制品 |
| `hub job-cancel` | `hub.job_cancel` | `conditional` | 取消排队或运行中的 Job（默认预览，加 --apply 请求取消） |
| `hub jobs` | `hub.jobs` | `none` | 列出仓库关联的 Hub Job |
| `hub knowledge-page` | `hub.knowledge_page` | `none` | 读取 Hub 知识库指定 Markdown 页面 |
| `hub knowledge-tree` | `hub.knowledge_tree` | `none` | 列出指定 Hub 仓库的知识库目录 |
| `hub projects` | `hub.projects` | `none` | 列出可访问的 Hub 工程 |
| `hub publish` | `hub.publish` | `conditional` | 将本地视觉工程按标准结构打包发布到 Hub（可选 --env-root 清单；默认预览，加 --apply 提交） |
| `hub pull` | `hub.pull` | `applied_to_disk` | 从 Hub 拉取视觉工程、核对依赖并导入本地工作区（默认预览，加 --apply 落盘） |
| `hub release-deploy` | `hub.release_deploy` | `conditional` | 将不可变 Release 部署到指定环境（执行 .hub/deploy.json + health_check） |
| `hub release-publish` | `hub.release_publish` | `conditional` | 从已成功的 build Job 创建不可变 Release 快照（默认预览，加 --apply 生效） |
| `hub release-rollout` | `hub.release_rollout` | `conditional` | 将 Release 批量部署到匹配的 Hub 环境（默认预览，加 --apply 入队，可选 --wait） |
| `hub releases` | `hub.releases` | `none` | 列出仓库下的 Release 发布快照 |
| `hub remote-diagnose` | `hub.remote_diagnose` | `conditional` | 触发远端现场健康诊断与 NG 拼图采集 Job（默认预览，加 --apply 入队） |
| `hub repos` | `hub.repos` | `none` | 列出 Hub 仓库 |
| `hub runner-delete` | `hub.runner_delete` | `conditional` | 永久删除已停用且无运行中任务的 Hub Runner（默认预览，加 --apply 生效） |
| `hub runner-register` | `hub.runner_register` | `conditional` | 注册现场 Runner 并可选保存 hub_runner_* 凭据（默认预览，加 --apply 生效） |
| `hub runner-restore` | `hub.runner_restore` | `conditional` | 将 disabled 的 Hub Runner 恢复为 ready（默认预览，加 --apply 生效） |
| `hub runner-run` | `hub.runner_run` | `dynamic` | 在现场工控机运行机器级 Option A Hub Runner；支持多实例注册表、任务实例路由与 --default-instance |
| `hub runner-update` | `hub.runner_update` | `conditional` | 更新 Hub Runner 名称/平台/标签/最大并发/状态（If-Match CAS，默认预览，加 --apply 生效） |
| `hub runners` | `hub.runners` | `none` | 列出已注册的 Hub Runner（需管理员） |
| `hub runtime-publish` | `hub.runtime_publish` | `conditional` | 上传显式运行时制品包（默认预览，加 --apply 提交） |
| `hub runtime-pull` | `hub.runtime_pull` | `applied_to_disk` | 拉取运行时制品到隔离目录（默认预览，加 --apply 落盘） |
| `hub search` | `hub.search` | `none` | 检索 Hub `.hub/knowledge/` 知识库（支持单仓或跨仓聚合） |
| `hub ssh` | `hub.ssh` | `dynamic` | 通过 Hub 短期证书打开环境 SSH 会话（--print 仅打印命令，--dry-run 仅展示计划） |
| `hub status` | `hub.status` | `none` | 查看本地 Hub 配置并可选探测远端健康与身份状态 |
| `memo del` | `memo.del` | `applied_to_disk` | 删除一条经验笔记（默认预览，加 --apply 生效） |
| `memo list` | `memo.list` | `none` | 检索经验笔记（默认同时包含置顶全局笔记） |
| `memo set` | `memo.set` | `applied_to_disk` | 记录或更新一条经验笔记（支持宏观/中观/微观分层 scope，传 --key 时幂等覆盖） |
| `memo show` | `memo.show` | `none` | 查看单条经验笔记详情 |
| `memo triggers-set` | `memo.triggers_set` | `applied_to_disk` | 自定义各分层 memo 自动提示触发命令（默认预览，加 --apply 生效） |
| `memo triggers-show` | `memo.triggers_show` | `none` | 查看默认及自定义的宏观/中观/微观 memo 自动透出触发规则 |
| `onboard` | `onboard` | `none` | Agent 首轮自举：环境/宿主/缓冲区态势 + 规则与可执行工作流剧本 |
| `plugin install` | `plugin.install` | `applied_to_disk` | 从 Hub 插件市场安装插件（默认预览，加 --apply 下载解压） |
| `plugin list` | `plugin.list` | `none` | 列出外挂插件及可用小工具动作（只读） |
| `plugin market` | `plugin.market` | `none` | 浏览 Hub 插件市场列表（只读） |
| `plugin publish` | `plugin.publish` | `conditional` | 打包本地插件目录并发布到 Hub 插件市场（默认预览，加 --apply 上传） |
| `plugin run` | `plugin.run` | `dynamic` | 执行外挂插件动作（mutating 动作必须显式 --apply） |
| `plugin show` | `plugin.show` | `none` | 查看外挂插件/动作的说明、参数与危险级别（只读） |
| `plugin uninstall` | `plugin.uninstall` | `applied_to_disk` | 卸载本地插件目录（默认预览，加 --apply 删除） |
| `plugin update` | `plugin.update` | `applied_to_disk` | 从 Hub 插件市场更新已安装插件（默认预览，加 --apply 替换） |
| `plugin validate` | `plugin.validate` | `none` | 校验外挂插件清单与入口（只读） |
| `project acceptance` | `project.acceptance` | `none` | 只读验收工程、工作区和可选运行时，不启动或停止宿主 |
| `project backup` | `project.backup` | `applied_to_disk` | 备份工程 XML 及指纹到 state/backups |
| `project blueprint-apply` | `project.blueprint_apply` | `applied_to_disk` | 声明式工程蓝图编译（自动 DAG 排版+正交连线+校验，加 --apply 落盘） |
| `project blueprint-export` | `project.blueprint_export` | `applied_to_disk` | 将已有工程 XML 反译为声明式蓝图 JSON |
| `project brief` | `project.brief` | `applied_to_disk` | 生成本地工程交接与上手简报（融合拓扑/参数/经验笔记/最近历史） |
| `project delete` | `project.delete` | `applied_to_disk` | 安全删除工程 XML（删除前自动备份） |
| `project diff` | `project.diff` | `none` | 语义对比两个工程（库/组件/工具/属性/链接/路由） |
| `project info` | `project.info` | `none` | 查看工程结构总览 |
| `project list` | `project.list` | `none` | 列出所有工程及校验状态 |
| `project new` | `project.new` | `applied_to_disk` | 从零新建最小工程或从模板复制（默认纯原生内核，不再强制挂载 WebApi） |
| `project rename` | `project.rename` | `applied_to_disk` | 安全重命名工程 XML（含严格校验与原件备份） |
| `project resources` | `project.resources` | `none` | 检查工程显式库与输入资源文件 |
| `project restore` | `project.restore` | `applied_to_disk` | 从备份目录或 XML 恢复工程（自动先备份现有文件） |
| `project share` | `project.share` | `applied_to_disk` | 导出便携工程分享包（XML+伴生脚本/.mem+蓝图+经验笔记+历史+BRIEF.md） |
| `project share-import` | `project.share_import` | `applied_to_disk` | 校验并导入分享工程包（含伴生脚本/.mem与经验笔记，默认预览） |
| `project sync` | `project.sync` | `applied_to_disk` | 按 JSON 声明计划单事务搭建/修改工程 |
| `project validate` | `project.validate` | `none` | 校验工程结构、连线一致性与可选外部资源 |
| `recipe` | `recipe` | `dynamic` | 按场景获取可直接执行的最小 CLI 工作流配方，可导出/执行为 flow |
| `remote ssh-bootstrap` | `remote.ssh_bootstrap` | `dynamic` | 检测并按需安装 Windows OpenSSH（默认预览；--apply 需管理员；默认仅 client） |
| `route check` | `route.check` | `none` | 校验路由与连线一致性 |
| `route clear` | `route.clear` | `applied_to_disk` | 清空发送槽路由及对应连线 |
| `route list` | `route.list` | `none` | 列出路由与连线 |
| `route set` | `route.set` | `applied_to_disk` | 设置发送槽路由并可选同步连线 |
| `route slot-add` | `route.slot_add` | `applied_to_disk` | 为组件扩容接收槽位（如检测结果综合多路输入） |
| `route trace` | `route.trace` | `none` | 沿槽位路由向上追踪目标算法/检测器的真实图像源；多候选明确报 ambiguity |
| `script bench` | `script.bench` | `applied_to_disk` | 基于参数矩阵/扫描或缓存图像路径批量执行 MVPScriptTest 离线回归 |
| `script list` | `script.list` | `none` | 列出 Com_dll 与工程目录下的 .c 脚本 |
| `script read` | `script.read` | `none` | 按 GBK/UTF-8 自动解码读取 .c 脚本源码 |
| `script scaffold` | `script.scaffold` | `applied_to_disk` | 生成符合 MVPScriptTest ABI 与 GBK 规范的 C 脚本骨架及可选 .ui 双件套（默认预览，加 --apply 落盘） |
| `script test` | `script.test` | `applied_to_disk` | 调用 MVPScriptTest.exe 对 .c 脚本进行离线编译、重定位与回调仿真 |
| `script ui-bind` | `script.ui_bind` | `applied_to_disk` | 为既有 C 脚本或声明生成/校验 <factory>.ui 并挂载 f_mainFrame.ui 工具栏按钮（默认预览） |
| `script write` | `script.write` | `applied_to_disk` | 在工程子目录下安全写入/更新 .c 脚本（默认 GBK + 预编译校验） |
| `skill context` | `skill.context` | `none` | 动态扫描当前可用算法、宿主与目标工程摘要 |
| `skill list` | `skill.list` | `none` | 显示 L1 精简索引与可按需展开的 topic 列表 |
| `skill show` | `skill.show` | `none` | 按需读取指定 topic 的 L2 详细指南 |
| `snap` | `snap` | `applied_to_disk` | 同步采图与指标快照 |
| `state gc` | `state.gc` | `applied_to_disk` | 按保留策略回收过期 backups/checkpoints/shares/history/tune_runs/tune_workspaces/evidence（默认预览，不删 memos/flows/pin样本） |
| `state status` | `state.status` | `none` | 汇总 `.state` 各目录文件数与体积占用 |
| `tool add` | `tool.add` | `applied_to_disk` | 向检测器挂载新工具 |
| `tool del` | `tool.del` | `applied_to_disk` | 从检测器摘除工具（默认同时清理无引用的孤立工具节点） |
| `tool info` | `tool.info` | `none` | 查看工具属性 |
| `tool list` | `tool.list` | `none` | 列出检测器工具链 |
| `tool move` | `tool.move` | `applied_to_disk` | 调整工具在检测器中的执行顺序 |
| `tool set` | `tool.set` | `applied_to_disk` | 单个或批量修改工具参数 |
| `ui` | `ui.launch` | `conditional` | 启动 AutoVision IPC Edge 桌面控制台（PySide6 WebEngine） |
| `upgrade` | `upgrade.run` | `dynamic` | 从本地 zip 或 Hub Release 下载并执行中断安全的 vcli 升级（默认预览；--apply 需管理员） |
| `watch run` | `watch.run` | `applied_to_disk` | 前台循环监视工程变化，供 daemon/Runner 托管；支持 --once/--max-scans，Ctrl-C 优雅退出 |
| `watch scan` | `watch.scan` | `applied_to_disk` | 执行一次外部变更扫描并写出 before/after 快照、diff 与 external.change 事件（mutating） |
| `watch status` | `watch.status` | `none` | 只读查看外部工程变更哨兵的 baseline 与最近事件（不写盘） |
| `workspace create` | `workspace.create` | `applied_to_disk` | 创建本地目录副本，默认预览；--apply 才复制 |
| `workspace plan` | `workspace.plan` | `none` | 只读生成本地目录复制计划（不写盘） |
| `workspace status` | `workspace.status` | `none` | 只读查看工作区清单状态（不访问 Hub 或宿主） |
| `workspace verify` | `workspace.verify` | `none` | 只读核对工作区清单和文件 SHA-256（非宿主验证） |
