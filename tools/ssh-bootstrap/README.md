# Hub SSH CA Bootstrap（Windows / Linux）

本目录提供把工控机（目标机）接入 Hub 短期 SSH 证书体系的最小引导脚本：

- `bootstrap-windows.ps1`：Windows OpenSSH Server 引导脚本；
- `bootstrap-linux.sh`：可选的 Linux 对应实现；
- 本文档：CA 公钥获取、防火墙/Tailscale 建议、验证、回滚和安全注意事项。

脚本只修改目标机。它们不改 Hub、不改 `D:\vision_work\bin_win64`，也不改本仓库的 `vision_cli` 代码。

## 1. 工作原理

两个脚本都会维护同一个带标记的块，并把块放在 `sshd_config` 的**最前面**：

```text
# BEGIN HUB SSH CA MANAGED BLOCK
PubkeyAuthentication yes
PasswordAuthentication no
TrustedUserCAKeys C:/ProgramData/ssh/hub_ca.pub
AuthorizedPrincipalsFile C:/ProgramData/ssh/hub_principals
Port 22
# END HUB SSH CA MANAGED BLOCK
```

如传入 `-BindAddress`（Linux 为 `--bind-address`），块中再增加：

```text
ListenAddress <地址>
```

要点：

- OpenSSH 对大多数全局选项采用“第一个获得的值”。放在最前面可避免旧配置或后面的 `Match` 块让安全选项失效。
- 该块由 `# BEGIN HUB SSH CA MANAGED BLOCK` / `# END HUB SSH CA MANAGED BLOCK` 标记，重复执行时会先移除旧块再写入，不会重复追加。
- Windows 上托管文件为：
  - `C:\ProgramData\ssh\hub_ca.pub`
  - `C:\ProgramData\ssh\hub_principals`
  - 修改前备份 `sshd_config` 为 `sshd_config.bak.<时间戳>`；
  - CA 文件取消 ACL 继承，只保留 SYSTEM（读取）和 Administrators（完全控制）两条 ACE。
- Linux 上对应文件为 `/etc/ssh/hub_ca.pub`、`/etc/ssh/hub_principals`，权限 `0600`、属主 `root:root`。
- Windows 脚本写入后用 `sshd -T -f <config>` 校验；校验失败会自动恢复备份并报错。
- Linux 脚本写入后用 `sshd -t -f <config>` 校验；失败会自动恢复备份。
- 校验通过后：Windows 重启 `sshd` 服务；Linux 执行 `systemctl reload sshd`（或 `ssh` / `service` 等价方式）。

> 注意：`PasswordAuthentication no` 会关闭密码登录。执行前请确认已有可用的证书或公钥登录方式，并保留控制台/IPMI/物理恢复手段，避免把自己锁在机器外。

## 2. 获取 Hub CA 公钥

由 Hub 管理端导出 CA 公钥，任选一种方式：

```powershell
hub-admin ssh-ca public --key .\hub_ca.pub
```

或直接调用 Hub API：

```bash
curl -fsS \
  -H "Authorization: Bearer $HUB_TOKEN" \
  https://hub.example.com/api/v1/ssh/ca \
  -o hub_ca.pub
```

检查导出的文件确实是一个公钥：

```powershell
ssh-keygen -l -f .\hub_ca.pub
```

输出应显示指纹和密钥类型（例如 `ED25519`）。`-CaPublicKey` 既可以传这个文件路径，也可以直接传一行公钥文本：

```powershell
-CaPublicKey 'ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAA... hub-ca'
```

不要从目标机导出或保存 CA 私钥。目标机只需要 CA 公钥。

## 3. Windows 使用

在目标机上以**管理员身份**打开 PowerShell。建议先 `-DryRun`：

```powershell
Set-Location D:\vision_work\harness\tools\ssh-bootstrap

powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\bootstrap-windows.ps1 `
  -CaPublicKey C:\temp\hub_ca.pub `
  -Principal vision `
  -Port 22 `
  -BindAddress 100.64.0.10 `
  -DryRun
```

确认预览后再执行。缺少 OpenSSH.Server 时，必须显式传 `-Install`：

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\bootstrap-windows.ps1 `
  -CaPublicKey C:\temp\hub_ca.pub `
  -Principal vision `
  -Port 22 `
  -BindAddress 100.64.0.10 `
  -Install
```

如果机器已经安装 OpenSSH.Server，可以去掉 `-Install`：

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\bootstrap-windows.ps1 `
  -CaPublicKey C:\temp\hub_ca.pub `
  -Principal vision
```

参数：

