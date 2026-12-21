# 外挂小工具插件目录

把每个小工具做成一个子目录（包含 `plugin.json` 和入口脚本），即可被 `vcli plugin ...` 和 AutoVision Edge「现场小工具」自动发现，不需要修改 CLI/Edge 源码。

- 插件：`firewall/`（防火墙状态/快速关闭/恢复）、`quick-autostart/`（HKCU Run 自启项）
- 完整清单、参数 schema、Python/命令运行协议、安全门禁与防火墙/串口/TCP 示例：见 `docs/cli/plugins.md`

快速命令：

```powershell
python -m vision_cli plugin list
python -m vision_cli plugin validate
python -m vision_cli plugin run firewall.status --json
```

## 发布/安装到 Hub 插件市场

```powershell
vcli plugin publish .\plugins\firewall --apply --json
vcli plugin market --json
vcli plugin install firewall --apply --json
vcli plugin update firewall --apply --json
vcli plugin uninstall firewall --apply --json
```

动作可通过 `presentation.window` 选择 `inline`（内嵌表单）、`detached`（Edge 独立窗口 `/plugin-window`）或 `external`（外部原生窗口，仅 command runtime）；`placement` 可加入 `dashboard` 总览快捷工具。

## 当前内置示例插件

- `firewall/`：查看/快速关闭/开启/恢复 Windows 防火墙（`disable` 为高风险 `admin` 动作，关闭前自动保存快照）；
- `quick-autostart/`：查看/添加/移除当前用户 HKCU Run 登录自启项。
