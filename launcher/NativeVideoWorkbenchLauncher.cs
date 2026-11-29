using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Net;
using System.Net.Sockets;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Windows.Forms;

[assembly: AssemblyTitle("Native Video Workbench")]
[assembly: AssemblyDescription("Local Windows launcher for Native Video Workbench")]
[assembly: AssemblyCompany("Native Video")]
[assembly: AssemblyProduct("Native Video Workbench")]
[assembly: AssemblyCopyright("Local production tool")]
[assembly: AssemblyVersion("1.0.2.0")]
[assembly: AssemblyFileVersion("1.0.2.0")]

namespace NativeVideoWorkbenchLauncher
{
    internal static class Program
    {
        private const string MutexName = @"Local\NativeVideoWorkbenchLauncher";
        private const string ConfigFileName = "native-video-workbench.ini";
        private static readonly object LogLock = new object();
        private static string logPath;

        [STAThread]
        private static int Main(string[] args)
        {
            Application.EnableVisualStyles();
            Application.SetCompatibleTextRenderingDefault(false);

            bool created;
            using (Mutex mutex = new Mutex(true, MutexName, out created))
            {
                if (!created && !HasFlag(args, "--self-test"))
                {
                    MessageBox.Show(
                        "Native Video 工作台已经在运行。\n\n请切换到现有窗口。",
                        "Native Video 工作台",
                        MessageBoxButtons.OK,
                        MessageBoxIcon.Information
                    );
                    return 2;
                }

                try
                {
                    return Run(args);
                }
                catch (Exception exception)
                {
                    Log("FATAL " + exception);
                    MessageBox.Show(
                        "工作台启动失败：\n\n" + exception.Message +
                        "\n\n详细日志：" + (logPath ?? "尚未建立"),
                        "Native Video 工作台",
                        MessageBoxButtons.OK,
                        MessageBoxIcon.Error
                    );
                    return 1;
                }
            }
        }

        private static int Run(string[] args)
        {
            Dictionary<string, string> config = LoadConfig();
            string projectRoot = ResolveProjectRoot(args, config);
            string resultsRoot = Path.Combine(projectRoot, "results");
            Directory.CreateDirectory(resultsRoot);
            logPath = Path.Combine(resultsRoot, "native-video-workbench-launcher.log");

            string projectDatabase = ResolveProjectDatabase(
                args,
                config,
                projectRoot,
                !HasFlag(args, "--self-test")
            );
            string python = ResolvePython(projectRoot);
            string edge = ResolveEdge();

            Log("Launcher start");
            Log("Project root: " + projectRoot);
            Log("Project database: " + projectDatabase);
            Log("Python: " + python);
            Log("Edge: " + edge);

            if (HasFlag(args, "--self-test"))
            {
                return 0;
            }

            int preferredPort = ParsePort(
                GetArgument(args, "--port") ?? GetValue(config, "Port") ?? "8765"
            );
            int port = SelectPort(preferredPort);
            string url = "http://127.0.0.1:" + port + "/";
            Process server = null;
            Process appWindow = null;
            string edgeProfile = Path.Combine(
                Path.GetTempPath(),
                "NativeVideoWorkbench-Edge-" + Process.GetCurrentProcess().Id
            );

            try
            {
                server = StartServer(
                    python,
                    projectRoot,
                    projectDatabase,
                    port
                );
                if (!WaitForWorkbench(url, server, 20000))
                {
                    throw new InvalidOperationException(
                        "本地服务未能在 20 秒内启动。请查看启动日志。"
                    );
                }
                Log("Workbench ready: " + url);

                if (HasFlag(args, "--smoke-test"))
                {
                    return 0;
                }

                appWindow = StartEdgeApp(edge, url, edgeProfile);
                Log("App window process started, PID " + appWindow.Id);
                WaitForAppWindowClosed(appWindow, server, 20000);
                Log("App window closed; stopping local service");
                return 0;
            }
            finally
            {
                StopProcessTree(appWindow);
                StopProcessTree(server);
                CleanupEdgeProfile(edgeProfile);
                Log("Launcher exit");
            }
        }