| 参数 | 默认值 | 说明 |
| --- | --- | --- |
| `-CaPublicKey` | 必填 | Hub CA 公钥文本，或公钥文件路径 |
| `-Principal` | `vision` | 写入 authorized principals 文件的证书 principal |
| `-Port` | `22` | 写入 `Port`，默认 22 |
| `-BindAddress` | 不设置 | 可选 `ListenAddress`；不传则不在块中写地址 |
| `-DryRun` | 关闭 | 只打印将写入的文件、ACL 和命令，不落盘、不改服务 |
| `-Install` | 关闭 | 未安装时调用 `Add-WindowsCapability -Online -Name OpenSSH.Server~~~~0.0.1.0` |

执行前还需确认：

- `-Principal` 对应的 Windows 本地账户存在，并且该账户允许 SSH 登录；
- 目标机已有可用的恢复通道；
- 防火墙只允许管理网/VPN 访问 SSH 端口（见第 5 节）；
- 若还没初始化过 OpenSSH，脚本在 `-Install` 模式下会先启动一次 `sshd` 以生成 `sshd_config` 和主机密钥，然后立即写入配置并重启服务。

脚本成功后会打印客户端验证命令，形如：

```text
ssh -i key -o CertificateFile=cert vision@host
ssh-keygen -L -f cert
```

把 `key` / `cert` 替换为 Hub 签发的短期私钥和证书路径。

## 4. 验证短期证书登录

### 4.1 客户端检查证书

```powershell
ssh-keygen -L -f .\cert
```

重点确认：

- `Type` 是用户证书（`ssh-ed25519-cert-v01@openssh.com` 等）；
- `Principals` 包含脚本里的 `vision`；
- `Valid` 时间范围符合预期；
- `Signing CA` 的指纹与 Hub CA 公钥一致。

连接：

```powershell
ssh -i .\key `
  -o CertificateFile=.\cert `
  -o IdentitiesOnly=yes `
  -p 22 `
  vision@<host>
```

需要排错时加 `-vvv`。客户端应显示正在提供证书，而不是只提供普通公钥。

### 4.2 服务端检查有效配置

```powershell
& "$env:WINDIR\System32\OpenSSH\sshd.exe" `
  -T -f C:\ProgramData\ssh\sshd_config |
  Select-String '^(port|listenaddress|pubkeyauthentication|passwordauthentication|trustedusercakeys|authorizedprincipalsfile) '
```

应能看到：

```text
pubkeyauthentication yes
passwordauthentication no
trustedusercakeys C:/ProgramData/ssh/hub_ca.pub
authorizedprincipalsfile C:/ProgramData/ssh/hub_principals
port 22
```

检查 CA 文件 ACL：

```powershell
icacls C:\ProgramData\ssh\hub_ca.pub
```

除 SYSTEM 和 Administrators 外，不应出现其他账户或组的访问 ACE。

检查规则/日志（若该日志已启用）：

```powershell
Get-WinEvent -ListLog *OpenSSH* -ErrorAction SilentlyContinue
Get-WinEvent -LogName 'OpenSSH/Operational' -MaxEvents 50 -ErrorAction SilentlyContinue
```

### 4.3 Windows OpenSSH 证书支持确认

Windows 10 1809+、Windows 11、Windows Server 2019/2022 自带 OpenSSH 使用上游 OpenSSH 代码，支持 `TrustedUserCAKeys` 和 `AuthorizedPrincipalsFile`。仍建议在目标机上实测：

```powershell
Get-WindowsCapability -Online -Name OpenSSH.Server~~~~0.0.1.0
(Get-Item "$env:WINDIR\System32\OpenSSH\sshd.exe").VersionInfo.FileVersion
```

再用 `sshd -T`（上面的命令）确认选项被接受。不同 Windows 版本自带的 OpenSSH 版本不同，较老的 Win32-OpenSSH 可能存在以下差异：

- 部分旧版本不支持 `sshd -T`，或 `-T` 输出不完整；
- `__PROGRAMDATA__` 在 `AuthorizedPrincipalsFile` 中的展开行为不一致，因此本脚本统一使用绝对路径 `C:/ProgramData/...`；
- 域账户的 `DOMAIN\user` / `DOMAIN\\user` principal 匹配可能失败，建议使用普通本地账户名作为 principal；
- 某些旧版本对证书/principal 的组合存在缺陷。脚本在 `sshd -T` 失败时会恢复备份，不会把不可用配置留在磁盘上。

如果版本过旧或 `sshd -T` 不支持，建议通过 Windows Optional Component 更新 OpenSSH Server，或手工安装较新的 Win32-OpenSSH，然后重新运行脚本。

## 5. 防火墙与 Tailscale 建议

脚本**不修改防火墙**。`Add-WindowsCapability` 安装 OpenSSH Server 时通常会自动创建名为 `OpenSSH-Server-In-TCP` 的入站规则，但它往往范围较宽，必须收紧或替换。

查看现有规则：

```powershell
Get-NetFirewallRule -Name OpenSSH-Server-In-TCP -ErrorAction SilentlyContinue
Get-NetFirewallRule -DisplayName '*OpenSSH*'
```

推荐原则：

1. **不要对公网暴露 22 端口。** 只允许 Hub 所在管理网、堡垒机或 Tailscale 网段。
2. 用 `-BindAddress` 绑定到管理网/Tailscale 地址；不绑定时会监听所有接口，安全性完全依赖防火墙。
3. 修改 `-Port` 时，防火墙规则也要使用相同端口。
4. Tailscale 场景优先使用 tailnet IP，并在 Tailscale ACL 中限制哪些节点可以访问目标机的 SSH 端口。

示例：只允许 Tailscale 的 CGNAT 地址段访问 22：

```powershell
New-NetFirewallRule `
  -DisplayName 'OpenSSH server (management only)' `
  -Direction Inbound `
  -Action Allow `
  -Protocol TCP `
  -LocalPort 22 `
  -RemoteAddress 100.64.0.0/10
