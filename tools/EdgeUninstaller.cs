using System;
using System.Diagnostics;
using System.IO;
using System.Security.Principal;
using System.Text;
using System.Threading;
using System.Windows.Forms;
using Microsoft.Win32;

// Standalone uninstaller for the AutoVision Edge desktop client.
internal static class EdgeUninstaller
{
    static bool IsAdministrator()
    {
        try
        {
            using (var identity = WindowsIdentity.GetCurrent())
                return new WindowsPrincipal(identity).IsInRole(WindowsBuiltInRole.Administrator);
        }
        catch { return false; }
    }

    static string JoinArguments(string[] args)
    {
        var builder = new StringBuilder();
        foreach (string raw in args)
        {
            string arg = raw ?? "";
            if (builder.Length > 0) builder.Append(' ');
            if (arg.Length > 0 && arg.IndexOfAny(new[] { ' ', '\t', '"' }) < 0)
            {
                builder.Append(arg);
                continue;
            }
            builder.Append('"');
            int slashes = 0;
            foreach (char ch in arg)
            {
                if (ch == '\\') { slashes++; continue; }
                if (ch == '"')
                {
                    builder.Append('\\', slashes * 2 + 1);
                    builder.Append('"');
                    slashes = 0;
                    continue;
                }
                if (slashes > 0) { builder.Append('\\', slashes); slashes = 0; }
                builder.Append(ch);
            }
            builder.Append('\\', slashes * 2);
            builder.Append('"');
        }
        return builder.ToString();
    }

    static void StopProcesses()
    {
        string[] names = { "vision-client", "vision-bridge", "mvp_bridge", "AutoVisionEdge" };
        int self = Process.GetCurrentProcess().Id;
        for (int pass = 0; pass < 2; pass++)
        {
            foreach (string name in names)
            {
                foreach (var process in Process.GetProcessesByName(name))
                {
                    try
                    {
                        if (process.Id == self) continue;
                        if (!process.HasExited) process.Kill();
                    }
                    catch { }
                }
            }
            Thread.Sleep(300);
        }
    }

    static void RemoveLoginTask()
    {
        try
        {
            var info = new ProcessStartInfo("schtasks.exe", "/Delete /TN AutoVisionEdge /F")
            {
                UseShellExecute = false, CreateNoWindow = true,
                RedirectStandardOutput = true, RedirectStandardError = true
            };
            using (var process = Process.Start(info)) process.WaitForExit(8000);
        }
        catch { }
        try
        {
            using (var run = Registry.CurrentUser.CreateSubKey(@"Software\Microsoft\Windows\CurrentVersion\Run"))
                if (run != null) run.DeleteValue("AutoVisionEdge", false);
        }
        catch { }
    }

    static void RemoveShortcuts()
    {
        try
        {
            string desktop = Environment.GetFolderPath(Environment.SpecialFolder.DesktopDirectory);
            if (!String.IsNullOrEmpty(desktop))
            {
                string link = Path.Combine(desktop, "AutoVision Edge.lnk");
                if (File.Exists(link)) File.Delete(link);
            }
        }
        catch { }
        try
        {
            string common = Environment.GetFolderPath(Environment.SpecialFolder.CommonDesktopDirectory);
            if (!String.IsNullOrEmpty(common))
            {
                string link = Path.Combine(common, "AutoVision Edge.lnk");
                if (File.Exists(link)) File.Delete(link);
            }
        }
        catch { }
    }

    static void DeleteTree(string path)
    {
        if (!Directory.Exists(path)) return;
        foreach (string file in Directory.GetFiles(path))
        {
            try { File.SetAttributes(file, FileAttributes.Normal); } catch { }
            File.Delete(file);
        }
        foreach (string dir in Directory.GetDirectories(path))
        {
            string name = Path.GetFileName(dir).ToLowerInvariant();
            if (name == "state" || name == "instances") continue;
            DeleteTree(dir);
            try { Directory.Delete(dir, false); } catch { }
        }
    }

    static void DeleteEverything(string path)
    {
        if (!Directory.Exists(path)) return;
        foreach (string file in Directory.GetFiles(path))
        {
            try { File.SetAttributes(file, FileAttributes.Normal); } catch { }
            try { File.Delete(file); } catch { }
        }
        foreach (string dir in Directory.GetDirectories(path))
        {
            string full = Path.GetFullPath(dir);
            string selfDir = Path.GetDirectoryName(Path.GetFullPath(Application.ExecutablePath));
            if (String.Equals(full.TrimEnd('\\'), selfDir.TrimEnd('\\'), StringComparison.OrdinalIgnoreCase))
                continue;
            DeleteEverything(dir);
            try { Directory.Delete(dir, false); } catch { }
        }
    }

    static bool IsUnder(string file, string root)
    {
        try
        {
            string fullFile = Path.GetFullPath(file).TrimEnd('\\');
            string fullRoot = Path.GetFullPath(root).TrimEnd('\\') + "\\";
            return fullFile.StartsWith(fullRoot, StringComparison.OrdinalIgnoreCase);
        }
        catch { return false; }
    }

