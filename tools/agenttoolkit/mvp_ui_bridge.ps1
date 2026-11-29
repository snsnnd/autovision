# mvp_ui_bridge.ps1 - Elevated UI bridge for MVPlatform / PCPlatform / VirQt.
#
# Run once from an elevated PowerShell (UIPI blocks input to elevated GUI apps
# from a normal terminal):
#   Start-Process powershell.exe -Verb RunAs -ArgumentList @(
#     "-NoProfile","-ExecutionPolicy","Bypass","-File",
#     "D:\vision_work\bin_win64\AgentToolkit\mvp_ui_bridge.ps1")
#
# Protocol: caller writes ui_request.json (one JSON object), bridge replies to
# ui_reply.json with the same "id". Use ui_client.py instead of editing files
# by hand. Requests are processed one by one; unknown ids are ignored.
param(
    [string]$Directory = $PSScriptRoot,
    [int]$Minutes = 40
)
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Drawing
Add-Type @'
using System;
using System.Runtime.InteropServices;
using System.Text;
public class BridgeNative {
 public delegate bool EnumProc(IntPtr h, IntPtr p);
 [StructLayout(LayoutKind.Sequential)] public struct RECT { public int Left, Top, Right, Bottom; }
 [DllImport("user32.dll")] public static extern bool SetProcessDPIAware();
 [DllImport("user32.dll")] public static extern bool EnumChildWindows(IntPtr h, EnumProc cb, IntPtr p);
 [DllImport("user32.dll")] public static extern bool EnumWindows(EnumProc cb, IntPtr p);
 [DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr h, out uint p);
 [DllImport("user32.dll", CharSet = CharSet.Unicode)] public static extern int GetWindowText(IntPtr h, StringBuilder b, int n);
 [DllImport("user32.dll", CharSet = CharSet.Unicode)] public static extern int GetClassName(IntPtr h, StringBuilder b, int n);
 [DllImport("user32.dll")] public static extern int GetDlgCtrlID(IntPtr h);
 [DllImport("user32.dll")] public static extern IntPtr GetDlgItem(IntPtr h, int id);
 [DllImport("user32.dll")] public static extern bool GetWindowRect(IntPtr h, out RECT r);
 [DllImport("user32.dll")] public static extern bool GetClientRect(IntPtr h, out RECT r);
 [DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr h);
 [DllImport("user32.dll")] public static extern IntPtr GetMenu(IntPtr h);
 [DllImport("user32.dll")] public static extern int GetMenuItemCount(IntPtr m);
 [DllImport("user32.dll")] public static extern uint GetMenuItemID(IntPtr m, int p);
 [DllImport("user32.dll")] public static extern IntPtr GetSubMenu(IntPtr m, int p);
 [DllImport("user32.dll", CharSet = CharSet.Unicode)] public static extern int GetMenuString(IntPtr m, uint p, StringBuilder b, int n, uint f);
 [DllImport("user32.dll", SetLastError = true)] public static extern IntPtr SendMessageTimeout(IntPtr h, uint m, IntPtr w, IntPtr l, uint f, uint t, out IntPtr r);
 [DllImport("user32.dll", CharSet = CharSet.Unicode)] public static extern IntPtr SendMessage(IntPtr h, uint m, IntPtr w, string s);
 [DllImport("user32.dll")] public static extern bool PostMessage(IntPtr h, uint m, IntPtr w, IntPtr l);
 [DllImport("user32.dll")] public static extern bool PrintWindow(IntPtr h, IntPtr dc, uint f);
 [DllImport("user32.dll")] public static extern bool ShowWindow(IntPtr h, int c);
 [DllImport("user32.dll")] public static extern bool RedrawWindow(IntPtr h, IntPtr r, IntPtr region, uint flags);
 [StructLayout(LayoutKind.Sequential)] public struct POINT { public int X, Y; }
 [DllImport("user32.dll")] public static extern bool SetCursorPos(int x, int y);
 [DllImport("user32.dll")] public static extern bool GetCursorPos(out POINT p);
 [DllImport("user32.dll")] public static extern bool ClientToScreen(IntPtr h, ref POINT p);
 [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr h);
 [DllImport("user32.dll")] public static extern IntPtr GetAncestor(IntPtr h, uint f);
 [DllImport("user32.dll")] public static extern void mouse_event(uint f, int dx, int dy, int d, UIntPtr extra);
}
'@
[void][BridgeNative]::SetProcessDPIAware()

function WindowInfo([IntPtr]$h) {
    $text = New-Object System.Text.StringBuilder 1024
    $class = New-Object System.Text.StringBuilder 256
    [void][BridgeNative]::GetWindowText($h, $text, 1024)
    [void][BridgeNative]::GetClassName($h, $class, 256)
    $r = New-Object BridgeNative+RECT
    [void][BridgeNative]::GetWindowRect($h, [ref]$r)
    return @{ handle = $h.ToInt64(); id = [BridgeNative]::GetDlgCtrlID($h); text = $text.ToString();
              class = $class.ToString(); visible = [BridgeNative]::IsWindowVisible($h);
              rect = @($r.Left, $r.Top, $r.Right, $r.Bottom) }
}

