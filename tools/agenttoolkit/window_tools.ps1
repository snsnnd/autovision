# window_tools.ps1 - Non-elevated helpers for MVP/PCP program windows.
#
# Works without admin rights for READ-ONLY operations (UIA inspection reads are
# allowed across integrity levels; clicks/keys are not - use mvp_ui_bridge.ps1
# for input into elevated programs).
#
# Usage:
#   window_tools.ps1                                          # inspect all windows of tracked apps
#   window_tools.ps1 -Action inspect -Process MVPlatform,VirQt
#   window_tools.ps1 -Action screenshot -Out D:\tmp\full.png              # whole virtual screen
#   window_tools.ps1 -Action screenshot -Process VirQt -Out D:\tmp\vir.png  # single window
#   window_tools.ps1 -Action restore -Process MVPlatform,VirQt           # SW_RESTORE minimized windows
param(
    [string]$Action = "inspect",
    [string]$Process = "",
    [string]$Out = ""
)
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
Add-Type @'
using System;
using System.Runtime.InteropServices;
public class WinTools {
 [StructLayout(LayoutKind.Sequential)] public struct RECT { public int Left, Top, Right, Bottom; }
 [DllImport("user32.dll")] public static extern bool SetProcessDPIAware();
 [DllImport("user32.dll")] public static extern bool ShowWindow(IntPtr h, int c);
 [DllImport("user32.dll")] public static extern bool GetWindowRect(IntPtr h, out RECT r);
 [DllImport("user32.dll")] public static extern bool RedrawWindow(IntPtr h, IntPtr r, IntPtr region, uint f);
 [DllImport("user32.dll")] public static extern bool PrintWindow(IntPtr h, IntPtr dc, uint f);
}
'@
[void][WinTools]::SetProcessDPIAware()
$names = @(if ($Process) { $Process -split ',' } else { @() })

switch ($Action) {
    "restore" {
        Get-Process $names -ErrorAction SilentlyContinue | ForEach-Object {
            [void][WinTools]::ShowWindow($_.MainWindowHandle, 9)
        }
    }
    "screenshot" {
        if (-not $Out) { throw "-Out is required for screenshot" }
        if ($names.Count -eq 1) {
            $p = Get-Process $names[0] -ErrorAction Stop | Select-Object -First 1
            # Restore + redraw first: PrintWindow on a minimized window is black.
            [void][WinTools]::ShowWindow($p.MainWindowHandle, 9)
            [void][WinTools]::RedrawWindow($p.MainWindowHandle, [IntPtr]::Zero, [IntPtr]::Zero, 389)
            Start-Sleep -Milliseconds 150
            $r = New-Object WinTools+RECT
            [void][WinTools]::GetWindowRect($p.MainWindowHandle, [ref]$r)
            $b = New-Object System.Drawing.Bitmap ($r.Right - $r.Left), ($r.Bottom - $r.Top)
        } else {
            $r = [System.Windows.Forms.SystemInformation]::VirtualScreen
            $b = New-Object System.Drawing.Bitmap $r.Width, $r.Height
        }
        $g = [System.Drawing.Graphics]::FromImage($b)
        $dc = $g.GetHdc()
        if ($names.Count -eq 1) { [void][WinTools]::PrintWindow($p.MainWindowHandle, $dc, 2) }
        else { $g.CopyFromScreen($r.Location, [System.Drawing.Point]::Empty, $r.Size) }
        $g.ReleaseHdc($dc)
        $b.Save($Out, [System.Drawing.Imaging.ImageFormat]::Png)
        $g.Dispose(); $b.Dispose()
        Write-Output "saved: $Out"
    }
    default {
        $root = [System.Windows.Automation.AutomationElement]::RootElement
        $windows = $root.FindAll([System.Windows.Automation.TreeScope]::Children,
                                 [System.Windows.Automation.Condition]::TrueCondition)
        foreach ($w in $windows) {
            $proc = Get-Process -Id $w.Current.ProcessId -ErrorAction SilentlyContinue
            if ($proc -and ($names.Count -eq 0 -or $names -contains $proc.ProcessName)) {
                Write-Output ("WINDOW {0} pid={1} name={2}" -f $proc.ProcessName, $proc.Id, $w.Current.Name)
                $items = $w.FindAll([System.Windows.Automation.TreeScope]::Descendants,
                                    [System.Windows.Automation.Condition]::TrueCondition)
                $max = [Math]::Min($items.Count, 160)
                for ($i = 0; $i -lt $max; $i++) {
                    $it = $items.Item($i)
                    Write-Output ("  {0} name={1} id={2} rect={3}" -f $it.Current.ControlType.ProgrammaticName,
                                  $it.Current.Name, $it.Current.AutomationId, $it.Current.BoundingRectangle)
                }
            }
        }
    }
}