    static void ScheduleSelfDelete(string root, bool removeState)
    {
        string self = Path.GetFullPath(Application.ExecutablePath);
        if (!IsUnder(self, root)) return;
        try
        {
            string tail = removeState
                ? "ping 127.0.0.1 -n 2 >nul & del /f /q \"" + self + "\" & rmdir /s /q \"" + root + "\""
                : "ping 127.0.0.1 -n 2 >nul & del /f /q \"" + self + "\"";
            var info = new ProcessStartInfo("cmd.exe", "/c " + tail)
            {
                UseShellExecute = false, CreateNoWindow = true, WindowStyle = ProcessWindowStyle.Hidden
            };
            Process.Start(info);
        }
        catch { }
    }

    [STAThread]
    static int Main(string[] args)
    {
        bool silent = Array.IndexOf(args, "--silent") >= 0;
        bool check = Array.IndexOf(args, "--check") >= 0;
        bool noElevate = Array.IndexOf(args, "--no-elevate") >= 0;
        bool purgeState = Array.IndexOf(args, "--purge-state") >= 0;
        bool keepState = Array.IndexOf(args, "--keep-state") >= 0;
        string root = null;
        for (int i = 0; i < args.Length - 1; i++)
            if (args[i] == "--root") root = args[i + 1];
        if (String.IsNullOrEmpty(root))
        {
            string local = Environment.GetEnvironmentVariable("LOCALAPPDATA");
            root = Path.Combine(local ?? "", "AutoVisionEdge");
        }
        root = Path.GetFullPath(root);
        if (check) return Directory.Exists(root) ? 0 : 10;

        if (!noElevate && !IsAdministrator())
        {
            try
            {
                var request = new ProcessStartInfo(Application.ExecutablePath, JoinArguments(args))
                {
                    UseShellExecute = true, Verb = "runas"
                };
                Process.Start(request);
                return 0;
            }
            catch (Exception error)
            {
                MessageBox.Show("卸载需要管理员权限，且未获得授权。\n\n" + error.Message,
                    "AutoVision 卸载", MessageBoxButtons.OK, MessageBoxIcon.Warning);
                return 1;
            }
        }

        bool removeState = purgeState && !keepState;
        if (!silent)
        {
            using (var dialog = new Form
            {
                Text = "卸载 AutoVision Edge", Width = 470, Height = 200,
                StartPosition = FormStartPosition.CenterScreen,
                FormBorderStyle = FormBorderStyle.FixedDialog,
                MaximizeBox = false, MinimizeBox = false, ControlBox = false,
                Padding = new Padding(16)
            })
            {
                var label = new Label
                {
                    Text = "将停止客户端/桥接/采集相关进程，删除程序文件、桌面快捷方式和登录自启动任务。\n\n默认保留实例注册、工程绑定、监测历史和 Runner 配置。",
                    Location = new System.Drawing.Point(16, 16), Size = new System.Drawing.Size(425, 75)
                };
                var checkbox = new CheckBox
                {
                    Text = "同时删除实例配置、监测历史和 Runner 凭据 (state)",
                    Location = new System.Drawing.Point(16, 96), Size = new System.Drawing.Size(425, 24)
                };
                var ok = new Button { Text = "卸载", DialogResult = DialogResult.OK, Location = new System.Drawing.Point(235, 132), Size = new System.Drawing.Size(90, 30) };
                var cancel = new Button { Text = "取消", DialogResult = DialogResult.Cancel, Location = new System.Drawing.Point(335, 132), Size = new System.Drawing.Size(90, 30) };
                dialog.Controls.AddRange(new Control[] { label, checkbox, ok, cancel });
                dialog.AcceptButton = ok;
                dialog.CancelButton = cancel;
                if (dialog.ShowDialog() != DialogResult.OK) return 0;
                removeState = checkbox.Checked;
            }
        }

        try
        {
            StopProcesses();
            RemoveLoginTask();
            RemoveShortcuts();
            bool exeInside = IsUnder(Application.ExecutablePath, root);
            if (Directory.Exists(root))
            {
                if (removeState)
                {
                    DeleteEverything(root);
                    try { Directory.Delete(root, false); } catch { }
                }
                else
                {
                    foreach (string file in Directory.GetFiles(root))
                    {
                        string path = Path.GetFullPath(file);
                        if (exeInside && path.Equals(Path.GetFullPath(Application.ExecutablePath), StringComparison.OrdinalIgnoreCase)) continue;
                        try { File.SetAttributes(path, FileAttributes.Normal); File.Delete(path); } catch { }
                    }
                    foreach (string dir in Directory.GetDirectories(root))
                    {
                        if (Path.GetFileName(dir).Equals("state", StringComparison.OrdinalIgnoreCase)) continue;
                        DeleteTree(dir);
                        try { Directory.Delete(dir, true); } catch { }
                    }
                    try
                    {
                        if (Directory.GetFileSystemEntries(root).Length == 0) Directory.Delete(root, false);
                    }
                    catch { }
                }
            }
            ScheduleSelfDelete(root, removeState);
            if (!silent)
                MessageBox.Show(removeState ? "已卸载并清除本机实例与历史数据。" : "已卸载 AutoVision Edge，实例与历史数据已保留。",
                    "AutoVision 卸载", MessageBoxButtons.OK, MessageBoxIcon.Information);
            return 0;
        }
        catch (Exception error)
        {
            if (!silent) MessageBox.Show(error.Message, "AutoVision 卸载", MessageBoxButtons.OK, MessageBoxIcon.Error);
            return 1;
        }
    }
}