        private static Dictionary<string, string> LoadConfig()
        {
            Dictionary<string, string> values =
                new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase);
            string path = Path.Combine(
                AppDomain.CurrentDomain.BaseDirectory,
                ConfigFileName
            );
            if (!File.Exists(path))
            {
                return values;
            }
            foreach (string original in File.ReadAllLines(path, Encoding.UTF8))
            {
                string line = original.Trim();
                if (line.Length == 0 || line.StartsWith("#"))
                {
                    continue;
                }
                int separator = line.IndexOf('=');
                if (separator <= 0)
                {
                    continue;
                }
                values[line.Substring(0, separator).Trim()] =
                    line.Substring(separator + 1).Trim();
            }
            return values;
        }

        private static string ResolveProjectRoot(
            string[] args,
            Dictionary<string, string> config
        )
        {
            string explicitRoot =
                GetArgument(args, "--project-root") ??
                GetValue(config, "ProjectRoot");
            if (!string.IsNullOrWhiteSpace(explicitRoot))
            {
                string resolved = Path.GetFullPath(explicitRoot);
                if (IsProjectRoot(resolved))
                {
                    return resolved;
                }
                throw new DirectoryNotFoundException(
                    "配置的 ProjectRoot 不是有效工作区：" + resolved
                );
            }

            string[] starts = new string[]
            {
                AppDomain.CurrentDomain.BaseDirectory,
                Environment.CurrentDirectory
            };
            foreach (string start in starts)
            {
                DirectoryInfo directory = new DirectoryInfo(start);
                for (int depth = 0; directory != null && depth < 8; depth++)
                {
                    if (IsProjectRoot(directory.FullName))
                    {
                        return directory.FullName;
                    }
                    directory = directory.Parent;
                }
            }
            throw new DirectoryNotFoundException(
                "找不到 Native Video 工作区。请在配置文件中填写 ProjectRoot。"
            );
        }

        private static bool IsProjectRoot(string path)
        {
            return Directory.Exists(path) &&
                File.Exists(Path.Combine(path, "scripts", "native_video_workbench.py")) &&
                File.Exists(Path.Combine(path, "workbench", "index.html"));
        }

        private static string ResolveProjectDatabase(
            string[] args,
            Dictionary<string, string> config,
            string projectRoot,
            bool allowDialog
        )
        {
            string configured =
                GetArgument(args, "--project-db") ??
                GetValue(config, "ProjectDatabase");
            if (!string.IsNullOrWhiteSpace(configured))
            {
                string path = configured;
                if (!Path.IsPathRooted(path))
                {
                    path = Path.Combine(projectRoot, path);
                }
                path = Path.GetFullPath(path);
                if (File.Exists(path))
                {
                    return path;
                }
            }

            string results = Path.Combine(projectRoot, "results");
            if (Directory.Exists(results))
            {
                string[] databases = Directory.GetFiles(
                    results,
                    "project.sqlite",
                    SearchOption.AllDirectories
                );
                Array.Sort(
                    databases,
                    delegate(string left, string right)
                    {
                        return File.GetLastWriteTimeUtc(right).CompareTo(
                            File.GetLastWriteTimeUtc(left)
                        );
                    }
                );
                if (databases.Length > 0)
                {
                    return databases[0];
                }
            }

            if (allowDialog)
            {
                using (OpenFileDialog dialog = new OpenFileDialog())
                {
                    dialog.Title = "选择 Native Video 项目数据库";
                    dialog.Filter =
                        "Native Video 项目数据库 (project.sqlite)|project.sqlite|" +
                        "SQLite 数据库 (*.sqlite)|*.sqlite";
                    dialog.CheckFileExists = true;
                    dialog.Multiselect = false;
                    if (dialog.ShowDialog() == DialogResult.OK)
                    {
                        return Path.GetFullPath(dialog.FileName);
                    }
                }
            }
            throw new FileNotFoundException(
                "找不到 project.sqlite。请更新应用配置或选择项目数据库。"
            );
        }

