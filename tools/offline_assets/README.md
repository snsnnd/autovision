# 离线安装包放置目录（可选）

若目标工控机处于**无外网的车间局域网**或弱网环境，可在执行 `tools\build_ipc_bundle.ps1` 打包前，将以下官方离线安装包放入本目录，打包脚本会自动一并打入 `AutoVision-Edge-Bundle.zip`：

1. **Win32-OpenSSH 离线安装包（推荐，约 6 MB）**
   - 文件名匹配：`OpenSSH-Win64*.msi`
   - 来源：GitHub `PowerShell/Win32-OpenSSH` Releases
   - 作用：无外网时替代 Windows 在线 `Add-WindowsCapability`，自动安装 `OpenSSH Client + Server`。

2. **Visual C++ 2015-2022 Redistributable x64（按需，约 24 MB）**
   - 文件名：`vc_redist.x64.exe`
   - 作用：防止极简版 Windows / LTSC 工控机缺少 `vcruntime140.dll`。

> 注意：Python、Node.js、React 与 QtWebEngine 均已由 PyInstaller 打入 `vision_client\` 目录，**无需**在此处放置 Python 或 Node 安装包。
