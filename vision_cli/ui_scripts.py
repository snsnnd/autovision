"""Embedded PowerShell helpers used by ``host open --backend powershell`` etc.

The helpers are intentionally returned as *text* so tests can assert on the
Win32 message flow without launching a GUI.  ``powershell_argv`` encodes the
script as UTF-16LE base64 (``-EncodedCommand``), which keeps quoting safe when
it travels through ``session_runner``'s temporary ``.cmd`` wrapper.
"""

from __future__ import annotations

import base64
import shutil


def ps_single_quote(value: str) -> str:
    """Quote ``value`` as a PowerShell single-quoted literal."""
    return "'" + str(value).replace("'", "''") + "'"


def powershell_exe() -> str:
    found = shutil.which("powershell") or shutil.which("powershell.exe")
    return found or "powershell.exe"


def powershell_argv(script: str, *, hidden: bool = True) -> list[str]:
    """Build ``powershell.exe -EncodedCommand`` argv for ``script``."""
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    argv = [powershell_exe(), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass"]
    if hidden:
        argv.extend(["-WindowStyle", "Hidden"])
    argv.extend(["-EncodedCommand", encoded])
    return argv


# ---------------------------------------------------------------------------
# Shared C# P/Invoke layer (compiled by Add-Type inside PowerShell)
# ---------------------------------------------------------------------------

_WIN32_CSHARP = r"""
using System;
using System.Collections.Generic;
using System.Runtime.InteropServices;
using System.Text;

public static class VcliWin32
{
    public delegate bool EnumProc(IntPtr hWnd, IntPtr lParam);

    [DllImport("user32.dll")] public static extern bool EnumWindows(EnumProc cb, IntPtr lp);
    [DllImport("user32.dll")] public static extern bool EnumChildWindows(IntPtr parent, EnumProc cb, IntPtr lp);
    [DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr hWnd, out uint pid);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] public static extern int GetWindowTextW(IntPtr hWnd, StringBuilder sb, int max);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] public static extern int GetClassNameW(IntPtr hWnd, StringBuilder sb, int max);
    [DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr hWnd);
    [DllImport("user32.dll")] public static extern bool IsWindowEnabled(IntPtr hWnd);
    [DllImport("user32.dll")] public static extern IntPtr GetDlgItem(IntPtr hDlg, int id);
    [DllImport("user32.dll")] public static extern int GetDlgCtrlID(IntPtr hWnd);
    [DllImport("user32.dll")] public static extern bool PostMessageW(IntPtr hWnd, uint msg, IntPtr wParam, IntPtr lParam);

    [DllImport("user32.dll", EntryPoint = "SendMessageTimeoutW", CharSet = CharSet.Unicode)]
    public static extern IntPtr SendTextMsg(IntPtr hWnd, uint msg, IntPtr wParam, string lParam, uint flags, uint timeout, out IntPtr result);
    [DllImport("user32.dll", EntryPoint = "SendMessageTimeoutW", CharSet = CharSet.Unicode)]
    public static extern IntPtr SendBufMsg(IntPtr hWnd, uint msg, IntPtr wParam, StringBuilder lParam, uint flags, uint timeout, out IntPtr result);
    [DllImport("user32.dll", EntryPoint = "SendMessageTimeoutW")]
    public static extern IntPtr SendPtrMsg(IntPtr hWnd, uint msg, IntPtr wParam, IntPtr lParam, uint flags, uint timeout, out IntPtr result);

    public static string Text(IntPtr h) { var sb = new StringBuilder(2048); GetWindowTextW(h, sb, sb.Capacity); return sb.ToString(); }
    public static string Cls(IntPtr h) { var sb = new StringBuilder(256); GetClassNameW(h, sb, sb.Capacity); return sb.ToString(); }
    public static int PidOf(IntPtr h) { uint pid; GetWindowThreadProcessId(h, out pid); return (int)pid; }
    public static IntPtr[] Top(int pid) {
        var list = new List<IntPtr>();
        EnumWindows(delegate(IntPtr h, IntPtr l) { if (PidOf(h) == pid) { list.Add(h); } return true; }, IntPtr.Zero);
        return list.ToArray();
    }
    public static IntPtr[] Children(IntPtr parent) {
        var list = new List<IntPtr>();
        EnumChildWindows(parent, delegate(IntPtr h, IntPtr l) { list.Add(h); return true; }, IntPtr.Zero);
        return list.ToArray();
    }
    public static bool SetText(IntPtr h, string text) {
        IntPtr r; return SendTextMsg(h, 0x000C, IntPtr.Zero, text, 2, 3000, out r) != IntPtr.Zero;
    }
    public static string MsgText(IntPtr h) {
        var sb = new StringBuilder(4096); IntPtr r;
        SendBufMsg(h, 0x000D, (IntPtr)sb.Capacity, sb, 2, 3000, out r);
        return sb.ToString();
    }
    public static bool Click(IntPtr h) {
        IntPtr r; return SendPtrMsg(h, 0x00F5, IntPtr.Zero, IntPtr.Zero, 2, 3000, out r) != IntPtr.Zero;
    }
    public static bool PostCommand(IntPtr h, int cmd) {
        return PostMessageW(h, 0x0111, (IntPtr)cmd, IntPtr.Zero);
    }
}
"""


_OPEN_PROJECT_TEMPLATE = r"""
param(
    [int]$ProcessId = __PID__,
    [string]$ProjectText = __PROJECT_TEXT__,
    [string]$ProjectLeaf = __PROJECT_LEAF__,
    [int]$TimeoutSeconds = __TIMEOUT__,
    [bool]$Submit = __SUBMIT__
)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
Add-Type -TypeDefinition @'
__CSHARP__
'@

function Normalize([string]$value) {
    return (($value -replace '&', '') -replace '\s', '').ToLowerInvariant()
}

function Find-Main {
    foreach ($h in [VcliWin32]::Top($ProcessId)) {
        $cls = [VcliWin32]::Cls($h)
        $txt = [VcliWin32]::Text($h)
        if ($cls -ne '#32770' -and $txt -like '*MVPlatform*' -and [VcliWin32]::IsWindowVisible($h)) {
            return $h
        }
    }
    return [IntPtr]::Zero
}

function Find-Login {
    foreach ($h in [VcliWin32]::Top($ProcessId)) {
        $cls = [VcliWin32]::Cls($h)
        $txt = [VcliWin32]::Text($h)
        if ($cls -eq '#32770' -and $txt -like '*登录*' -and [VcliWin32]::IsWindowVisible($h)) {
            return $h
        }
    }
    return [IntPtr]::Zero
}

function Find-Button([IntPtr]$dialog, [string[]]$labels) {
    foreach ($h in [VcliWin32]::Children($dialog)) {
        if ([VcliWin32]::Cls($h) -ne 'Button') { continue }
        if (-not [VcliWin32]::IsWindowVisible($h)) { continue }
        $text = Normalize ([VcliWin32]::Text($h))
        if (-not $text) { continue }
        foreach ($label in $labels) {
            if ($text.Contains((Normalize $label))) { return $h }
        }
    }
    return [IntPtr]::Zero
}

function Click-Confirm([IntPtr]$dialog, [string[]]$labels) {
    $button = Find-Button $dialog $labels
    if ($button -ne [IntPtr]::Zero) { [void][VcliWin32]::Click($button); return $true }
    $item = [VcliWin32]::GetDlgItem($dialog, 1)
    if ($item -ne [IntPtr]::Zero) { [void][VcliWin32]::Click($item); return $true }
    [void][VcliWin32]::PostCommand($dialog, 1)
    return $true
}

function Find-OpenDialog {
    foreach ($h in [VcliWin32]::Top($ProcessId)) {
        if (-not [VcliWin32]::IsWindowVisible($h)) { continue }
        if ([VcliWin32]::Cls($h) -ne '#32770') { continue }
        if ([VcliWin32]::Text($h) -like '*登录*') { continue }
        $edit = [VcliWin32]::GetDlgItem($h, 1045)
        if ($edit -ne [IntPtr]::Zero) { return @($h, $edit) }
        foreach ($child in [VcliWin32]::Children($h)) {
            if ([VcliWin32]::Cls($child) -eq 'Edit' -and [VcliWin32]::IsWindowVisible($child)) {
                return @($h, $child)
            }
        }
    }
    return @([IntPtr]::Zero, [IntPtr]::Zero)
}

function Find-Popup {
    foreach ($h in [VcliWin32]::Top($ProcessId)) {
        if (-not [VcliWin32]::IsWindowVisible($h)) { continue }
        if ([VcliWin32]::Cls($h) -ne '#32770') { continue }
        if ([VcliWin32]::Text($h) -like '*登录*') { continue }
        $hasEdit = $false
        foreach ($child in [VcliWin32]::Children($h)) {
            if ([VcliWin32]::Cls($child) -eq 'Edit' -and [VcliWin32]::IsWindowVisible($child)) { $hasEdit = $true; break }
        }
        if (-not $hasEdit) { return $h }
    }
    return [IntPtr]::Zero
}

function Popup-Text([IntPtr]$dialog) {
    $text = [VcliWin32]::Text($dialog)
    foreach ($child in [VcliWin32]::Children($dialog)) {
        if ([VcliWin32]::Cls($child) -eq 'Static' -and [VcliWin32]::IsWindowVisible($child)) {
            $text = $text + ' ' + [VcliWin32]::Text($child)
        }
    }
    return $text.Trim()
}

$deadline = (Get-Date).AddSeconds([Math]::Max(3, $TimeoutSeconds))
$loginClicked = $false
$loginHwnd = [IntPtr]::Zero
$mainHwnd = [IntPtr]::Zero
$dialog = [IntPtr]::Zero
$posted = $false
$lastPost = Get-Date
$submitted = $false
$loaded = $false
$stage = 'wait_main'
$title = ''
$popupText = ''

while ((Get-Date) -lt $deadline) {
    $login = Find-Login
    if ($login -ne [IntPtr]::Zero -and -not $loginClicked) {
        $loginHwnd = $login
        Click-Confirm $login @('确定', 'OK', '是') | Out-Null
        $loginClicked = $true
        Start-Sleep -Milliseconds 400
        continue
    }

    $main = Find-Main
    if ($main -eq [IntPtr]::Zero) {
        Start-Sleep -Milliseconds 300
        continue
    }
    $mainHwnd = $main
    $currentTitle = [VcliWin32]::Text($main)
    if ($ProjectLeaf -and ($currentTitle -like "*$ProjectLeaf*")) {
        $loaded = $true
        $title = $currentTitle
        $stage = 'already_open'
        break
    }
    if (-not $posted) {
        [void][VcliWin32]::PostCommand($main, 0xE101)
        $posted = $true
        $lastPost = Get-Date
        Start-Sleep -Milliseconds 500
    } elseif ($dialog -eq [IntPtr]::Zero -and ((Get-Date) - $lastPost).TotalSeconds -gt 10) {
        # Retry once if the main frame was still initializing idle handlers.
        [void][VcliWin32]::PostCommand($main, 0xE101)
        $lastPost = Get-Date
    }
    $pair = Find-OpenDialog
    $dialog = $pair[0]
    $edit = $pair[1]
    if ($dialog -eq [IntPtr]::Zero) {
        Start-Sleep -Milliseconds 300
        continue
    }
    if (-not $Submit) {
        [void][VcliWin32]::SetText($edit, $ProjectText)
        $stage = 'dialog_found'
        break
    }
    [void][VcliWin32]::SetText($edit, $ProjectText)
    Start-Sleep -Milliseconds 120
    $readback = [VcliWin32]::MsgText($edit)
    if ($readback.ToLowerInvariant() -ne $ProjectText.ToLowerInvariant()) {
        [void][VcliWin32]::SetText($edit, $ProjectText)
        Start-Sleep -Milliseconds 120
        $readback = [VcliWin32]::MsgText($edit)
    }
    if ($readback.ToLowerInvariant() -ne $ProjectText.ToLowerInvariant()) {
        [Console]::Error.WriteLine("打开工程对话框文件名写入校验失败: expected=$ProjectText actual=$readback")
        $stage = 'text_mismatch'
        break
    }
    Click-Confirm $dialog @('确定', '打开', 'OK') | Out-Null
    $submitted = $true
    $stage = 'submitted'
    break
}

if ($submitted) {
    while ((Get-Date) -lt $deadline) {
        $popup = Find-Popup
        if ($popup -ne [IntPtr]::Zero) {
            $popupText = Popup-Text $popup
            if ($popupText -match '为空|无法打开|不存在|加载失败|打开失败|初始化失败|登录失败') {
                $stage = 'rejected'
                break
            }
        }
        $main = Find-Main
        if ($main -ne [IntPtr]::Zero) {
            $currentTitle = [VcliWin32]::Text($main)
            if ($ProjectLeaf -and ($currentTitle -like "*$ProjectLeaf*")) {
                $loaded = $true
                $title = $currentTitle
                break
            }
        }
        Start-Sleep -Milliseconds 300
    }
    if (-not $title) {
        $main = Find-Main
        if ($main -ne [IntPtr]::Zero) { $title = [VcliWin32]::Text($main) }
    }
}

if ($Submit) {
    $ok = $submitted -and ($stage -ne 'rejected') -and ($stage -ne 'text_mismatch')
} else {
    $ok = ($stage -eq 'dialog_found')
}

$payload = @{
    ok = [bool]$ok
    submitted = [bool]$submitted
    loaded = [bool]$loaded
    stage = $stage
    login_clicked = [bool]$loginClicked
    main_hwnd = $mainHwnd.ToInt64()
    login_hwnd = $loginHwnd.ToInt64()
    dialog_hwnd = $dialog.ToInt64()
    title = $title
    popup_text = $popupText
    project_text = $ProjectText
}
Write-Output (ConvertTo-Json $payload -Compress -Depth 4)
if (-not $ok) { exit 1 }
"""


_SCREENSHOT_TEMPLATE = r"""
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
$out = __OUT__
$bounds = [System.Windows.Forms.SystemInformation]::VirtualScreen
$bitmap = New-Object System.Drawing.Bitmap $bounds.Width, $bounds.Height
try {
    $graphics = [System.Drawing.Graphics]::FromImage($bitmap)
    try {
        $graphics.CopyFromScreen($bounds.Left, $bounds.Top, 0, 0, $bitmap.Size)
    } finally {
        $graphics.Dispose()
    }
    $bitmap.Save($out, [System.Drawing.Imaging.ImageFormat]::Png)
} finally {
    $bitmap.Dispose()
}
Write-Output (ConvertTo-Json @{ ok = $true; out = $out; width = $bounds.Width; height = $bounds.Height } -Compress)
"""


_MODULES_TEMPLATE = r"""
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$process = Get-Process -Id __PID__
$modules = @($process.Modules | ForEach-Object { [pscustomobject]@{ name = $_.ModuleName; path = $_.FileName } })
Write-Output (ConvertTo-Json @{ ok = $true; modules = $modules } -Compress -Depth 4)
"""


def open_project_script(
    *,
    process_id: int,
    project_text: str,
    project_leaf: str,
    timeout_seconds: int = 30,
    submit: bool = True,
) -> str:
    """PowerShell script that confirms 登录, posts WM_COMMAND(0xE101), fills
    ``#32770`` Edit id 1045 with ``project_text`` and submits IDOK."""
    script = _OPEN_PROJECT_TEMPLATE
    script = script.replace("__CSHARP__", _WIN32_CSHARP.strip())
    script = script.replace("__PID__", str(int(process_id)))
    script = script.replace("__PROJECT_TEXT__", ps_single_quote(project_text))
    script = script.replace("__PROJECT_LEAF__", ps_single_quote(project_leaf))
    script = script.replace("__TIMEOUT__", str(int(timeout_seconds)))
    script = script.replace("__SUBMIT__", "$true" if submit else "$false")
    return script


def capture_screenshot_script(out_path: str) -> str:
    """PowerShell script that saves the interactive desktop as PNG."""
    return _SCREENSHOT_TEMPLATE.replace("__OUT__", ps_single_quote(str(out_path)))


def modules_script(*, pid: int) -> str:
    """PowerShell ``Get-Process.Modules`` fallback returning JSON."""
    return _MODULES_TEMPLATE.replace("__PID__", str(int(pid)))


# Convenience aliases used by callers/tests.
screenshot_script = capture_screenshot_script