        private static string ResolvePython(string projectRoot)
        {
            string local = Path.Combine(projectRoot, ".venv", "python.exe");
            if (File.Exists(local))
            {
                return local;
            }
            string fromPath = FindOnPath("python.exe");
            if (fromPath != null)
            {
                return fromPath;
            }
            throw new FileNotFoundException(
                "找不到 Python。请保留工作区中的 .venv。"
            );
        }

        private static string ResolveEdge()
        {
            string[] candidates = new string[]
            {
                Path.Combine(
                    Environment.GetFolderPath(
                        Environment.SpecialFolder.ProgramFilesX86
                    ),
                    "Microsoft", "Edge", "Application", "msedge.exe"
                ),
                Path.Combine(
                    Environment.GetFolderPath(
                        Environment.SpecialFolder.ProgramFiles
                    ),
                    "Microsoft", "Edge", "Application", "msedge.exe"
                ),
                Path.Combine(
                    Environment.GetFolderPath(
                        Environment.SpecialFolder.LocalApplicationData
                    ),
                    "Microsoft", "Edge", "Application", "msedge.exe"
                )
            };
            foreach (string candidate in candidates)
            {
                if (File.Exists(candidate))
                {
                    return candidate;
                }
            }
            string fromPath = FindOnPath("msedge.exe");
            if (fromPath != null)
            {
                return fromPath;
            }
            throw new FileNotFoundException(
                "找不到 Microsoft Edge。工作台应用窗口依赖 Windows 自带的 Edge。"
            );
        }

        private static string FindOnPath(string executable)
        {
            string pathValue = Environment.GetEnvironmentVariable("PATH") ?? "";
            foreach (string part in pathValue.Split(Path.PathSeparator))
            {
                try
                {
                    string candidate = Path.Combine(part.Trim(), executable);
                    if (File.Exists(candidate))
                    {
                        return candidate;
                    }
                }
                catch
                {
                    // Ignore malformed PATH entries.
                }
            }
            return null;
        }

        private static int ParsePort(string value)
        {
            int port;
            if (!int.TryParse(value, out port) || port < 1024 || port > 65535)
            {
                throw new ArgumentException("Port 必须位于 1024–65535。");
            }
            return port;
        }

        private static int SelectPort(int preferred)
        {
            if (PortAvailable(preferred))
            {
                return preferred;
            }
            TcpListener listener = new TcpListener(IPAddress.Loopback, 0);
            listener.Start();
            int selected = ((IPEndPoint)listener.LocalEndpoint).Port;
            listener.Stop();
            return selected;
        }

        private static bool PortAvailable(int port)
        {
            TcpListener listener = null;
            try
            {
                listener = new TcpListener(IPAddress.Loopback, port);
                listener.Start();
                return true;
            }
            catch (SocketException)
            {
                return false;
            }
            finally
            {
                if (listener != null)
                {
                    listener.Stop();
                }
            }
        }