```

如确认已有更宽的规则，可在新规则验证后禁用旧规则：

```powershell
Disable-NetFirewallRule -Name OpenSSH-Server-In-TCP
```

Tailscale 地址获取：

```powershell
tailscale ip -4
```

然后把该地址传给脚本：

```powershell
-BindAddress 100.64.0.10
```

注意 Tailscale 适配器在不同机器上可能被 Windows 标记为不同网络配置文件；按实际环境验证防火墙规则是否命中。不要把 Tailscale ACL 配置成允许 `*` 访问 SSH。

## 6. 回滚

### 6.1 自动回滚

Windows 脚本在写入后执行 `sshd -T`。如果校验失败，会自动把 `sshd_config.bak.<时间戳>` 复制回 `sshd_config` 并报错。此时服务尚未重启，运行时配置通常仍是修改前的版本。

Linux 脚本在 `sshd -t` 失败时也会把备份复制回去。

### 6.2 Windows 手工回滚

```powershell
$sshDir = Join-Path $env:ProgramData 'ssh'
$backup = Get-ChildItem $sshDir -Filter 'sshd_config.bak.*' |
  Sort-Object LastWriteTime -Descending |
  Select-Object -First 1

Copy-Item $backup.FullName (Join-Path $sshDir 'sshd_config') -Force
Restart-Service sshd
```

回滚配置后，`hub_ca.pub` / `hub_principals` 已不再被配置引用。如需清理：

```powershell
Remove-Item (Join-Path $env:ProgramData 'ssh\hub_ca.pub') -Force -ErrorAction SilentlyContinue
Remove-Item (Join-Path $env:ProgramData 'ssh\hub_principals') -Force -ErrorAction SilentlyContinue
Restart-Service sshd
```

保留备份直到确认新配置稳定。备份文件本身包含旧的 SSH 配置，也应按敏感文件保护。

### 6.3 Linux 手工回滚

```bash
cp -a /etc/ssh/sshd_config.bak.<时间戳> /etc/ssh/sshd_config
sshd -t
systemctl reload sshd
```

如果已经被锁在机器外，只能通过控制台、IPMI、云厂商串口或系统恢复方式处理。因此不要在没有恢复通道的情况下远程执行本脚本。

## 7. 安全注意事项

- **保护 Hub CA 私钥。** 任何持有 CA 私钥的人都能为目标机签发登录证书。短期证书降低暴露时间，但不能替代对 CA 私钥的保护。
- **不要把 SSH 暴露到公网。** 使用管理网、堡垒机或 Tailscale，并在防火墙/Tailscale ACL 层限制来源。
- **保留最小账户集合。** 本脚本按需求使用一个全局 authorized principals 文件。该文件对所有本地账户生效：证书中的 principal 只要出现在该文件中，就可能被用于登录任何存在且允许登录的本地账户。因此目标机应使用专用账户、删除不必要账户，并限制这些账户的权限和 shell/命令能力。
  - 若需要严格的“证书 principal 只能登录同名账户”模型，应把 `AuthorizedPrincipalsFile` 改为按用户路径（例如 `C:/ProgramData/ssh/hub_principals/%u`），再为每个目标账户单独写 principal 文件；当前脚本没有实现这一模型。
- **`PasswordAuthentication no` 在 Windows 上关闭密码登录。** Microsoft 文档说明 Windows OpenSSH 仅提供 `password` 和 `publickey` 两种认证方法，且内置版本不支持 `KbdInteractiveAuthentication` 指令，因此不要在 Windows 上照搬 Linux 的 `KbdInteractiveAuthentication no` 写法（旧版/精简版可能导致 `sshd -T` 失败）。Linux 等其他 OpenSSH 版本若启用了 PAM/keyboard-interactive，需要单独评估。
- **现有公钥入口仍然有效。** `PubkeyAuthentication yes` 不禁用已有的 `authorized_keys`。应同时审计用户目录和 `administrators_authorized_keys`。
- 可在另一台主机上执行以下检查，确认密码认证被拒绝（预期返回 `Permission denied (publickey)`）：
  ```bash
  ssh -o PreferredAuthentications=password \
      -o PubkeyAuthentication=no \
      vision@<host>
  ```
- **限制 CA 文件权限。** 脚本只保留 SYSTEM 和 Administrators 的 ACE，避免普通用户篡改受信任 CA。
- **Host key 也要验证。** 首次连接时核对主机指纹，避免中间人攻击。可在客户端配置 `StrictHostKeyChecking=accept-new` 或预置 `known_hosts`。
- **证书短 TTL + 可审计。** 使用短有效期证书并记录 Hub 签发、目标机登录日志；发现 CA 泄露时应立即停止签发并更换 CA 公钥。
- **不要在目标机安装 Hub 私钥或管理令牌。** 本脚本只接收 CA 公钥。

## 8. Linux 脚本

`bootstrap-linux.sh` 是可选实现，要求 root 运行（`--dry-run` 除外）：

```bash
chmod +x bootstrap-linux.sh