function MenuInfo([IntPtr]$menu) {
    $list = @()
    for ($i = 0; $i -lt [BridgeNative]::GetMenuItemCount($menu); $i++) {
        $b = New-Object System.Text.StringBuilder 256
        [void][BridgeNative]::GetMenuString($menu, $i, $b, 256, 1024)
        $sub = [BridgeNative]::GetSubMenu($menu, $i)
        $list += @{ text = $b.ToString(); id = [BridgeNative]::GetMenuItemID($menu, $i);
                    children = $(if ($sub -ne [IntPtr]::Zero) { @(MenuInfo $sub) } else { @() }) }
    }
    return $list
}

# MainWindowHandle may be 0 (e.g. only modal/dialog windows left); fall back to
# the first visible top-level window of the process.
function Resolve-Window($proc) {
    if ($proc.MainWindowHandle -ne [IntPtr]::Zero) { return $proc.MainWindowHandle }
    $script:cands = @(); $script:pidTarget = $proc.Id
    $cb = [BridgeNative+EnumProc] { param($w, $u)
        $o = [uint32]0
        [void][BridgeNative]::GetWindowThreadProcessId($w, [ref]$o)
        if ($o -eq $script:pidTarget) { $script:cands += (WindowInfo $w) }
        return $true }
    [void][BridgeNative]::EnumWindows($cb, [IntPtr]::Zero)
    $vis = @($script:cands | Where-Object { $_.visible -and ($_.rect[2] - $_.rect[0]) -gt 0 })
    if ($vis.Count -gt 0) { return [IntPtr][long]$vis[0].handle }
    if ($script:cands.Count -gt 0) { return [IntPtr][long]$script:cands[0].handle }
    return [IntPtr]::Zero
}