        private static Process StartServer(
            string python,
            string projectRoot,
            string projectDatabase,
            int port
        )
        {
            string script = Path.Combine(
                projectRoot,
                "scripts",
                "native_video_workbench.py"
            );
            ProcessStartInfo info = new ProcessStartInfo();
            info.FileName = python;
            info.Arguments =
                Quote(script) +
                " --project-db " + Quote(projectDatabase) +
                " --host 127.0.0.1" +
                " --port " + port +
                " --no-browser";
            info.WorkingDirectory = projectRoot;
            info.UseShellExecute = false;
            info.CreateNoWindow = true;
            info.WindowStyle = ProcessWindowStyle.Hidden;
            info.RedirectStandardOutput = true;
            info.RedirectStandardError = true;

            Process process = new Process();
            process.StartInfo = info;
            process.EnableRaisingEvents = true;
            process.OutputDataReceived += delegate(object sender, DataReceivedEventArgs eventArgs)
            {
                if (eventArgs.Data != null)
                {
                    Log("SERVER " + eventArgs.Data);
                }
            };
            process.ErrorDataReceived += delegate(object sender, DataReceivedEventArgs eventArgs)
            {
                if (eventArgs.Data != null)
                {
                    Log("SERVER-ERR " + eventArgs.Data);
                }
            };
            if (!process.Start())
            {
                throw new InvalidOperationException("无法启动本地 Python 服务。");
            }
            process.BeginOutputReadLine();
            process.BeginErrorReadLine();
            return process;
        }

        private static bool WaitForWorkbench(
            string url,
            Process server,
            int timeoutMilliseconds
        )
        {
            Stopwatch timer = Stopwatch.StartNew();
            while (timer.ElapsedMilliseconds < timeoutMilliseconds)
            {
                if (server.HasExited)
                {
                    return false;
                }
                string state;
                if (TryReadUrl(url + "api/state", 1200, out state) &&
                    state.IndexOf("\"project\"", StringComparison.Ordinal) >= 0)
                {
                    return true;
                }
                Thread.Sleep(250);
            }
            return false;
        }

        private static void WaitForAppWindowClosed(
            Process appWindow,
            Process server,
            int timeoutMilliseconds
        )
        {
            Stopwatch timer = Stopwatch.StartNew();
            IntPtr windowHandle = IntPtr.Zero;
            while (timer.ElapsedMilliseconds < timeoutMilliseconds)
            {
                if (appWindow.HasExited)
                {
                    throw new InvalidOperationException(
                        "应用窗口进程在窗口建立前退出。"
                    );
                }
                if (server.HasExited)
                {
                    throw new InvalidOperationException(
                        "本地服务在应用窗口建立前退出。"
                    );
                }
                appWindow.Refresh();
                windowHandle = appWindow.MainWindowHandle;
                if (windowHandle != IntPtr.Zero && IsWindow(windowHandle))
                {
                    break;
                }
                Thread.Sleep(100);
            }
            if (windowHandle == IntPtr.Zero || !IsWindow(windowHandle))
            {
                throw new InvalidOperationException(
                    "应用窗口未能在 20 秒内建立。"
                );
            }
            Log("App window handle ready: " + windowHandle);

            while (IsWindow(windowHandle))
            {
                if (server.HasExited)
                {
                    throw new InvalidOperationException(
                        "本地服务意外退出。请查看启动日志。"
                    );
                }
                Thread.Sleep(150);
            }
        }

        private static bool TryReadUrl(
            string url,
            int timeoutMilliseconds,
            out string body
        )
        {
            body = null;
            try
            {
                HttpWebRequest request = (HttpWebRequest)WebRequest.Create(url);
                request.Method = "GET";
                request.Timeout = timeoutMilliseconds;
                request.ReadWriteTimeout = timeoutMilliseconds;
                request.Proxy = null;
                request.KeepAlive = false;
                using (HttpWebResponse response =
                    (HttpWebResponse)request.GetResponse())
                using (StreamReader reader = new StreamReader(
                    response.GetResponseStream(),
                    Encoding.UTF8
                ))
                {
                    if (response.StatusCode != HttpStatusCode.OK)
                    {
                        return false;
                    }
                    body = reader.ReadToEnd();
                    return true;
                }
            }
            catch (WebException)
            {
                return false;
            }
        }

