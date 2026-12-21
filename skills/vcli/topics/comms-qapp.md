# Topic: Communications (`PCP` / `PLC` / Serial / Socket) & `MVP_QApp`

Distilled from `MVP-PCP联调配置手册` and `<bin_dir>/文档/Qapp/`.

## 0. Pre-Launch Link Self-Test (`vcli comm` & `vcli cam`)
- `cam nic-list --json` preserves Chinese aliases. Quote the exact `interface` value, including spaces, and compare `previous[].index` in the `cam nic-set` preview.
- Check local COM port existence & exclusive lock before opening MVPlatform:
  `python -m vision_cli comm serial-list --json`
  `python -m vision_cli comm serial-test COM8 --baud 9600 --send "PING" --json`
- Test TCP reachability / temporary server listen before starting MVP:
  `python -m vision_cli comm tcp-test 192.168.1.50 502 --send "01 03" --hex --json`
  `python -m vision_cli comm tcp-listen 6000 --reply "OK" --json`
- Field GigE camera identification & IP/name provisioning (`cam scan` -> `cam preview` -> `cam configure --apply`):
  `python -m vision_cli cam scan --json`
  `python -m vision_cli cam preview --json`
  `python -m vision_cli cam configure --serial <SN> --ip 192.168.1.21 --name CamTop [--bind-project <proj> --comp <CamComp>] --apply --json`

## 1. Upstream -> Control -> Output Sequencing (Critical)
- **Never fire `结果综合` in parallel to both a controller script and `PCP平台接口组件`**, because PCP may read stale properties before the controller finishes updating them.
- Correct chain: `检测结果综合` -> `结果控制器/脚本组件 (update output attrs)` -> `WritePCP trigger` -> `PCP平台接口组件` reads attrs & writes serial/bus.

## 2. `PCP平台接口组件` Configuration Rules
- Companion XML (`组件描述文件`, e.g. `PCP平台接口组件-5.xml`, UTF-8 inside project directory) defines `<输出槽位>`, `<输入槽位>`, and `<属性映射>`. Empty path = zero slots; XML changes require closing & reopening MVPlatform.
- Key component properties:
  - `下位机地址`: virtual/physical COM port (e.g. `COM8`, paired with `VirPCP\VirQt.exe` / PLC).
  - `连接下位机`: must be `true` to connect.
  - `显示PCP信息`: set `true` while debugging so lower-machine read/write errors surface in logs (`host logs --errors`).
- Look up exact `ConfigRulePCP.xml` / `ConfigRulePLC16.xml` / `ConfigRuleComm.xml` definitions or CHM pages via:
  `python -m vision_cli doc search PCP --json` / `python -m vision_cli doc show <CommComp> --json`.

## 3. `MVP_QApp` Operator UI Bindings
- `diagnose <project>` generates stage probes and `qapp_bindings` (`output_display_lines`, `editable_param_lines`) matching real WebApi keys:
  - Camera heartbeat: `<Cam>.发送帧数`
  - Detector pass/time: `<Det>.是否合格`, `<Det>.总处理时间`
  - Aggregator counters: `<Agg>.检测总数`, `<Agg>.不合格数` (Note: `合格数` does NOT exist natively; compute from `检测总数 - 不合格数`).
- Offline UI script validation runs against `QAppSimulator.exe` before live deployment.
