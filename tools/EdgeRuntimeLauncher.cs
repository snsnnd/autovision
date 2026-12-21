using System;
using System.Diagnostics;
using System.IO;
using System.Linq;
using System.Security.Principal;
using System.Text;
using System.Text.RegularExpressions;
using System.Windows.Forms;

// Small stable launcher for AutoVision Edge. It carries no runtime/dependency
// payload; it selects releases\<current.txt> so updates switch only a text
// pointer while user state stays outside the versioned directory.
internal static class EdgeRuntimeLauncher
{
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

    static string SafeVersion(string raw)
    {
        string value = Regex.Replace((raw ?? "").Trim(), @"[^0-9A-Za-z._-]", "_");
        return value == "." || value == ".." ? "" : value;
    }

    static string ResolveRelease(string home)
    {
        string releases = Path.Combine(home, "releases");
        string version = "";
        string current = Path.Combine(home, "current.txt");
        try { if (File.Exists(current)) version = SafeVersion(File.ReadAllText(current, Encoding.UTF8)); }
        catch { version = ""; }
        if (version != "")
        {
            string candidate = Path.Combine(releases, version);
            if (File.Exists(Path.Combine(candidate, "vision-bridge", "vision-client.exe")))
                return candidate;
        }
        if (!Directory.Exists(releases)) return "";
        try
        {
            var candidate = Directory.GetDirectories(releases)
                .Where(p => File.Exists(Path.Combine(p, "vision-bridge", "vision-client.exe")))
                .OrderByDescending(p => Directory.GetLastWriteTimeUtc(p))
                .FirstOrDefault();
            return candidate ?? "";
        }
        catch { return ""; }
    }

    [STAThread]
    static int Main(string[] args)
    {
        bool check = Array.IndexOf(args, "--check") >= 0;
        if (!check && !IsAdministrator())
        {
            try
            {
                var request = new ProcessStartInfo(ExecutionPath(), JoinArguments(args)) {
                    UseShellExecute = true, Verb = "runas"
                };
                Process.Start(request);
                return 0;
            }
            catch (Exception error)
            {
                MessageBox.Show(
                    "AutoVision 必须以管理员身份运行，且未获得管理员授权，客户端不会启动。\n\n" +
                    "请重新打开程序并在 Windows 提示中点击“是”允许提权。\n\n" + error.Message,
                    "AutoVision", MessageBoxButtons.OK, MessageBoxIcon.Warning);
                return 1;
            }
        }
        try
        {
            string home = Path.Combine(Environment.GetEnvironmentVariable("LOCALAPPDATA"), "AutoVisionEdge");
            string root = ResolveRelease(home);
            if (root == "")
            {
                if (check) return 10;
                MessageBox.Show("未找到 AutoVision 运行文件，请重新运行安装包。", "AutoVision",
                    MessageBoxButtons.OK, MessageBoxIcon.Error);
                return 10;
            }
            if (check) return 0;
            string dir = Path.Combine(root, "vision-bridge");
            var launch = new ProcessStartInfo(Path.Combine(dir, "vision-client.exe")) {
                WorkingDirectory = dir, UseShellExecute = false
            };
            foreach (string arg in args)
            {
                string clean = arg ?? "";
                if (clean == "--check" || clean == "--local" || clean == "--no-ssh" ||
                    clean == "--with-ssh" || clean == "--require-ssh" || clean == "--auto-ssh" ||
                    clean == "--install") continue;
                launch.Arguments = (launch.Arguments + " " + QuoteArgument(clean)).Trim();
            }
            if (String.IsNullOrEmpty(Environment.GetEnvironmentVariable("VISION_STATE_DIR")))
                launch.EnvironmentVariables["VISION_STATE_DIR"] = Path.Combine(home, "state");
            if (String.IsNullOrEmpty(Environment.GetEnvironmentVariable("VISION_BIN_DIR")))
                launch.EnvironmentVariables["VISION_BIN_DIR"] = Path.Combine(Path.GetPathRoot(ExecutionPath()), "AutoVision", "MVP");
            Process.Start(launch);
            return 0;
        }
        catch (Exception error)
        {
            if (!check) MessageBox.Show(error.Message, "AutoVision", MessageBoxButtons.OK, MessageBoxIcon.Error);
            return 1;
        }
    }

    static string ExecutionPath()
    {
        var process = Process.GetCurrentProcess();
        try { return process.MainModule.FileName; }
        catch { return System.Reflection.Assembly.GetExecutingAssembly().Location; }
    }

    static string QuoteArgument(string arg)
    {
        return JoinArguments(new[] { arg });
    }
}