sudo ./bootstrap-linux.sh \
  --ca-public-key ./hub_ca.pub \
  --principal vision \
  --port 22 \
  --bind-address 100.64.0.10 \
  --dry-run

sudo ./bootstrap-linux.sh \
  --ca-public-key ./hub_ca.pub \
  --principal vision \
  --port 22 \
  --bind-address 100.64.0.10
```

它执行相同的托管块写入、`sshd -t` 校验和失败回滚，然后 reload sshd。它不会安装 OpenSSH 软件包，也不会修改防火墙。

## 9. 已知限制

- `-Install` 依赖 Windows Optional Component（Windows 10 1809+/Server 2019+）。旧系统或精简系统可能没有 `Get-WindowsCapability` / `Add-WindowsCapability`，需要先手工安装 OpenSSH Server。
- 新安装的 OpenSSH 可能要到 `sshd` 首次启动后才生成主机密钥和 `sshd_config`。脚本在显式 `-Install` 时会启动一次服务来完成初始化，然后写入 CA 配置并重启；如果没有 `-Install` 且配置文件缺失，脚本会报错而不会擅自启动服务。
- 不同 Win32-OpenSSH 版本对 `sshd -T`、`__PROGRAMDATA__`、域 principal 的支持存在差异，见第 4.3 节。
- `sshd` 服务的运行账号和 ACL 要求随 Windows/OpenSSH 版本变化。脚本按需求只给 `hub_ca.pub` / `hub_principals` 授予 SYSTEM 和 Administrators；若服务启动或证书认证失败，先用 `sc qc sshd` 查看 `SERVICE_START_NAME`，再按目标版本官方文档检查 `C:\ProgramData\ssh` 的 ACL。
- 当前脚本使用单个全局 `hub_principals`，不是按本地用户区分的 principal 文件；安全影响见第 7 节。
- 脚本不管理证书吊销列表（KRL），不负责签发/轮换 Hub CA，不修改防火墙，也不把 `sshd` 设置为自动启动。需要时另行配置：
  ```powershell
  Set-Service -Name sshd -StartupType Automatic
  ```
- Linux 脚本假定系统提供 `sshd -t` 以及 systemd 或 SysV `service` 的 reload 能力。
- 脚本只做语法和配置有效性校验，不能替代真实的证书登录端到端测试。

## 10. 参考

- [OpenSSH `sshd_config(5)`](https://man.openbsd.org/sshd_config)：`TrustedUserCAKeys`、`AuthorizedPrincipalsFile`、证书认证语义。
- [Microsoft Learn: Install OpenSSH for Windows](https://learn.microsoft.com/en-us/windows-server/administration/openssh/openssh_install_firstuse)。
- [Microsoft Learn: OpenSSH Server configuration for Windows](https://learn.microsoft.com/en-us/windows-server/administration/openssh/openssh-server-configuration)：认证方法、`AuthorizedKeysFile` 和 Windows 特有限制。
- [Win32-OpenSSH issue #1055](https://github.com/PowerShell/Win32-OpenSSH/issues/1055)：域 principal、`__PROGRAMDATA__` 与绝对路径相关问题。
- [Win32-OpenSSH issue #882](https://github.com/PowerShell/Win32-OpenSSH/issues/882)：旧版本 SSH CA 行为差异。
- [Win32-OpenSSH releases](https://github.com/PowerShell/Win32-OpenSSH/releases)：不同 Windows 版本 OpenSSH 能力差异。