$request = Join-Path $Directory 'ui_request.json'
$reply = Join-Path $Directory 'ui_reply.json'
$deadline = (Get-Date).AddMinutes($Minutes)
$last = ''
while ((Get-Date) -lt $deadline) {
    if (!(Test-Path $request)) { Start-Sleep -Milliseconds 200; continue }
    try { $cmd = Get-Content -LiteralPath $request -Raw -Encoding UTF8 | ConvertFrom-Json }
    catch { Start-Sleep -Milliseconds 200; continue }
    if ($cmd.id -eq $last) { Start-Sleep -Milliseconds 200; continue }
    $last = $cmd.id
    try {
        if ($cmd.op -eq 'exit') {
            @{ id = $last; status = 'ok'; data = 'bridge exiting' } | ConvertTo-Json |
                Set-Content -LiteralPath $reply -Encoding UTF8
            break
        }
        if ($cmd.process -notin @('MVPlatform', 'PCPlatform', 'VirQt')) { throw 'Process not allowed' }
        $p = Get-Process $cmd.process -ErrorAction Stop | Select-Object -First 1
        $h = Resolve-Window $p
        if ($cmd.handle) {
            $h = [IntPtr][long]$cmd.handle
            $owner = [uint32]0
            [void][BridgeNative]::GetWindowThreadProcessId($h, [ref]$owner)
            if ($owner -ne $p.Id) { throw 'Window does not belong to target process' }
        }
        switch ($cmd.op) {
            'inspect' {
                $script:children = @(); $script:windows = @(); $script:pidTarget = $p.Id
                $cb = [BridgeNative+EnumProc] { param($w, $unused)
                    $script:children += (WindowInfo $w); return $true }
                [void][BridgeNative]::EnumChildWindows($h, $cb, [IntPtr]::Zero)
                $cb2 = [BridgeNative+EnumProc] { param($w, $unused)
                    $owner = [uint32]0
                    [void][BridgeNative]::GetWindowThreadProcessId($w, [ref]$owner)
                    if ($owner -eq $script:pidTarget) { $script:windows += (WindowInfo $w) }
                    return $true }
                [void][BridgeNative]::EnumWindows($cb2, [IntPtr]::Zero)
                $data = @{ main = (WindowInfo $h); children = $script:children;
                           windows = $script:windows; menu = @(MenuInfo ([BridgeNative]::GetMenu($h))) }
            }
            'command' {
                $r = [IntPtr]::Zero
                $sent = [BridgeNative]::SendMessageTimeout($h, 273, [IntPtr][int]$cmd.command, [IntPtr]::Zero, 2, 3000, [ref]$r)
                $data = @{ sent = $sent.ToInt64(); result = $r.ToInt64();
                           error = [Runtime.InteropServices.Marshal]::GetLastWin32Error() }
            }
            'text' {
                if ($cmd.controlId) { $h = [BridgeNative]::GetDlgItem($h, [int]$cmd.controlId) }
                if ($h -eq [IntPtr]::Zero) { throw 'Text target missing' }
                [void][BridgeNative]::SendMessage($h, 12, [IntPtr]::Zero, [string]$cmd.text)
                $data = WindowInfo $h
            }
            'click' {
                if ($cmd.controlId) { $h = [BridgeNative]::GetDlgItem($h, [int]$cmd.controlId) }
                if ($h -eq [IntPtr]::Zero) { throw 'Click target missing' }
                if ($cmd.bm) {
                    # BM_CLICK: reliable for dialog buttons (Yes/No/Cancel etc.)
                    $r = [IntPtr]::Zero
                    $sent = [BridgeNative]::SendMessageTimeout($h, 245, [IntPtr]::Zero, [IntPtr]::Zero, 2, 3000, [ref]$r)
                    $data = @{ handle = $h.ToInt64(); bm = $true; sent = $sent.ToInt64() }
                } elseif ($cmd.real) {
                    # 真实鼠标输入：MFC/CMFCToolBar 只认真实点击，PostMessage 的
                    # WM_LBUTTONDOWN/UP 不会走“按下-抬起”判定，按钮毫无反应（实测）。
                    $r = New-Object BridgeNative+RECT
                    [void][BridgeNative]::GetClientRect($h, [ref]$r)
                    $x = [int](($r.Right - $r.Left) * [double]$cmd.x)
                    $y = [int](($r.Bottom - $r.Top) * [double]$cmd.y)
                    $pt = New-Object BridgeNative+POINT
                    $pt.X = $x; $pt.Y = $y
                    [void][BridgeNative]::ClientToScreen($h, [ref]$pt)
                    $old = New-Object BridgeNative+POINT
                    [void][BridgeNative]::GetCursorPos([ref]$old)
                    $top = [BridgeNative]::GetAncestor($h, 2)   # GA_ROOT
                    [void][BridgeNative]::SetForegroundWindow($top)
                    Start-Sleep -Milliseconds 150
                    [void][BridgeNative]::SetCursorPos($pt.X, $pt.Y)
                    Start-Sleep -Milliseconds 80
                    [BridgeNative]::mouse_event(2, 0, 0, 0, [UIntPtr]::Zero)   # LEFTDOWN
                    Start-Sleep -Milliseconds 50
                    [BridgeNative]::mouse_event(4, 0, 0, 0, [UIntPtr]::Zero)   # LEFTUP
                    Start-Sleep -Milliseconds 120
                    [void][BridgeNative]::SetCursorPos($old.X, $old.Y)
                    $data = @{ handle = $h.ToInt64(); x = $x; y = $y; screenX = $pt.X;
                               screenY = $pt.Y; real = $true }
                } else {
                    $r = New-Object BridgeNative+RECT
                    [void][BridgeNative]::GetClientRect($h, [ref]$r)
                    $x = [int](($r.Right - $r.Left) * [double]$cmd.x)
                    $y = [int](($r.Bottom - $r.Top) * [double]$cmd.y)
                    $xy = [IntPtr](($y -shl 16) -bor ($x -band 65535))
                    [void][BridgeNative]::PostMessage($h, 513, [IntPtr]1, $xy)
                    [void][BridgeNative]::PostMessage($h, 514, [IntPtr]::Zero, $xy)
                    $data = @{ handle = $h.ToInt64(); x = $x; y = $y }
                }
            }
            'screenshot' {
                # Restore + redraw first: PrintWindow on a minimized window is black.
                [void][BridgeNative]::ShowWindow($h, 9)
                [void][BridgeNative]::RedrawWindow($h, [IntPtr]::Zero, [IntPtr]::Zero, 389)
                Start-Sleep -Milliseconds 150
                $r = New-Object BridgeNative+RECT
                [void][BridgeNative]::GetWindowRect($h, [ref]$r)
                $b = New-Object System.Drawing.Bitmap ($r.Right - $r.Left), ($r.Bottom - $r.Top)
                $g = [System.Drawing.Graphics]::FromImage($b)
                $dc = $g.GetHdc()
                [void][BridgeNative]::PrintWindow($h, $dc, 2)
                $g.ReleaseHdc($dc)
                $file = Join-Path $Directory ([string]$cmd.filename)
                $b.Save($file, [System.Drawing.Imaging.ImageFormat]::Png)
                $g.Dispose(); $b.Dispose()
                $data = @{ path = $file }
            }
            'restore' {
                [void][BridgeNative]::ShowWindow($h, 9)
                [void][BridgeNative]::RedrawWindow($h, [IntPtr]::Zero, [IntPtr]::Zero, 389)
                $data = WindowInfo $h
            }
            'close' {
                [void][BridgeNative]::PostMessage($h, 16, [IntPtr]::Zero, [IntPtr]::Zero)
                $data = 'close requested'
            }
            default { throw 'Unknown operation' }
        }
        @{ id = $last; status = 'ok'; data = $data } | ConvertTo-Json -Depth 12 |
            Set-Content -LiteralPath $reply -Encoding UTF8
    } catch {
        @{ id = $last; status = 'error'; error = $_.Exception.Message } |
            ConvertTo-Json | Set-Content -LiteralPath $reply -Encoding UTF8
    }
    Start-Sleep -Milliseconds 150
}