        private static Process StartEdgeApp(
            string edge,
            string url,
            string edgeProfile
        )
        {
            Directory.CreateDirectory(edgeProfile);
            ProcessStartInfo info = new ProcessStartInfo();
            info.FileName = edge;
            info.Arguments =
                Quote("--app=" + url) + " " +
                Quote("--user-data-dir=" + edgeProfile) + " " +
                "--no-first-run --no-default-browser-check " +
                "--disable-features=msEdgeSidebarV2 --start-maximized";
            info.UseShellExecute = false;
            info.CreateNoWindow = true;
            Process process = Process.Start(info);
            if (process == null)
            {
                throw new InvalidOperationException("无法创建应用窗口。");
            }
            return process;
        }

        private static void StopProcessTree(Process process)
        {
            if (process == null)
            {
                return;
            }
            try
            {
                if (process.HasExited)
                {
                    return;
                }
                ProcessStartInfo info = new ProcessStartInfo();
                info.FileName = "taskkill.exe";
                info.Arguments = "/PID " + process.Id + " /T /F";
                info.UseShellExecute = false;
                info.CreateNoWindow = true;
                info.WindowStyle = ProcessWindowStyle.Hidden;
                using (Process killer = Process.Start(info))
                {
                    if (killer != null)
                    {
                        killer.WaitForExit(5000);
                    }
                }
            }
            catch (Exception exception)
            {
                Log("Unable to stop server tree: " + exception.Message);
                try
                {
                    if (!process.HasExited)
                    {
                        process.Kill();
                    }
                }
                catch
                {
                    // Process already exited.
                }
            }
            finally
            {
                process.Dispose();
            }
        }

        private static void CleanupEdgeProfile(string path)
        {
            try
            {
                string temp = Path.GetFullPath(Path.GetTempPath());
                string resolved = Path.GetFullPath(path);
                if (!resolved.StartsWith(temp, StringComparison.OrdinalIgnoreCase) ||
                    !Path.GetFileName(resolved).StartsWith(
                        "NativeVideoWorkbench-Edge-",
                        StringComparison.Ordinal
                    ))
                {
                    return;
                }
                for (int attempt = 0; attempt < 3 && Directory.Exists(resolved); attempt++)
                {
                    try
                    {
                        Directory.Delete(resolved, true);
                    }
                    catch (IOException)
                    {
                        Thread.Sleep(300);
                    }
                    catch (UnauthorizedAccessException)
                    {
                        Thread.Sleep(300);
                    }
                }
            }
            catch (Exception exception)
            {
                Log("Unable to clean temporary Edge profile: " + exception.Message);
            }
        }

        private static string Quote(string value)
        {
            return "\"" + value.Replace("\"", "\\\"") + "\"";
        }

        private static bool HasFlag(string[] args, string flag)
        {
            foreach (string argument in args)
            {
                if (string.Equals(
                    argument,
                    flag,
                    StringComparison.OrdinalIgnoreCase
                ))
                {
                    return true;
                }
            }
            return false;
        }

        private static string GetArgument(string[] args, string name)
        {
            for (int index = 0; index < args.Length - 1; index++)
            {
                if (string.Equals(
                    args[index],
                    name,
                    StringComparison.OrdinalIgnoreCase
                ))
                {
                    return args[index + 1];
                }
            }
            return null;
        }

        private static string GetValue(
            Dictionary<string, string> values,
            string key
        )
        {
            string value;
            return values.TryGetValue(key, out value) ? value : null;
        }

        private static void Log(string message)
        {
            if (string.IsNullOrWhiteSpace(logPath))
            {
                return;
            }
            lock (LogLock)
            {
                try
                {
                    File.AppendAllText(
                        logPath,
                        DateTime.Now.ToString("yyyy-MM-dd HH:mm:ss.fff") +
                        " " + message + Environment.NewLine,
                        Encoding.UTF8
                    );
                }
                catch
                {
                    // Logging must never prevent the app from closing.
                }
            }
        }

        [DllImport("user32.dll")]
        [return: MarshalAs(UnmanagedType.Bool)]
        private static extern bool IsWindow(IntPtr windowHandle);
    }
}
