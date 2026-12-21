using System;
using System.Diagnostics;
using System.IO;
using System.IO.Compression;
using System.Reflection;
using System.Security.Principal;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Windows.Forms;

// Offline installer/bootstrap launcher for AutoVision Edge.
// It carries runtime.zip plus offline dependency installers; daily updates only
// replace the much smaller runtime.zip through the versioned release layout.
internal static class EdgeLauncher
{
    static readonly Assembly Self = Assembly.GetExecutingAssembly();
    static readonly string[] Dependencies = {
        "MicrosoftEdgeWebView2RuntimeInstallerX64.exe", "vc_redist.x64.exe", "OpenSSH-Win64.msi"
    };

    static volatile string status = "正在准备客户端并检查运行环境…";

    static bool IsAdministrator()
    {
        try {
            using (var identity = WindowsIdentity.GetCurrent())
                return new WindowsPrincipal(identity).IsInRole(WindowsBuiltInRole.Administrator);
        } catch {
            return false;
        }
    }

    static string JoinArguments(string[] args)
    {
        var builder = new StringBuilder();
        foreach (string raw in args) {
            string arg = raw ?? "";
            if (builder.Length > 0) builder.Append(' ');
            if (arg.Length > 0 && arg.IndexOfAny(new[] { ' ', '\t', '"' }) < 0) {
                builder.Append(arg);
                continue;
            }
            builder.Append('"');
            int slashes = 0;
            foreach (char ch in arg) {
                if (ch == '\\') { slashes++; continue; }
                if (ch == '"') {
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

    static void ShowProgress()
    {
        var thread = new Thread(() => {
            Application.EnableVisualStyles();
            using (var form = new Form {
                Text = "AutoVision Edge", Width = 430, Height = 126,
                StartPosition = FormStartPosition.CenterScreen, ControlBox = false,
                FormBorderStyle = FormBorderStyle.FixedDialog, Padding = new Padding(16)
            })
            using (var timer = new System.Windows.Forms.Timer { Interval = 150 }) {
                var label = new Label { Text = status, Dock = DockStyle.Fill };
                form.Controls.Add(label);
                form.Controls.Add(new ProgressBar { Dock = DockStyle.Bottom, Height = 8, Style = ProgressBarStyle.Marquee });
                timer.Tick += delegate {
                    if (status == null) form.Close();
                    else label.Text = status;
                };
                timer.Start();
                Application.Run(form);
            }
        });
        thread.IsBackground = true;
        thread.SetApartmentState(ApartmentState.STA);
        thread.Start();
    }

    static void UnpackSetup(string root)
    {
        string dir = Path.Combine(root, "bootstrap", "offline_assets");
        Directory.CreateDirectory(dir);
        foreach (string file in Dependencies)
            CopyResource(file, Path.Combine(dir, file));
        CopyResource("setup_edge.ps1", Path.Combine(root, "bootstrap", "setup_edge.ps1"));
    }

    static void CopyResource(string name, string path)
    {
        using (var source = Self.GetManifestResourceStream(name))
        using (var target = new FileStream(path, FileMode.CreateNew))
            source.CopyTo(target);
    }

    static string ReadResourceText(string name)
    {
        using (var source = Self.GetManifestResourceStream(name))
        {
            if (source == null) return "";
            using (var reader = new StreamReader(source, Encoding.UTF8))
                return reader.ReadToEnd().Trim();
        }
    }

    static void CopyLauncherResource(string home, string resourceName = "AutoVisionEdge.exe",
                                     string fileName = "AutoVisionEdge.exe")
    {
        using (var source = Self.GetManifestResourceStream(resourceName))
        {
            if (source == null) return;
            string target = Path.Combine(home, fileName);
            string temp = target + "." + Guid.NewGuid().ToString("N") + ".tmp";
            try
            {
                using (var output = new FileStream(temp, FileMode.CreateNew))
                    source.CopyTo(output);
                try
                {
                    if (File.Exists(target))
                    {
                        // The launcher may be idle between launches; keep the old
                        // copy when Windows refuses to replace a running image.
                        try { File.Copy(temp, target, true); }
                        catch (IOException) { }
                        catch (UnauthorizedAccessException) { }
                    }
                    else
                    {
                        File.Move(temp, target);
                    }
                }
                finally
                {
                    if (File.Exists(temp)) File.Delete(temp);
                }
            }
            catch
            {
                if (File.Exists(temp)) File.Delete(temp);
                throw;
            }
        }
    }

    static int Setup(string root, string options, string sshMode)
    {
        string ps = Path.Combine(Environment.SystemDirectory, @"WindowsPowerShell\v1.0\powershell.exe");
        string script = Path.Combine(root, "bootstrap", "setup_edge.ps1");
        string sshOptions = sshMode == "off" ? "" :
            (sshMode == "required" ? " -InstallSshServer" : " -InstallSshServer -OptionalSsh");
        var info = new ProcessStartInfo(ps, "-NoProfile -NonInteractive -ExecutionPolicy Bypass -File \"" +
            script + "\" " + options + sshOptions) {
            UseShellExecute = false, CreateNoWindow = true
        };
        using (var process = Process.Start(info)) {
            process.WaitForExit();
            return process.ExitCode;
        }
    }

    static string SafeVersion(string raw)
    {
        string value = Regex.Replace((raw ?? "").Trim(), @"[^0-9A-Za-z._-]", "_");
        return String.IsNullOrEmpty(value) ? Self.ManifestModule.ModuleVersionId.ToString("N") : value;
    }

    static string InstallRuntime(string home)
    {
        Directory.CreateDirectory(home);
        string version = SafeVersion(ReadResourceText("version.txt"));
        string releases = Path.Combine(home, "releases");
        Directory.CreateDirectory(releases);
        string root = Path.Combine(releases, version);
        string entry = Path.Combine(root, "vision-bridge", "vision-client.exe");
        if (!File.Exists(entry))
        {
            string stage = root + "." + Guid.NewGuid().ToString("N");
            try
            {
                Directory.CreateDirectory(stage);
                using (var data = Self.GetManifestResourceStream("runtime.zip"))
                {
                    if (data == null) throw new Exception("安装包缺少 runtime.zip");
                    using (var zip = new ZipArchive(data, ZipArchiveMode.Read))
                        zip.ExtractToDirectory(stage);
                }
                if (!File.Exists(Path.Combine(stage, "vision-bridge", "vision-client.exe")))
                    throw new Exception("运行包缺少 vision-client.exe");
                if (Directory.Exists(root)) Directory.Delete(root, true);
                Directory.Move(stage, root);
            }
            finally
            {
                if (Directory.Exists(stage)) Directory.Delete(stage, true);
            }
        }
        string current = Path.Combine(home, "current.txt");
        string temp = current + "." + Guid.NewGuid().ToString("N") + ".tmp";
        File.WriteAllText(temp, version, new UTF8Encoding(false));
        if (File.Exists(current)) File.Delete(current);
        File.Move(temp, current);
        CopyLauncherResource(home);
        CopyLauncherResource(home, "Uninstall.exe", "Uninstall.exe");
        return root;
    }

    static void CreateDesktopShortcut(string home)
    {
        try
        {
            string target = Path.Combine(home, "AutoVisionEdge.exe");
            if (!File.Exists(target)) return;
            string desktop = Environment.GetFolderPath(Environment.SpecialFolder.DesktopDirectory);
            if (String.IsNullOrEmpty(desktop)) return;
            string link = Path.Combine(desktop, "AutoVision Edge.lnk");
            Type shellType = Type.GetTypeFromProgID("WScript.Shell");
            if (shellType == null) return;
            object shell = Activator.CreateInstance(shellType);
            object shortcut = shellType.InvokeMember("CreateShortcut", BindingFlags.InvokeMethod,
                null, shell, new object[] { link });
            Type shortcutType = shortcut.GetType();
            shortcutType.InvokeMember("TargetPath", BindingFlags.SetProperty, null, shortcut,
                new object[] { target });
            shortcutType.InvokeMember("WorkingDirectory", BindingFlags.SetProperty, null, shortcut,
                new object[] { home });
            shortcutType.InvokeMember("IconLocation", BindingFlags.SetProperty, null, shortcut,
                new object[] { target + ",0" });
            shortcutType.InvokeMember("Description", BindingFlags.SetProperty, null, shortcut,
                new object[] { "AutoVision Edge" });
            shortcutType.InvokeMember("Save", BindingFlags.InvokeMethod, null, shortcut, null);
        }
        catch
        {
            // Shortcut creation is best-effort; installation and launch still succeed.
        }
    }

    static void Cleanup(string path)
    {
        try { if (Directory.Exists(path)) Directory.Delete(path, true); } catch { }
    }

    [STAThread]
    static int Main(string[] args)
    {
        // Default auto mode checks dependencies itself: VC++/WebView2 are required,
        // while OpenSSH Server is installed best-effort only when completely absent.
        // --local/--no-ssh skip SSH; --with-ssh/--require-ssh make SSH mandatory.
        bool skipSsh = Array.IndexOf(args, "--local") >= 0 || Array.IndexOf(args, "--no-ssh") >= 0;
        bool requireSsh = !skipSsh && (Array.IndexOf(args, "--with-ssh") >= 0 || Array.IndexOf(args, "--require-ssh") >= 0);
        string sshMode = skipSsh ? "off" : (requireSsh ? "required" : "optional");
        bool check = Array.IndexOf(args, "--check") >= 0;
        // Client startup always requires an elevated administrator token.
        // --check is only a read-only dependency probe used before elevation.
        if (!check && !IsAdministrator()) {
            try {
                var request = new ProcessStartInfo(Self.Location, JoinArguments(args)) {
                    UseShellExecute = true, Verb = "runas"
                };
                Process.Start(request);
                return 0;
            } catch (Exception error) {
                MessageBox.Show(
                    "AutoVision 必须以管理员身份运行，且未获得管理员授权，客户端不会启动。\n\n" +
                    "请重新打开程序并在 Windows 提示中点击“是”允许提权。\n\n" + error.Message,
                    "AutoVision", MessageBoxButtons.OK, MessageBoxIcon.Warning);
                return 1;
            }
        }
        try {
            if (check) {
                string checkStage = Path.Combine(Path.GetTempPath(), "AutoVisionSetup-" + Guid.NewGuid().ToString("N"));
                try {
                    UnpackSetup(checkStage);
                    return Setup(checkStage, "-CheckOnly", sshMode);
                } finally { Cleanup(checkStage); }
            }
            if (Array.IndexOf(args, "--install") >= 0) {
                // Never run the user's cached scripts with elevated privileges.
                string stage = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.ProgramFiles),
                    "AutoVisionSetup-" + Guid.NewGuid().ToString("N"));
                try {
                    UnpackSetup(stage);
                    return Setup(stage, "-Worker -Apply", sshMode);
                } finally { Cleanup(stage); }
            }
            ShowProgress();
            string home = Path.Combine(Environment.GetEnvironmentVariable("LOCALAPPDATA"), "AutoVisionEdge");
            string root = InstallRuntime(home);
            string setupStage = Path.Combine(Path.GetTempPath(), "AutoVisionSetup-" + Guid.NewGuid().ToString("N"));
            int result;
            try {
                UnpackSetup(setupStage);
                result = Setup(setupStage, "-CheckOnly", sshMode);
            } finally { Cleanup(setupStage); }
            if (result == 10 || (sshMode == "optional" && result == 11)) {
                status = sshMode == "off" ? "正在补齐运行库，请稍候…" :
                    (sshMode == "required" ? "正在补齐运行库并配置 OpenSSH 服务，请稍候…" :
                        "正在检查并自动补齐运行库/OpenSSH，请稍候…");
                string workerArgs = "--install";
                if (sshMode == "off") workerArgs += " --local";
                else if (sshMode == "required") workerArgs += " --with-ssh";
                else workerArgs += " --auto-ssh";
                var info = new ProcessStartInfo(Self.Location, workerArgs) {
                    UseShellExecute = true, Verb = "runas"
                };
                bool workerStarted = false;
                int workerCode = -1;
                try {
                    using (var worker = Process.Start(info)) {
                        workerStarted = true;
                        worker.WaitForExit();
                        workerCode = worker.ExitCode;
                    }
                } catch (Exception) {
                    // In auto mode a failed/cancelled optional SSH install must not block a usable client.
                    if (sshMode != "optional") throw;
                    workerStarted = false;
                }
                if (workerCode == 3010) {
                    status = null;
                    MessageBox.Show("请重启 Windows，然后重新打开 AutoVision。", "AutoVision");
                    return 3010;
                }
                string recheck = Path.Combine(Path.GetTempPath(), "AutoVisionSetup-" + Guid.NewGuid().ToString("N"));
                try {
                    UnpackSetup(recheck);
                    if (sshMode == "optional") {
                        result = Setup(recheck, "-CheckOnly", "off");
                    } else if (workerStarted) {
                        result = workerCode == 0 ? Setup(recheck, "-CheckOnly", sshMode) : workerCode;
                    } else {
                        result = Setup(recheck, "-CheckOnly", sshMode);
                    }
                } finally { Cleanup(recheck); }
            }
            if (result != 0) throw new Exception("依赖检查或安装失败。请查看 C:\\ProgramData\\AutoVision-Setup.log");
            CreateDesktopShortcut(home);
            string dir = Path.Combine(root, "vision-bridge");
            var launch = new ProcessStartInfo(Path.Combine(dir, "vision-client.exe")) {
                WorkingDirectory = dir, UseShellExecute = false
            };
            if (String.IsNullOrEmpty(Environment.GetEnvironmentVariable("VISION_STATE_DIR")))
                launch.EnvironmentVariables["VISION_STATE_DIR"] = Path.Combine(home, "state");
            if (String.IsNullOrEmpty(Environment.GetEnvironmentVariable("VISION_BIN_DIR")))
                launch.EnvironmentVariables["VISION_BIN_DIR"] = Path.Combine(Path.GetPathRoot(Self.Location), "AutoVision", "MVP");
            Process.Start(launch);
            return 0;
        } catch (Exception error) {
            status = null;
            if (!check) MessageBox.Show(error.Message, "AutoVision", MessageBoxButtons.OK, MessageBoxIcon.Error);
            return 1;
        }
    }
}
