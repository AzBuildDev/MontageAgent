using System;
using System.Collections.Concurrent;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.Globalization;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Threading.Tasks;
using System.Web.Script.Serialization;
using System.Windows.Forms;

[assembly: System.Reflection.AssemblyTitle("本地视频语义")]
[assembly: System.Reflection.AssemblyProduct("本地视频语义")]
[assembly: System.Reflection.AssemblyDescription("离线本地视频画面语义分析与检索")]
[assembly: System.Reflection.AssemblyVersion("1.1.0.0")]
[assembly: System.Reflection.AssemblyFileVersion("1.1.0.0")]
[assembly: System.Reflection.AssemblyInformationalVersion("1.1.0")]

namespace NativeVideoSemantic
{
    internal static class Program
    {
        private const string SingleInstanceName = "Local\\NativeVideoSemanticApp-1";

        [STAThread]
        private static void Main()
        {
            bool created;
            using (Mutex mutex = new Mutex(true, SingleInstanceName, out created))
            {
                if (!created)
                {
                    MessageBox.Show("本地视频语义已经在运行。", "本地视频语义",
                        MessageBoxButtons.OK, MessageBoxIcon.Information);
                    return;
                }
                Application.EnableVisualStyles();
                Application.SetCompatibleTextRenderingDefault(false);
                Application.SetUnhandledExceptionMode(UnhandledExceptionMode.CatchException);
                try
                {
                    string configPath = Path.Combine(
                        AppDomain.CurrentDomain.BaseDirectory,
                        "native-video-semantic.ini");
                    AppConfig config = AppConfig.Load(configPath);
                    Application.Run(new MainForm(config, configPath));
                }
                catch (Exception exception)
                {
                    MessageBox.Show(
                        "App 无法启动。\r\n\r\n" + SafeMessage(exception),
                        "本地视频语义",
                        MessageBoxButtons.OK,
                        MessageBoxIcon.Error);
                }
            }
        }

        internal static string SafeMessage(Exception exception)
        {
            BridgeException bridge = exception as BridgeException;
            if (bridge != null) return bridge.Message;
            if (exception is FileNotFoundException || exception is DirectoryNotFoundException)
                return "本地运行文件不完整，请重新运行安装脚本。";
            return "发生未预期错误，请检查本地运行环境。";
        }
    }

    internal sealed class AppConfig
    {
        internal string ProjectRoot;
        internal string PythonExe;
        internal string DataRoot;
        internal string FFplayExe;

        internal static AppConfig Load(string path)
        {
            if (!File.Exists(path)) throw new FileNotFoundException("Missing configuration", path);
            Dictionary<string, string> values = new Dictionary<string, string>(
                StringComparer.OrdinalIgnoreCase);
            bool inSection = false;
            foreach (string original in File.ReadAllLines(path, new UTF8Encoding(false, true)))
            {
                string line = original.Trim();
                if (line.Length == 0 || line.StartsWith(";", StringComparison.Ordinal)) continue;
                if (line.StartsWith("[", StringComparison.Ordinal) && line.EndsWith("]", StringComparison.Ordinal))
                {
                    inSection = string.Equals(line, "[NativeVideoSemantic]", StringComparison.OrdinalIgnoreCase);
                    continue;
                }
                if (!inSection) continue;
                int equals = line.IndexOf('=');
                if (equals <= 0) continue;
                values[line.Substring(0, equals).Trim()] =
                    Environment.ExpandEnvironmentVariables(line.Substring(equals + 1).Trim());
            }
            AppConfig result = new AppConfig();
            result.ProjectRoot = Required(values, "ProjectRoot");
            result.PythonExe = Required(values, "PythonExe");
            result.DataRoot = Required(values, "DataRoot");
            string ffplay;
            result.FFplayExe = values.TryGetValue("FFplayExe", out ffplay) ? ffplay : string.Empty;
            if (!Directory.Exists(result.ProjectRoot) || !File.Exists(result.PythonExe))
                throw new FileNotFoundException("Pinned runtime is missing");
            if (!File.Exists(Path.Combine(result.ProjectRoot, "scripts", "native_video_desktop_bridge.py")))
                throw new FileNotFoundException("Desktop bridge is missing");
            return result;
        }

        private static string Required(Dictionary<string, string> values, string name)
        {
            string value;
            if (!values.TryGetValue(name, out value) || string.IsNullOrWhiteSpace(value))
                throw new InvalidDataException("Missing configuration value: " + name);
            return value;
        }
    }

    internal sealed class BridgeException : Exception
    {
        internal readonly string Code;
        internal BridgeException(string code, string message) : base(message)
        {
            Code = code ?? "bridge_error";
        }
    }

    internal sealed class ProcessJob : IDisposable
    {
        private IntPtr handle;

        internal ProcessJob()
        {
            handle = CreateJobObject(IntPtr.Zero, null);
            if (handle == IntPtr.Zero) throw new System.ComponentModel.Win32Exception();
            JOBOBJECT_EXTENDED_LIMIT_INFORMATION information =
                new JOBOBJECT_EXTENDED_LIMIT_INFORMATION();
            information.BasicLimitInformation.LimitFlags = 0x00002000;
            int length = Marshal.SizeOf(typeof(JOBOBJECT_EXTENDED_LIMIT_INFORMATION));
            IntPtr pointer = IntPtr.Zero;
            try
            {
                pointer = Marshal.AllocHGlobal(length);
                Marshal.StructureToPtr(information, pointer, false);
                if (!SetInformationJobObject(handle, 9, pointer, (uint)length))
                    throw new System.ComponentModel.Win32Exception();
            }
            catch
            {
                CloseHandle(handle);
                handle = IntPtr.Zero;
                throw;
            }
            finally
            {
                if (pointer != IntPtr.Zero) Marshal.FreeHGlobal(pointer);
            }
        }

        internal void Add(Process process)
        {
            if (!AssignProcessToJobObject(handle, process.Handle))
                throw new System.ComponentModel.Win32Exception();
        }

        public void Dispose()
        {
            if (handle != IntPtr.Zero)
            {
                CloseHandle(handle);
                handle = IntPtr.Zero;
            }
        }

        [StructLayout(LayoutKind.Sequential)]
        private struct IO_COUNTERS
        {
            internal ulong ReadOperationCount, WriteOperationCount, OtherOperationCount;
            internal ulong ReadTransferCount, WriteTransferCount, OtherTransferCount;
        }
        [StructLayout(LayoutKind.Sequential)]
        private struct JOBOBJECT_BASIC_LIMIT_INFORMATION
        {
            internal long PerProcessUserTimeLimit, PerJobUserTimeLimit;
            internal uint LimitFlags;
            internal UIntPtr MinimumWorkingSetSize, MaximumWorkingSetSize;
            internal uint ActiveProcessLimit;
            internal UIntPtr Affinity;
            internal uint PriorityClass, SchedulingClass;
        }
        [StructLayout(LayoutKind.Sequential)]
        private struct JOBOBJECT_EXTENDED_LIMIT_INFORMATION
        {
            internal JOBOBJECT_BASIC_LIMIT_INFORMATION BasicLimitInformation;
            internal IO_COUNTERS IoInfo;
            internal UIntPtr ProcessMemoryLimit, JobMemoryLimit, PeakProcessMemoryUsed, PeakJobMemoryUsed;
        }
        [DllImport("kernel32.dll", CharSet = CharSet.Unicode)]
        private static extern IntPtr CreateJobObject(IntPtr attributes, string name);
        [DllImport("kernel32.dll")]
        private static extern bool SetInformationJobObject(IntPtr job, int infoClass, IntPtr info, uint length);
        [DllImport("kernel32.dll")]
        private static extern bool AssignProcessToJobObject(IntPtr job, IntPtr process);
        [DllImport("kernel32.dll")]
        private static extern bool CloseHandle(IntPtr handle);
    }

    internal sealed class BridgeClient : IDisposable
    {
        internal const string Protocol = "native-video-app-ipc-1";
        private const int MaxBridgeJsonChars = 64 * 1024 * 1024;
        private readonly JavaScriptSerializer json = CreateSerializer();
        private readonly ConcurrentDictionary<string, TaskCompletionSource<Dictionary<string, object>>> pending =
            new ConcurrentDictionary<string, TaskCompletionSource<Dictionary<string, object>>>();
        private readonly object writeLock = new object();
        private readonly Process process;
        private readonly ProcessJob job;
        private readonly Stream standardInput;
        private bool disposed;

        private static JavaScriptSerializer CreateSerializer()
        {
            JavaScriptSerializer serializer = new JavaScriptSerializer();
            serializer.MaxJsonLength = MaxBridgeJsonChars;
            serializer.RecursionLimit = 64;
            return serializer;
        }
        internal event Action<Dictionary<string, object>> EventReceived;
        internal event Action ConnectionClosed;

        internal BridgeClient(AppConfig config, string configPath)
        {
            ProcessStartInfo info = new ProcessStartInfo();
            info.FileName = config.PythonExe;
            info.Arguments = Quote(Path.Combine(config.ProjectRoot, "scripts", "native_video_desktop_bridge.py")) +
                " --config " + Quote(configPath);
            info.WorkingDirectory = config.ProjectRoot;
            info.UseShellExecute = false;
            info.CreateNoWindow = true;
            info.RedirectStandardInput = true;
            info.RedirectStandardOutput = true;
            info.RedirectStandardError = true;
            info.StandardOutputEncoding = new UTF8Encoding(false, true);
            info.StandardErrorEncoding = new UTF8Encoding(false, false);
            info.EnvironmentVariables["PYTHONUTF8"] = "1";
            info.EnvironmentVariables["PYTHONIOENCODING"] = "utf-8";
            info.EnvironmentVariables["HF_HUB_OFFLINE"] = "1";
            info.EnvironmentVariables["TRANSFORMERS_OFFLINE"] = "1";
            process = new Process();
            process.StartInfo = info;
            process.EnableRaisingEvents = true;
            process.Exited += delegate { FailPending("App 后端已退出。"); };
            ProcessJob startedJob = null;
            try
            {
                if (!process.Start()) throw new InvalidOperationException("Unable to start bridge");
                startedJob = new ProcessJob();
                startedJob.Add(process);
                job = startedJob;
                standardInput = process.StandardInput.BaseStream;
            }
            catch
            {
                try { if (startedJob != null) startedJob.Dispose(); } catch { }
                try { if (!process.HasExited) process.Kill(); } catch { }
                try { process.Dispose(); } catch { }
                throw;
            }
            process.BeginErrorReadLine();
            Task.Factory.StartNew(ReadLoop, CancellationToken.None,
                TaskCreationOptions.LongRunning, TaskScheduler.Default);
        }

        internal Task<Dictionary<string, object>> SendAsync(string method, Dictionary<string, object> parameters)
        {
            if (disposed) throw new ObjectDisposedException("BridgeClient");
            string id = Guid.NewGuid().ToString("N");
            TaskCompletionSource<Dictionary<string, object>> source =
                new TaskCompletionSource<Dictionary<string, object>>();
            if (!pending.TryAdd(id, source)) throw new InvalidOperationException();
            Dictionary<string, object> request = new Dictionary<string, object>();
            request["protocol"] = Protocol;
            request["type"] = "request";
            request["id"] = id;
            request["method"] = method;
            request["params"] = parameters ?? new Dictionary<string, object>();
            string line = json.Serialize(request);
            try
            {
                lock (writeLock)
                {
                    WriteLineUtf8(line);
                }
            }
            catch (Exception exception)
            {
                TaskCompletionSource<Dictionary<string, object>> removed;
                pending.TryRemove(id, out removed);
                source.TrySetException(new BridgeException("connection_closed", exception.Message));
            }
            return source.Task;
        }

        private void ReadLoop()
        {
            try
            {
                string line;
                while ((line = process.StandardOutput.ReadLine()) != null)
                {
                    Dictionary<string, object> message = json.Deserialize<Dictionary<string, object>>(line);
                    if (message == null || StringValue(message, "protocol") != Protocol)
                        throw new InvalidDataException("Invalid bridge protocol");
                    string type = StringValue(message, "type");
                    if (type == "response") HandleResponse(message);
                    else if (type == "event")
                    {
                        Action<Dictionary<string, object>> handler = EventReceived;
                        if (handler != null) handler(message);
                    }
                    else throw new InvalidDataException("Invalid bridge message type");
                }
            }
            catch { }
            finally
            {
                FailPending("App 后端连接已关闭。");
                Action handler = ConnectionClosed;
                if (handler != null) handler();
            }
        }

        private void HandleResponse(Dictionary<string, object> message)
        {
            string id = StringValue(message, "id");
            TaskCompletionSource<Dictionary<string, object>> source;
            if (string.IsNullOrEmpty(id) || !pending.TryRemove(id, out source)) return;
            bool ok = message.ContainsKey("ok") && Convert.ToBoolean(message["ok"], CultureInfo.InvariantCulture);
            if (ok)
            {
                source.TrySetResult(ObjectValue(message, "result"));
                return;
            }
            Dictionary<string, object> error = ObjectValue(message, "error");
            source.TrySetException(new BridgeException(
                StringValue(error, "code"), StringValue(error, "message")));
        }

        private void FailPending(string message)
        {
            foreach (KeyValuePair<string, TaskCompletionSource<Dictionary<string, object>>> pair in pending)
            {
                TaskCompletionSource<Dictionary<string, object>> source;
                if (pending.TryRemove(pair.Key, out source))
                    source.TrySetException(new BridgeException("connection_closed", message));
            }
        }

        internal static string StringValue(Dictionary<string, object> value, string key)
        {
            object raw;
            return value != null && value.TryGetValue(key, out raw) && raw != null
                ? Convert.ToString(raw, CultureInfo.InvariantCulture) : string.Empty;
        }

        internal static double DoubleValue(Dictionary<string, object> value, string key)
        {
            object raw;
            return value != null && value.TryGetValue(key, out raw) && raw != null
                ? Convert.ToDouble(raw, CultureInfo.InvariantCulture) : 0.0;
        }

        internal static int IntValue(Dictionary<string, object> value, string key)
        {
            object raw;
            return value != null && value.TryGetValue(key, out raw) && raw != null
                ? Convert.ToInt32(raw, CultureInfo.InvariantCulture) : 0;
        }

        internal static bool BoolValue(Dictionary<string, object> value, string key,
            bool fallback)
        {
            object raw;
            if (value == null || !value.TryGetValue(key, out raw) || raw == null)
                return fallback;
            try { return Convert.ToBoolean(raw, CultureInfo.InvariantCulture); }
            catch { return fallback; }
        }

        internal static Dictionary<string, object> ObjectValue(Dictionary<string, object> value, string key)
        {
            object raw;
            if (value != null && value.TryGetValue(key, out raw))
            {
                Dictionary<string, object> typed = raw as Dictionary<string, object>;
                if (typed != null) return typed;
            }
            return new Dictionary<string, object>();
        }

        internal static object[] ArrayValue(Dictionary<string, object> value, string key)
        {
            object raw;
            if (value != null && value.TryGetValue(key, out raw))
            {
                object[] array = raw as object[];
                if (array != null) return array;
                System.Collections.ArrayList list = raw as System.Collections.ArrayList;
                if (list != null) return list.ToArray();
            }
            return new object[0];
        }

        internal static string Quote(string value)
        {
            if (value == null) return "\"\"";
            StringBuilder result = new StringBuilder(value.Length + 2);
            result.Append('\"');
            int backslashes = 0;
            foreach (char character in value)
            {
                if (character == '\\')
                {
                    backslashes++;
                    continue;
                }
                if (character == '\"')
                {
                    result.Append('\\', backslashes * 2 + 1);
                    result.Append('\"');
                    backslashes = 0;
                    continue;
                }
                result.Append('\\', backslashes);
                backslashes = 0;
                result.Append(character);
            }
            result.Append('\\', backslashes * 2);
            result.Append('\"');
            return result.ToString();
        }

        internal static byte[] EncodeLineUtf8(string line)
        {
            return new UTF8Encoding(false, true).GetBytes((line ?? string.Empty) + "\n");
        }

        private void WriteLineUtf8(string line)
        {
            byte[] payload = EncodeLineUtf8(line);
            standardInput.Write(payload, 0, payload.Length);
            standardInput.Flush();
        }

        public void Dispose()
        {
            if (disposed) return;
            disposed = true;
            try
            {
                if (!process.HasExited)
                {
                    Dictionary<string, object> request = new Dictionary<string, object>();
                    request["protocol"] = Protocol;
                    request["type"] = "request";
                    request["id"] = Guid.NewGuid().ToString("N");
                    request["method"] = "shutdown";
                    request["params"] = new Dictionary<string, object>();
                    lock (writeLock)
                    {
                        WriteLineUtf8(json.Serialize(request));
                    }
                    process.WaitForExit(1800);
                }
            }
            catch { }
            try { job.Dispose(); } catch { }
            try { if (!process.HasExited) process.Kill(); } catch { }
            process.Dispose();
            FailPending("App 已关闭。");
        }
    }

    internal sealed class FlatButton : Button
    {
        private readonly Color normal;
        private readonly Color pressed;
        internal FlatButton(string text, Color background, Color foreground)
        {
            Text = text;
            normal = background;
            pressed = ControlPaint.Dark(background, 0.08f);
            BackColor = normal;
            ForeColor = foreground;
            FlatStyle = FlatStyle.Flat;
            FlatAppearance.BorderSize = 0;
            Height = 38;
            Cursor = Cursors.Hand;
            Font = new Font("Microsoft YaHei UI", 9F, FontStyle.Bold);
            UseVisualStyleBackColor = false;
        }
        protected override void OnMouseDown(MouseEventArgs e) { BackColor = pressed; base.OnMouseDown(e); }
        protected override void OnMouseUp(MouseEventArgs e) { BackColor = normal; base.OnMouseUp(e); }
        protected override void OnMouseLeave(EventArgs e) { BackColor = normal; base.OnMouseLeave(e); }
    }

    internal sealed class CardPanel : Panel
    {
        internal Color BorderColor = Color.FromArgb(53, 60, 70);
        internal CardPanel()
        {
            BackColor = Color.FromArgb(31, 35, 42);
            DoubleBuffered = true;
            Padding = new Padding(1);
        }
        protected override void OnPaint(PaintEventArgs e)
        {
            base.OnPaint(e);
            using (Pen pen = new Pen(BorderColor))
                e.Graphics.DrawRectangle(pen, 0, 0, Width - 1, Height - 1);
        }
    }

    internal sealed class RuntimeDetailsSnapshot
    {
        internal string Stage;
        internal string CurrentFile;
        internal string Role;
        internal string State;
        internal double? Completed;
        internal double? Total;
        internal double? Progress;
        internal double? ElapsedSeconds;
        internal double? UnitsPerMinute;
        internal double? AverageUnitSeconds;
        internal double? EtaSeconds;
        internal double? GpuUtilizationPercent;
        internal string GpuName;
        internal double? GpuMemoryUsedMb;
        internal double? GpuMemoryTotalMb;
        internal double? GpuTemperatureC;
        internal double? GpuPowerWatts;
        internal double? GpuPowerLimitWatts;
        internal double? CpuPercent;
        internal double? RamUsedMb;
        internal double? RamTotalMb;
        internal double? RamPercent;
        internal double? DiskReadMbPerSecond;
        internal double? DiskWriteMbPerSecond;

        internal void Clear()
        {
            Stage = null;
            CurrentFile = null;
            Role = null;
            State = null;
            Completed = null;
            Total = null;
            Progress = null;
            ElapsedSeconds = null;
            UnitsPerMinute = null;
            AverageUnitSeconds = null;
            EtaSeconds = null;
            GpuUtilizationPercent = null;
            GpuName = null;
            GpuMemoryUsedMb = null;
            GpuMemoryTotalMb = null;
            GpuTemperatureC = null;
            GpuPowerWatts = null;
            GpuPowerLimitWatts = null;
            CpuPercent = null;
            RamUsedMb = null;
            RamTotalMb = null;
            RamPercent = null;
            DiskReadMbPerSecond = null;
            DiskWriteMbPerSecond = null;
        }
    }

    internal sealed class MediaInspectionItem
    {
        internal string SelectionId;
        internal string FileName;
        internal string RelativePath;
        internal long? SizeBytes;
        internal double? DurationSeconds;
        internal int? Width;
        internal int? Height;
        internal double? FrameRate;
        internal string CodecName;
        internal string PixelFormat;
        internal long? BitRate;
        internal string ProbeState;

        internal static MediaInspectionItem FromBridge(Dictionary<string, object> value)
        {
            MediaInspectionItem item = new MediaInspectionItem();
            item.SelectionId = BridgeClient.StringValue(value, "selection_id");
            item.RelativePath = BridgeClient.StringValue(value, "relative_path");
            item.FileName = BridgeClient.StringValue(value, "file_name");
            if (string.IsNullOrEmpty(item.FileName) && !string.IsNullOrEmpty(item.RelativePath))
            {
                try { item.FileName = Path.GetFileName(item.RelativePath); }
                catch { item.FileName = item.RelativePath; }
            }
            item.SizeBytes = OptionalLong(value, "size_bytes");
            item.DurationSeconds = OptionalDouble(value, "duration_seconds");
            item.Width = OptionalInt(value, "width");
            item.Height = OptionalInt(value, "height");
            item.FrameRate = OptionalFrameRate(value, "frame_rate");
            item.CodecName = BridgeClient.StringValue(value, "codec_name");
            item.PixelFormat = BridgeClient.StringValue(value, "pixel_format");
            item.BitRate = OptionalLong(value, "bit_rate");
            item.ProbeState = BridgeClient.StringValue(value, "probe_state");
            return item;
        }

        private static int? OptionalInt(Dictionary<string, object> value, string key)
        {
            long? parsed = OptionalLong(value, key);
            if (!parsed.HasValue || parsed.Value < int.MinValue || parsed.Value > int.MaxValue)
                return null;
            return (int)parsed.Value;
        }

        private static long? OptionalLong(Dictionary<string, object> value, string key)
        {
            object raw;
            if (value == null || !value.TryGetValue(key, out raw) || raw == null || raw is bool)
                return null;
            try { return Convert.ToInt64(raw, CultureInfo.InvariantCulture); }
            catch { return null; }
        }

        private static double? OptionalDouble(Dictionary<string, object> value, string key)
        {
            object raw;
            if (value == null || !value.TryGetValue(key, out raw) || raw == null || raw is bool)
                return null;
            try
            {
                double parsed = Convert.ToDouble(raw, CultureInfo.InvariantCulture);
                if (double.IsNaN(parsed) || double.IsInfinity(parsed)) return null;
                return parsed;
            }
            catch { return null; }
        }

        private static double? OptionalFrameRate(Dictionary<string, object> value, string key)
        {
            object raw;
            if (value == null || !value.TryGetValue(key, out raw) || raw == null || raw is bool)
                return null;
            string text = Convert.ToString(raw, CultureInfo.InvariantCulture);
            int separator = text.IndexOf('/');
            if (separator > 0 && separator < text.Length - 1)
            {
                double numerator;
                double denominator;
                if (double.TryParse(text.Substring(0, separator), NumberStyles.Float,
                        CultureInfo.InvariantCulture, out numerator) &&
                    double.TryParse(text.Substring(separator + 1), NumberStyles.Float,
                        CultureInfo.InvariantCulture, out denominator) && denominator != 0.0)
                    return numerator / denominator;
            }
            return OptionalDouble(value, key);
        }
    }

    internal sealed class MediaGridView : DataGridView
    {
        internal MediaGridView()
        {
            DoubleBuffered = true;
        }
    }

    internal sealed class VideoSelectionDialog : Form
    {
        private static readonly Color WindowColor = Color.FromArgb(18, 21, 26);
        private static readonly Color SurfaceColor = Color.FromArgb(27, 31, 37);
        private static readonly Color MutedColor = Color.FromArgb(158, 166, 178);
        private static readonly Color TextColor = Color.FromArgb(241, 244, 248);
        private static readonly Color AccentColor = Color.FromArgb(66, 133, 244);
        private readonly List<MediaInspectionItem> items;
        private readonly HashSet<string> selectedVideoIds;
        private readonly long totalBytes;
        private readonly MediaGridView videoGrid;
        private readonly Label selectionSummaryLabel;
        private readonly FlatButton confirmButton;
        private bool updatingChecks;

        internal VideoSelectionDialog(string mediaRoot, IList<MediaInspectionItem> sourceItems,
            ICollection<string> initialSelection, long inspectedTotalBytes)
        {
            items = new List<MediaInspectionItem>(sourceItems ?? new List<MediaInspectionItem>());
            selectedVideoIds = new HashSet<string>(StringComparer.Ordinal);
            if (initialSelection != null)
            {
                foreach (string selectionId in initialSelection)
                    if (!string.IsNullOrEmpty(selectionId)) selectedVideoIds.Add(selectionId);
            }
            else
            {
                foreach (MediaInspectionItem item in items)
                    if (!string.IsNullOrEmpty(item.SelectionId))
                        selectedVideoIds.Add(item.SelectionId);
            }
            totalBytes = inspectedTotalBytes >= 0 ? inspectedTotalBytes : SumAllBytes();

            Text = "选择要分析的视频";
            Icon = SystemIcons.Application;
            StartPosition = FormStartPosition.CenterParent;
            FormBorderStyle = FormBorderStyle.Sizable;
            ClientSize = new Size(1180, 640);
            MinimumSize = new Size(900, 520);
            BackColor = WindowColor;
            ForeColor = TextColor;
            Font = new Font("Microsoft YaHei UI", 9F, FontStyle.Regular);
            AutoScaleMode = AutoScaleMode.Dpi;
            ShowInTaskbar = false;
            MinimizeBox = false;
            KeyPreview = true;
            AccessibleName = "选择要分析的视频";
            AccessibleDescription = "查看视频参数并勾选本次需要分析的视频";

            TableLayoutPanel root = new TableLayoutPanel();
            root.Dock = DockStyle.Fill;
            root.Padding = new Padding(24, 20, 24, 18);
            root.ColumnCount = 1;
            root.RowCount = 3;
            root.RowStyles.Add(new RowStyle(SizeType.Absolute, 94F));
            root.RowStyles.Add(new RowStyle(SizeType.Percent, 100F));
            root.RowStyles.Add(new RowStyle(SizeType.Absolute, 66F));
            Controls.Add(root);

            Panel header = new Panel();
            header.Dock = DockStyle.Fill;
            Label title = MakeDialogLabel("选择要分析的视频", 16F, FontStyle.Bold, TextColor);
            title.Location = new Point(0, 0);
            title.AutoSize = true;
            header.Controls.Add(title);
            Label rootLabel = MakeDialogLabel(string.IsNullOrEmpty(mediaRoot) ? "—" : mediaRoot,
                8.5F, FontStyle.Regular, MutedColor);
            rootLabel.Location = new Point(1, 34);
            rootLabel.Size = new Size(650, 22);
            rootLabel.AutoEllipsis = true;
            rootLabel.AccessibleName = "已检查的素材文件夹";
            rootLabel.AccessibleDescription = string.IsNullOrEmpty(mediaRoot) ? "—" : mediaRoot;
            header.Controls.Add(rootLabel);
            selectionSummaryLabel = MakeDialogLabel("", 10F, FontStyle.Bold, TextColor);
            selectionSummaryLabel.Location = new Point(1, 63);
            selectionSummaryLabel.Size = new Size(720, 25);
            selectionSummaryLabel.AccessibleName = "视频选择摘要";
            header.Controls.Add(selectionSummaryLabel);

            FlatButton selectNoneButton = new FlatButton("全不选", Color.FromArgb(48, 55, 65), TextColor);
            selectNoneButton.Anchor = AnchorStyles.Top | AnchorStyles.Right;
            selectNoneButton.Size = new Size(92, 34);
            selectNoneButton.Location = new Point(header.Width - 92, 47);
            selectNoneButton.AccessibleName = "取消选择全部视频";
            selectNoneButton.Click += delegate { SetAllChecks(false); };
            header.Controls.Add(selectNoneButton);
            FlatButton selectAllButton = new FlatButton("全选", Color.FromArgb(48, 55, 65), TextColor);
            selectAllButton.Anchor = AnchorStyles.Top | AnchorStyles.Right;
            selectAllButton.Size = new Size(82, 34);
            selectAllButton.Location = new Point(header.Width - 184, 47);
            selectAllButton.AccessibleName = "选择全部视频";
            selectAllButton.Click += delegate { SetAllChecks(true); };
            header.Controls.Add(selectAllButton);
            header.Resize += delegate
            {
                selectNoneButton.Left = Math.Max(700, header.Width - selectNoneButton.Width);
                selectAllButton.Left = Math.Max(600, selectNoneButton.Left - selectAllButton.Width - 10);
            };
            root.Controls.Add(header, 0, 0);

            videoGrid = BuildVideoGrid();
            root.Controls.Add(videoGrid, 0, 1);

            Panel footer = new Panel();
            footer.Dock = DockStyle.Fill;
            Label note = MakeDialogLabel("参数暂不可用的视频仍可选择，开始分析时会再次检查。",
                8.5F, FontStyle.Regular, MutedColor);
            note.Location = new Point(0, 21);
            note.Size = new Size(540, 24);
            note.AccessibleName = "视频参数读取说明";
            footer.Controls.Add(note);
            FlatButton cancelButton = new FlatButton("取消", Color.FromArgb(48, 55, 65), TextColor);
            cancelButton.Anchor = AnchorStyles.Top | AnchorStyles.Right;
            cancelButton.Size = new Size(92, 38);
            cancelButton.Location = new Point(footer.Width - 204, 14);
            cancelButton.DialogResult = DialogResult.Cancel;
            cancelButton.AccessibleName = "取消修改视频选择";
            footer.Controls.Add(cancelButton);
            confirmButton = new FlatButton("确认所选", AccentColor, Color.White);
            confirmButton.Anchor = AnchorStyles.Top | AnchorStyles.Right;
            confirmButton.Size = new Size(102, 38);
            confirmButton.Location = new Point(footer.Width - 102, 14);
            confirmButton.DialogResult = DialogResult.OK;
            confirmButton.AccessibleName = "确认本次要分析的视频";
            footer.Controls.Add(confirmButton);
            footer.Resize += delegate
            {
                confirmButton.Left = Math.Max(690, footer.Width - confirmButton.Width);
                cancelButton.Left = Math.Max(588, confirmButton.Left - cancelButton.Width - 10);
            };
            root.Controls.Add(footer, 0, 2);

            AcceptButton = confirmButton;
            CancelButton = cancelButton;
            PopulateRows();
            UpdateSelectionSummary();
        }

        internal string[] SelectedVideoIds
        {
            get
            {
                List<string> ordered = new List<string>();
                foreach (MediaInspectionItem item in items)
                    if (!string.IsNullOrEmpty(item.SelectionId) &&
                        selectedVideoIds.Contains(item.SelectionId))
                        ordered.Add(item.SelectionId);
                return ordered.ToArray();
            }
        }

        private MediaGridView BuildVideoGrid()
        {
            MediaGridView grid = new MediaGridView();
            grid.Dock = DockStyle.Fill;
            grid.BackgroundColor = SurfaceColor;
            grid.BorderStyle = BorderStyle.FixedSingle;
            grid.GridColor = Color.FromArgb(53, 60, 70);
            grid.ForeColor = TextColor;
            grid.DefaultCellStyle.BackColor = Color.FromArgb(31, 35, 42);
            grid.DefaultCellStyle.ForeColor = TextColor;
            grid.DefaultCellStyle.SelectionBackColor = Color.FromArgb(48, 74, 113);
            grid.DefaultCellStyle.SelectionForeColor = Color.White;
            grid.DefaultCellStyle.Padding = new Padding(4, 0, 4, 0);
            grid.DefaultCellStyle.NullValue = "—";
            grid.ColumnHeadersDefaultCellStyle.BackColor = Color.FromArgb(38, 43, 51);
            grid.ColumnHeadersDefaultCellStyle.ForeColor = TextColor;
            grid.ColumnHeadersDefaultCellStyle.Font = new Font("Microsoft YaHei UI", 8.5F, FontStyle.Bold);
            grid.ColumnHeadersHeight = 38;
            grid.ColumnHeadersHeightSizeMode = DataGridViewColumnHeadersHeightSizeMode.DisableResizing;
            grid.RowTemplate.Height = 34;
            grid.RowHeadersVisible = false;
            grid.AllowUserToAddRows = false;
            grid.AllowUserToDeleteRows = false;
            grid.AllowUserToResizeRows = false;
            grid.AutoGenerateColumns = false;
            grid.EnableHeadersVisualStyles = false;
            grid.MultiSelect = false;
            grid.SelectionMode = DataGridViewSelectionMode.FullRowSelect;
            grid.EditMode = DataGridViewEditMode.EditOnEnter;
            grid.ShowCellToolTips = true;
            grid.AccessibleName = "文件夹中的全部视频及参数";
            grid.AccessibleDescription = "使用空格切换当前视频，或使用全选与全不选按钮";

            DataGridViewCheckBoxColumn selected = new DataGridViewCheckBoxColumn();
            selected.Name = "Selected";
            selected.HeaderText = "选择";
            selected.Width = 58;
            selected.MinimumWidth = 58;
            selected.Frozen = true;
            selected.SortMode = DataGridViewColumnSortMode.NotSortable;
            grid.Columns.Add(selected);
            grid.Columns.Add(TextColumn("FileName", "文件名", 190));
            grid.Columns.Add(TextColumn("RelativePath", "相对路径", 220));
            grid.Columns.Add(TextColumn("Duration", "时长", 82));
            grid.Columns.Add(TextColumn("Resolution", "分辨率", 104));
            grid.Columns.Add(TextColumn("FrameRate", "帧率", 76));
            grid.Columns.Add(TextColumn("Codec", "编码", 92));
            grid.Columns.Add(TextColumn("PixelFormat", "像素格式", 112));
            grid.Columns.Add(TextColumn("BitRate", "码率", 96));
            grid.Columns.Add(TextColumn("FileSize", "大小", 96));
            grid.Columns.Add(TextColumn("ProbeState", "读取状态", 126));

            grid.CurrentCellDirtyStateChanged += delegate
            {
                if (grid.IsCurrentCellDirty) grid.CommitEdit(DataGridViewDataErrorContexts.Commit);
            };
            grid.CellValueChanged += delegate(object sender, DataGridViewCellEventArgs e)
            {
                if (!updatingChecks && e.RowIndex >= 0 && e.ColumnIndex == 0)
                    ApplyRowCheck(e.RowIndex);
            };
            grid.KeyDown += delegate(object sender, KeyEventArgs e)
            {
                if (e.Control && e.KeyCode == Keys.A)
                {
                    SetAllChecks(true);
                    e.Handled = true;
                    e.SuppressKeyPress = true;
                }
                else if (e.KeyCode == Keys.Space && grid.CurrentCell != null &&
                    grid.CurrentCell.RowIndex >= 0)
                {
                    int rowIndex = grid.CurrentCell.RowIndex;
                    bool current = Convert.ToBoolean(grid.Rows[rowIndex].Cells[0].Value,
                        CultureInfo.InvariantCulture);
                    grid.Rows[rowIndex].Cells[0].Value = !current;
                    e.Handled = true;
                    e.SuppressKeyPress = true;
                }
            };
            return grid;
        }

        private static DataGridViewTextBoxColumn TextColumn(string name, string title, int width)
        {
            DataGridViewTextBoxColumn column = new DataGridViewTextBoxColumn();
            column.Name = name;
            column.HeaderText = title;
            column.Width = width;
            column.MinimumWidth = Math.Min(width, 60);
            column.ReadOnly = true;
            column.SortMode = DataGridViewColumnSortMode.NotSortable;
            column.DefaultCellStyle.WrapMode = DataGridViewTriState.False;
            return column;
        }

        private void PopulateRows()
        {
            updatingChecks = true;
            try
            {
                videoGrid.Rows.Clear();
                foreach (MediaInspectionItem item in items)
                {
                    bool isSelected = !string.IsNullOrEmpty(item.SelectionId) &&
                        selectedVideoIds.Contains(item.SelectionId);
                    int rowIndex = videoGrid.Rows.Add(
                        isSelected,
                        ValueOrDash(item.FileName),
                        ValueOrDash(item.RelativePath),
                        FormatDuration(item.DurationSeconds),
                        FormatResolution(item.Width, item.Height),
                        FormatFrameRate(item.FrameRate),
                        ValueOrDash(item.CodecName),
                        ValueOrDash(item.PixelFormat),
                        FormatBitRate(item.BitRate),
                        FormatBytes(item.SizeBytes),
                        ProbeStateText(item.ProbeState));
                    DataGridViewRow row = videoGrid.Rows[rowIndex];
                    row.Tag = item;
                    row.Cells[1].ToolTipText = ValueOrDash(item.FileName);
                    row.Cells[2].ToolTipText = ValueOrDash(item.RelativePath);
                    row.Cells[10].ToolTipText = ProbeStateDescription(item.ProbeState);
                    UpdateRowAccessibility(row, item, isSelected);
                }
            }
            finally { updatingChecks = false; }
        }

        private void ApplyRowCheck(int rowIndex)
        {
            if (rowIndex < 0 || rowIndex >= videoGrid.Rows.Count) return;
            DataGridViewRow row = videoGrid.Rows[rowIndex];
            MediaInspectionItem item = row.Tag as MediaInspectionItem;
            if (item == null || string.IsNullOrEmpty(item.SelectionId)) return;
            bool isSelected = Convert.ToBoolean(row.Cells[0].Value, CultureInfo.InvariantCulture);
            if (isSelected) selectedVideoIds.Add(item.SelectionId);
            else selectedVideoIds.Remove(item.SelectionId);
            UpdateRowAccessibility(row, item, isSelected);
            UpdateSelectionSummary();
        }

        private void SetAllChecks(bool isSelected)
        {
            updatingChecks = true;
            try
            {
                selectedVideoIds.Clear();
                foreach (DataGridViewRow row in videoGrid.Rows)
                {
                    MediaInspectionItem item = row.Tag as MediaInspectionItem;
                    bool canSelect = item != null && !string.IsNullOrEmpty(item.SelectionId);
                    bool rowSelected = isSelected && canSelect;
                    row.Cells[0].Value = rowSelected;
                    if (rowSelected) selectedVideoIds.Add(item.SelectionId);
                    if (item != null) UpdateRowAccessibility(row, item, rowSelected);
                }
            }
            finally { updatingChecks = false; }
            UpdateSelectionSummary();
        }

        private void UpdateSelectionSummary()
        {
            long selectedBytes = 0;
            int selectedCount = 0;
            foreach (MediaInspectionItem item in items)
            {
                if (string.IsNullOrEmpty(item.SelectionId) ||
                    !selectedVideoIds.Contains(item.SelectionId)) continue;
                selectedCount++;
                if (item.SizeBytes.HasValue && item.SizeBytes.Value > 0)
                    selectedBytes += item.SizeBytes.Value;
            }
            selectionSummaryLabel.Text = "已选 " + selectedCount.ToString(CultureInfo.InvariantCulture) +
                " / " + items.Count.ToString(CultureInfo.InvariantCulture) + " 个视频  ·  " +
                FormatBytes(selectedBytes) + " / 全部 " + FormatBytes(totalBytes);
            selectionSummaryLabel.AccessibleDescription = selectionSummaryLabel.Text;
            confirmButton.Enabled = selectedCount > 0;
            confirmButton.AccessibleDescription = selectedCount > 0
                ? "确认分析当前选择的 " + selectedCount.ToString(CultureInfo.InvariantCulture) + " 个视频"
                : "至少选择一个视频后才能确认";
        }

        private long SumAllBytes()
        {
            long sum = 0;
            foreach (MediaInspectionItem item in items)
                if (item.SizeBytes.HasValue && item.SizeBytes.Value > 0) sum += item.SizeBytes.Value;
            return sum;
        }

        private static void UpdateRowAccessibility(DataGridViewRow row,
            MediaInspectionItem item, bool isSelected)
        {
            string description = (isSelected ? "已选择" : "未选择") + "，" +
                ValueOrDash(item.FileName) + "，位置 " + ValueOrDash(item.RelativePath) +
                "，时长 " + FormatDuration(item.DurationSeconds) +
                "，分辨率 " + FormatResolution(item.Width, item.Height) +
                "，帧率 " + FormatFrameRate(item.FrameRate) +
                "，编码 " + ValueOrDash(item.CodecName) +
                "，像素格式 " + ValueOrDash(item.PixelFormat) +
                "，码率 " + FormatBitRate(item.BitRate) +
                "，大小 " + FormatBytes(item.SizeBytes) +
                "，" + ProbeStateDescription(item.ProbeState);
            row.AccessibilityObject.Name = description;
            row.Cells[0].AccessibilityObject.Name =
                (isSelected ? "已选择 " : "未选择 ") + ValueOrDash(item.FileName);
            row.Cells[2].AccessibilityObject.Name =
                "相对路径 " + ValueOrDash(item.RelativePath);
        }

        private static string ProbeStateText(string state)
        {
            return state == "ready" ? "参数已读取" : "参数暂不可用";
        }

        private static string ProbeStateDescription(string state)
        {
            return state == "ready" ? "视频参数读取成功" : "视频参数暂时无法读取";
        }

        private static string ValueOrDash(string value)
        {
            return string.IsNullOrWhiteSpace(value) ? "—" : value;
        }

        private static string FormatDuration(double? secondsValue)
        {
            if (!secondsValue.HasValue || secondsValue.Value < 0.0 ||
                secondsValue.Value > TimeSpan.MaxValue.TotalSeconds) return "—";
            TimeSpan value = TimeSpan.FromSeconds(secondsValue.Value);
            if (value.TotalHours >= 1.0)
                return ((int)value.TotalHours).ToString("00", CultureInfo.InvariantCulture) + ":" +
                    value.Minutes.ToString("00", CultureInfo.InvariantCulture) + ":" +
                    value.Seconds.ToString("00", CultureInfo.InvariantCulture);
            return value.Minutes.ToString("00", CultureInfo.InvariantCulture) + ":" +
                value.Seconds.ToString("00", CultureInfo.InvariantCulture);
        }

        private static string FormatResolution(int? width, int? height)
        {
            if (!width.HasValue || !height.HasValue || width.Value <= 0 || height.Value <= 0)
                return "—";
            return width.Value.ToString(CultureInfo.InvariantCulture) + " × " +
                height.Value.ToString(CultureInfo.InvariantCulture);
        }

        private static string FormatFrameRate(double? frameRate)
        {
            if (!frameRate.HasValue || frameRate.Value <= 0.0) return "—";
            return frameRate.Value.ToString("0.###", CultureInfo.InvariantCulture) + " fps";
        }

        private static string FormatBitRate(long? bitsPerSecond)
        {
            if (!bitsPerSecond.HasValue || bitsPerSecond.Value < 0) return "—";
            if (bitsPerSecond.Value >= 1000000)
                return (bitsPerSecond.Value / 1000000.0).ToString("0.##", CultureInfo.InvariantCulture) + " Mbps";
            if (bitsPerSecond.Value >= 1000)
                return (bitsPerSecond.Value / 1000.0).ToString("0", CultureInfo.InvariantCulture) + " kbps";
            return bitsPerSecond.Value.ToString(CultureInfo.InvariantCulture) + " bps";
        }

        private static string FormatBytes(long? bytes)
        {
            if (!bytes.HasValue || bytes.Value < 0) return "—";
            return FormatBytes(bytes.Value);
        }

        private static string FormatBytes(long bytes)
        {
            if (bytes >= 1073741824L)
                return (bytes / 1073741824.0).ToString("0.##", CultureInfo.InvariantCulture) + " GB";
            if (bytes >= 1048576L)
                return (bytes / 1048576.0).ToString("0.##", CultureInfo.InvariantCulture) + " MB";
            if (bytes >= 1024L)
                return (bytes / 1024.0).ToString("0.##", CultureInfo.InvariantCulture) + " KB";
            return bytes.ToString(CultureInfo.InvariantCulture) + " B";
        }

        private static Label MakeDialogLabel(string text, float size, FontStyle style, Color color)
        {
            Label label = new Label();
            label.Text = text;
            label.Font = new Font("Microsoft YaHei UI", size, style);
            label.ForeColor = color;
            label.BackColor = Color.Transparent;
            return label;
        }

        protected override void OnShown(EventArgs e)
        {
            base.OnShown(e);
            if (videoGrid.Rows.Count > 0)
            {
                videoGrid.CurrentCell = videoGrid.Rows[0].Cells[0];
                videoGrid.Focus();
            }
        }
    }

    internal sealed class MainForm : Form
    {
        private const float RuntimeDetailsHeight = 158F;
        private static readonly Color WindowColor = Color.FromArgb(18, 21, 26);
        private static readonly Color SurfaceColor = Color.FromArgb(27, 31, 37);
        private static readonly Color MutedColor = Color.FromArgb(158, 166, 178);
        private static readonly Color TextColor = Color.FromArgb(241, 244, 248);
        private static readonly Color AccentColor = Color.FromArgb(66, 133, 244);
        private static readonly Color SuccessColor = Color.FromArgb(62, 181, 126);
        private readonly AppConfig config;
        private readonly BridgeClient bridge;
        private readonly RuntimeDetailsSnapshot runtimeDetails = new RuntimeDetailsSnapshot();
        private TableLayoutPanel rootLayout;
        private Control runtimeDetailsPanel;
        private FlatButton detailsToggleButton;
        private Label runtimeTaskTitleLabel;
        private Label runtimeStageLabel;
        private Label runtimeFileLabel;
        private Label runtimeRoleLabel;
        private Label runtimeCompletedLabel;
        private Label runtimePercentLabel;
        private Label runtimeElapsedLabel;
        private Label runtimeSpeedLabel;
        private Label runtimeAverageLabel;
        private Label runtimeEtaLabel;
        private Label runtimeGpuUtilizationLabel;
        private Label runtimeGpuTitleLabel;
        private Label runtimeGpuMemoryLabel;
        private Label runtimeGpuTemperatureLabel;
        private Label runtimeGpuPowerLabel;
        private Label runtimeSystemTitleLabel;
        private Label runtimeCpuLabel;
        private Label runtimeRamLabel;
        private Label runtimeDiskReadLabel;
        private Label runtimeDiskWriteLabel;
        private TextBox searchBox;
        private FlatButton searchButton;
        private FlatButton chooseFolderButton;
        private FlatButton modifySelectionButton;
        private FlatButton analyzeButton;
        private FlatButton cancelButton;
        private ComboBox reviewModeComboBox;
        private Label folderLabel;
        private Label selectionSummaryLabel;
        private Label libraryCountLabel;
        private Label libraryPathLabel;
        private Label resultTitle;
        private Label emptyTitle;
        private Label emptyBody;
        private FlowLayoutPanel resultsFlow;
        private Label statusLabel;
        private Label stageLabel;
        private Label progressTextLabel;
        private ProgressBar progressBar;
        private Panel statusDot;
        private string selectedFolder;
        private readonly List<MediaInspectionItem> inspectedVideos =
            new List<MediaInspectionItem>();
        private readonly HashSet<string> selectedVideoIds =
            new HashSet<string>(StringComparer.Ordinal);
        private long inspectedTotalBytes;
        private string analysisReviewMode = "standard";
        private bool analysisRunning;
        private bool searchRunning;
        private bool folderInspectionRunning;
        private bool closing;
        private bool detailsExpanded;

        internal MainForm(AppConfig config, string configPath)
        {
            this.config = config;
            Text = "本地视频语义";
            Icon = LoadAppIcon();
            StartPosition = FormStartPosition.CenterScreen;
            ClientSize = new Size(1280, 800);
            MinimumSize = new Size(1024, 680);
            BackColor = WindowColor;
            ForeColor = TextColor;
            Font = new Font("Microsoft YaHei UI", 9F, FontStyle.Regular);
            AutoScaleMode = AutoScaleMode.Dpi;
            KeyPreview = true;
            BuildInterface();
            bridge = new BridgeClient(config, configPath);
            bridge.EventReceived += OnBridgeEvent;
            bridge.ConnectionClosed += OnBridgeClosed;
            Shown += async delegate { await LoadLibraryAsync(); };
            FormClosing += OnFormClosing;
        }

        private Icon LoadAppIcon()
        {
            try
            {
                string path = Path.Combine(AppDomain.CurrentDomain.BaseDirectory,
                    "Native Video Semantic.ico");
                if (File.Exists(path)) return new Icon(path);
            }
            catch { }
            return SystemIcons.Application;
        }

        private void BuildInterface()
        {
            rootLayout = new TableLayoutPanel();
            rootLayout.Dock = DockStyle.Fill;
            rootLayout.BackColor = WindowColor;
            rootLayout.ColumnCount = 1;
            rootLayout.RowCount = 4;
            rootLayout.RowStyles.Add(new RowStyle(SizeType.Absolute, 92F));
            rootLayout.RowStyles.Add(new RowStyle(SizeType.Percent, 100F));
            rootLayout.RowStyles.Add(new RowStyle(SizeType.Absolute, 0F));
            rootLayout.RowStyles.Add(new RowStyle(SizeType.Absolute, 72F));
            Controls.Add(rootLayout);

            rootLayout.Controls.Add(BuildHeader(), 0, 0);
            rootLayout.Controls.Add(BuildContent(), 0, 1);
            runtimeDetailsPanel = BuildRuntimeDetails();
            runtimeDetailsPanel.Visible = false;
            rootLayout.Controls.Add(runtimeDetailsPanel, 0, 2);
            rootLayout.Controls.Add(BuildStatusBar(), 0, 3);
        }

        private Control BuildHeader()
        {
            Panel header = new Panel();
            header.Dock = DockStyle.Fill;
            header.Padding = new Padding(28, 18, 28, 14);
            header.BackColor = SurfaceColor;

            TableLayoutPanel layout = new TableLayoutPanel();
            layout.Dock = DockStyle.Fill;
            layout.ColumnCount = 3;
            layout.RowCount = 1;
            layout.ColumnStyles.Add(new ColumnStyle(SizeType.Absolute, 292F));
            layout.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 100F));
            layout.ColumnStyles.Add(new ColumnStyle(SizeType.Absolute, 112F));
            header.Controls.Add(layout);

            Panel brand = new Panel();
            brand.Dock = DockStyle.Fill;
            Label title = MakeLabel("本地视频语义", 18F, FontStyle.Bold, TextColor);
            title.Location = new Point(0, 0);
            title.AutoSize = true;
            Label subtitle = MakeLabel("离线分析画面 · 中英文检索", 9F, FontStyle.Regular, MutedColor);
            subtitle.Location = new Point(1, 34);
            subtitle.AutoSize = true;
            brand.Controls.Add(title);
            brand.Controls.Add(subtitle);
            layout.Controls.Add(brand, 0, 0);

            CardPanel searchSurface = new CardPanel();
            searchSurface.Dock = DockStyle.Fill;
            searchSurface.Margin = new Padding(8, 3, 12, 3);
            searchSurface.Padding = new Padding(14, 9, 12, 7);
            searchBox = new TextBox();
            searchBox.Dock = DockStyle.Fill;
            searchBox.BorderStyle = BorderStyle.None;
            searchBox.BackColor = searchSurface.BackColor;
            searchBox.ForeColor = TextColor;
            searchBox.Font = new Font("Microsoft YaHei UI", 11F);
            searchBox.AccessibleName = "语义搜索";
            searchBox.AccessibleDescription = "用中文或英文描述想找的画面";
            SetCueBanner(searchBox, "描述想找的画面，例如：雪地里的小屋");
            searchBox.KeyDown += delegate(object sender, KeyEventArgs e)
            {
                if (e.KeyCode == Keys.Enter)
                {
                    e.SuppressKeyPress = true;
                    BeginSearch();
                }
            };
            searchSurface.Controls.Add(searchBox);
            layout.Controls.Add(searchSurface, 1, 0);

            searchButton = new FlatButton("搜索", AccentColor, Color.White);
            searchButton.Dock = DockStyle.Fill;
            searchButton.Margin = new Padding(0, 3, 0, 3);
            searchButton.AccessibleName = "开始语义搜索";
            searchButton.Click += delegate { BeginSearch(); };
            layout.Controls.Add(searchButton, 2, 0);
            return header;
        }

        private Control BuildContent()
        {
            TableLayoutPanel layout = new TableLayoutPanel();
            layout.Dock = DockStyle.Fill;
            layout.Padding = new Padding(24, 20, 24, 16);
            layout.ColumnCount = 2;
            layout.RowCount = 1;
            layout.ColumnStyles.Add(new ColumnStyle(SizeType.Absolute, 296F));
            layout.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 100F));
            layout.Controls.Add(BuildLibraryPanel(), 0, 0);
            layout.Controls.Add(BuildResultsPanel(), 1, 0);
            return layout;
        }

        private Control BuildLibraryPanel()
        {
            CardPanel panel = new CardPanel();
            panel.Dock = DockStyle.Fill;
            panel.Margin = new Padding(0, 0, 18, 0);
            panel.Padding = new Padding(20);

            Label heading = MakeLabel("本地素材", 12F, FontStyle.Bold, TextColor);
            heading.AutoSize = true;
            heading.Location = new Point(20, 20);
            panel.Controls.Add(heading);

            Label help = MakeLabel("选择一个视频文件夹。原片不会复制或上传。",
                9F, FontStyle.Regular, MutedColor);
            help.Location = new Point(20, 52);
            help.Size = new Size(236, 46);
            panel.Controls.Add(help);

            chooseFolderButton = new FlatButton("选择视频文件夹", Color.FromArgb(48, 55, 65), TextColor);
            chooseFolderButton.Location = new Point(20, 106);
            chooseFolderButton.Size = new Size(236, 40);
            chooseFolderButton.AccessibleName = "选择本地视频文件夹";
            chooseFolderButton.Click += delegate { ChooseFolder(); };
            panel.Controls.Add(chooseFolderButton);

            folderLabel = MakeLabel("尚未选择新的素材文件夹", 8.5F, FontStyle.Regular, MutedColor);
            folderLabel.Location = new Point(20, 154);
            folderLabel.Size = new Size(236, 32);
            folderLabel.AutoEllipsis = true;
            folderLabel.AccessibleName = "新素材文件夹";
            folderLabel.AccessibleDescription = "尚未选择新的素材文件夹";
            panel.Controls.Add(folderLabel);

            selectionSummaryLabel = MakeLabel("尚未读取视频列表", 8.5F,
                FontStyle.Bold, MutedColor);
            selectionSummaryLabel.Location = new Point(20, 190);
            selectionSummaryLabel.Size = new Size(236, 24);
            selectionSummaryLabel.AutoEllipsis = true;
            selectionSummaryLabel.AccessibleName = "本次视频选择摘要";
            selectionSummaryLabel.AccessibleDescription = "尚未读取视频列表";
            panel.Controls.Add(selectionSummaryLabel);

            modifySelectionButton = new FlatButton("查看与修改", Color.FromArgb(48, 55, 65), TextColor);
            modifySelectionButton.Location = new Point(20, 218);
            modifySelectionButton.Size = new Size(236, 34);
            modifySelectionButton.Enabled = false;
            modifySelectionButton.AccessibleName = "查看并修改本次分析的视频选择";
            modifySelectionButton.Click += delegate { ShowVideoSelectionDialog(); };
            panel.Controls.Add(modifySelectionButton);

            analyzeButton = new FlatButton("开始分析（0）", AccentColor, Color.White);
            analyzeButton.Location = new Point(20, 262);
            analyzeButton.Size = new Size(236, 42);
            analyzeButton.Enabled = false;
            analyzeButton.AccessibleName = "分析所选本地视频";
            analyzeButton.Click += async delegate { await StartAnalysisAsync(); };
            panel.Controls.Add(analyzeButton);

            cancelButton = new FlatButton("停止分析", Color.FromArgb(66, 47, 51), Color.FromArgb(255, 196, 204));
            cancelButton.Location = new Point(20, 262);
            cancelButton.Size = new Size(236, 42);
            cancelButton.Visible = false;
            cancelButton.AccessibleName = "停止当前分析";
            cancelButton.Click += async delegate { await CancelAnalysisAsync(); };
            panel.Controls.Add(cancelButton);

            Panel divider = new Panel();
            divider.BackColor = Color.FromArgb(52, 58, 67);
            divider.Location = new Point(20, 325);
            divider.Size = new Size(236, 1);
            panel.Controls.Add(divider);

            Label active = MakeLabel("当前可搜索素材库", 9F, FontStyle.Bold, MutedColor);
            active.Location = new Point(20, 344);
            active.AutoSize = true;
            panel.Controls.Add(active);
            libraryCountLabel = MakeLabel("正在验证…", 16F, FontStyle.Bold, TextColor);
            libraryCountLabel.Location = new Point(20, 372);
            libraryCountLabel.Size = new Size(236, 36);
            panel.Controls.Add(libraryCountLabel);
            libraryPathLabel = MakeLabel("", 8.5F, FontStyle.Regular, MutedColor);
            libraryPathLabel.Location = new Point(20, 412);
            libraryPathLabel.Size = new Size(236, 42);
            libraryPathLabel.AutoEllipsis = true;
            panel.Controls.Add(libraryPathLabel);

            Label reviewModeLabel = MakeLabel("审核级别", 8.5F,
                FontStyle.Bold, MutedColor);
            reviewModeLabel.Location = new Point(20, 464);
            reviewModeLabel.AutoSize = true;
            reviewModeLabel.AccessibleName = "审核级别";
            panel.Controls.Add(reviewModeLabel);

            reviewModeComboBox = new ComboBox();
            reviewModeComboBox.Location = new Point(20, 484);
            reviewModeComboBox.Size = new Size(236, 30);
            reviewModeComboBox.DropDownStyle = ComboBoxStyle.DropDownList;
            reviewModeComboBox.FlatStyle = FlatStyle.Flat;
            reviewModeComboBox.BackColor = SurfaceColor;
            reviewModeComboBox.ForeColor = TextColor;
            reviewModeComboBox.Font = new Font("Microsoft YaHei UI", 8.5F);
            reviewModeComboBox.Items.Add("快速识别 · 仅 Qwen，未审核");
            reviewModeComboBox.Items.Add("标准双审 · Qwen + Gemma（默认）");
            reviewModeComboBox.Items.Add("冲突复核 · 仅复核真实分歧");
            reviewModeComboBox.SelectedIndex = 1;
            reviewModeComboBox.AccessibleName = "审核级别选择";
            reviewModeComboBox.AccessibleDescription =
                "快速识别仅调用 Qwen 且结果未审核；标准双审为默认；冲突复核仅对真实分歧调用 Gemma 裁决";
            panel.Controls.Add(reviewModeComboBox);

            Label reviewModeHelp = MakeLabel(
                "分析开始后将锁定选择；快速识别不能自动剪辑",
                7.5F, FontStyle.Regular, MutedColor);
            reviewModeHelp.Location = new Point(20, 518);
            reviewModeHelp.Size = new Size(236, 24);
            reviewModeHelp.AutoEllipsis = true;
            reviewModeHelp.AccessibleName = "审核级别说明";
            panel.Controls.Add(reviewModeHelp);

            Label privacy = MakeLabel("仅分析画面，不分析音频\r\n模型与素材全程保持本地",
                8.5F, FontStyle.Regular, MutedColor);
            privacy.Anchor = AnchorStyles.Left | AnchorStyles.Bottom;
            privacy.Location = new Point(20, panel.Height - 72);
            privacy.Size = new Size(236, 44);
            panel.Resize += delegate { privacy.Top = Math.Max(462, panel.Height - 72); };
            panel.Controls.Add(privacy);
            return panel;
        }

        private Control BuildResultsPanel()
        {
            CardPanel panel = new CardPanel();
            panel.Dock = DockStyle.Fill;
            panel.Margin = new Padding(0);
            panel.Padding = new Padding(20);

            resultTitle = MakeLabel("搜索画面", 12F, FontStyle.Bold, TextColor);
            resultTitle.Location = new Point(20, 18);
            resultTitle.AutoSize = true;
            panel.Controls.Add(resultTitle);

            Label explanation = MakeLabel("相关度用于排序，不代表事实置信度",
                8.5F, FontStyle.Regular, MutedColor);
            explanation.Anchor = AnchorStyles.Top | AnchorStyles.Right;
            explanation.AutoSize = true;
            explanation.Location = new Point(panel.Width - explanation.Width - 22, 23);
            panel.Resize += delegate { explanation.Left = Math.Max(280, panel.Width - explanation.Width - 22); };
            panel.Controls.Add(explanation);

            resultsFlow = new FlowLayoutPanel();
            resultsFlow.Location = new Point(12, 58);
            resultsFlow.Anchor = AnchorStyles.Top | AnchorStyles.Bottom | AnchorStyles.Left | AnchorStyles.Right;
            resultsFlow.Size = new Size(panel.Width - 24, panel.Height - 70);
            resultsFlow.AutoScroll = true;
            resultsFlow.FlowDirection = FlowDirection.TopDown;
            resultsFlow.WrapContents = false;
            resultsFlow.BackColor = panel.BackColor;
            resultsFlow.Padding = new Padding(8, 6, 8, 16);
            resultsFlow.AccessibleName = "语义搜索结果";
            panel.Controls.Add(resultsFlow);

            emptyTitle = MakeLabel("描述一个画面开始搜索", 16F, FontStyle.Bold, TextColor);
            emptyTitle.AutoSize = true;
            resultsFlow.Controls.Add(emptyTitle);
            emptyBody = MakeLabel("支持中文和英文。搜索结果会精确显示原片名称与时间范围。",
                9.5F, FontStyle.Regular, MutedColor);
            emptyBody.AutoSize = true;
            emptyBody.Margin = new Padding(0, 12, 0, 0);
            resultsFlow.Controls.Add(emptyBody);
            panel.Resize += delegate { ResizeResultCards(); };
            return panel;
        }

        private Control BuildRuntimeDetails()
        {
            Panel shell = new Panel();
            shell.Dock = DockStyle.Fill;
            shell.BackColor = WindowColor;
            shell.Padding = new Padding(24, 6, 24, 6);
            shell.AccessibleName = "运行详情";
            shell.AccessibleDescription = "本地分析任务、进度、GPU 与系统运行数据";

            TableLayoutPanel layout = new TableLayoutPanel();
            layout.Dock = DockStyle.Fill;
            layout.ColumnCount = 4;
            layout.RowCount = 1;
            layout.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 25F));
            layout.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 25F));
            layout.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 25F));
            layout.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 25F));
            shell.Controls.Add(layout);

            runtimeStageLabel = MakeRuntimeValueLabel("运行详情 当前阶段");
            runtimeFileLabel = MakeRuntimeValueLabel("运行详情 当前文件");
            runtimeRoleLabel = MakeRuntimeValueLabel("运行详情 当前角色");
            runtimeTaskTitleLabel = MakeRuntimeGroupTitle("当前任务 · 暂无运行", "运行详情 当前任务状态");
            layout.Controls.Add(BuildRuntimeGroup(
                runtimeTaskTitleLabel,
                new string[] { "阶段", "文件", "角色" },
                new Label[] { runtimeStageLabel, runtimeFileLabel, runtimeRoleLabel }), 0, 0);

            runtimeCompletedLabel = MakeRuntimeValueLabel("运行详情 已完成与总数");
            runtimePercentLabel = MakeRuntimeValueLabel("运行详情 完成百分比");
            runtimeElapsedLabel = MakeRuntimeValueLabel("运行详情 已用时间");
            runtimeSpeedLabel = MakeRuntimeValueLabel("运行详情 每分钟处理量");
            runtimeAverageLabel = MakeRuntimeValueLabel("运行详情 平均单项耗时");
            runtimeEtaLabel = MakeRuntimeValueLabel("运行详情 预计剩余时间");
            layout.Controls.Add(BuildRuntimeGroup(
                "进度速度",
                new string[] { "完成", "进度", "已用", "速度", "平均", "剩余" },
                new Label[] {
                    runtimeCompletedLabel, runtimePercentLabel, runtimeElapsedLabel,
                    runtimeSpeedLabel, runtimeAverageLabel, runtimeEtaLabel
                }), 1, 0);

            runtimeGpuUtilizationLabel = MakeRuntimeValueLabel("运行详情 GPU 利用率");
            runtimeGpuMemoryLabel = MakeRuntimeValueLabel("运行详情 GPU 显存");
            runtimeGpuTemperatureLabel = MakeRuntimeValueLabel("运行详情 GPU 温度");
            runtimeGpuPowerLabel = MakeRuntimeValueLabel("运行详情 GPU 功耗");
            runtimeGpuTitleLabel = MakeRuntimeGroupTitle(
                "GPU · 实时快照", "运行详情 GPU 实时快照状态");
            layout.Controls.Add(BuildRuntimeGroup(
                runtimeGpuTitleLabel,
                new string[] { "利用率", "显存", "温度", "功耗" },
                new Label[] {
                    runtimeGpuUtilizationLabel, runtimeGpuMemoryLabel,
                    runtimeGpuTemperatureLabel, runtimeGpuPowerLabel
                }), 2, 0);

            runtimeCpuLabel = MakeRuntimeValueLabel("运行详情 CPU 利用率");
            runtimeRamLabel = MakeRuntimeValueLabel("运行详情 内存使用量");
            runtimeDiskReadLabel = MakeRuntimeValueLabel("运行详情 磁盘读取速度");
            runtimeDiskWriteLabel = MakeRuntimeValueLabel("运行详情 磁盘写入速度");
            runtimeSystemTitleLabel = MakeRuntimeGroupTitle(
                "系统 · 实时快照", "运行详情 系统实时快照状态");
            layout.Controls.Add(BuildRuntimeGroup(
                runtimeSystemTitleLabel,
                new string[] { "CPU", "内存", "磁盘读", "磁盘写" },
                new Label[] {
                    runtimeCpuLabel, runtimeRamLabel,
                    runtimeDiskReadLabel, runtimeDiskWriteLabel
                }), 3, 0);

            RefreshRuntimeDetails();
            return shell;
        }

        private static Label MakeRuntimeGroupTitle(string text, string accessibleName)
        {
            Label label = MakeLabel(text, 8.75F, FontStyle.Bold, TextColor);
            label.Dock = DockStyle.Fill;
            label.TextAlign = ContentAlignment.MiddleLeft;
            label.AutoEllipsis = true;
            label.AccessibleName = accessibleName;
            label.AccessibleDescription = text;
            return label;
        }

        private static Label MakeRuntimeValueLabel(string accessibleName)
        {
            Label label = MakeLabel("—", 8.25F, FontStyle.Regular, TextColor);
            label.Dock = DockStyle.Fill;
            label.TextAlign = ContentAlignment.MiddleLeft;
            label.AutoEllipsis = true;
            label.AccessibleName = accessibleName;
            label.AccessibleDescription = accessibleName + "：—";
            return label;
        }

        private static Control BuildRuntimeGroup(string title, string[] captions, Label[] values)
        {
            return BuildRuntimeGroup(
                MakeRuntimeGroupTitle(title, "运行详情 " + title + "分组"), captions, values);
        }

        private static Control BuildRuntimeGroup(Label title, string[] captions, Label[] values)
        {
            CardPanel card = new CardPanel();
            card.Dock = DockStyle.Fill;
            card.Margin = new Padding(0, 0, 8, 0);
            card.Padding = new Padding(10, 7, 10, 7);

            TableLayoutPanel layout = new TableLayoutPanel();
            layout.Dock = DockStyle.Fill;
            layout.ColumnCount = 2;
            layout.RowCount = captions.Length + 1;
            layout.ColumnStyles.Add(new ColumnStyle(SizeType.Absolute, 66F));
            layout.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 100F));
            layout.RowStyles.Add(new RowStyle(SizeType.Absolute, 23F));
            layout.Controls.Add(title, 0, 0);
            layout.SetColumnSpan(title, 2);
            for (int index = 0; index < captions.Length; index++)
            {
                layout.RowStyles.Add(new RowStyle(SizeType.Percent, 100F / captions.Length));
                Label caption = MakeLabel(captions[index], 8F, FontStyle.Regular, MutedColor);
                caption.Dock = DockStyle.Fill;
                caption.TextAlign = ContentAlignment.MiddleLeft;
                caption.AccessibleName = "运行详情字段 " + captions[index];
                layout.Controls.Add(caption, 0, index + 1);
                layout.Controls.Add(values[index], 1, index + 1);
            }
            card.Controls.Add(layout);
            return card;
        }

        private Control BuildStatusBar()
        {
            Panel footer = new Panel();
            footer.Dock = DockStyle.Fill;
            footer.BackColor = SurfaceColor;
            footer.Padding = new Padding(28, 14, 28, 12);

            statusDot = new Panel();
            statusDot.BackColor = Color.FromArgb(116, 125, 138);
            statusDot.Location = new Point(28, 27);
            statusDot.Size = new Size(10, 10);
            footer.Controls.Add(statusDot);
            statusLabel = MakeLabel("正在连接本地分析引擎…", 9.5F, FontStyle.Bold, TextColor);
            statusLabel.Location = new Point(50, 20);
            statusLabel.Size = new Size(420, 22);
            footer.Controls.Add(statusLabel);
            stageLabel = MakeLabel("不连接网络", 8.5F, FontStyle.Regular, MutedColor);
            stageLabel.Location = new Point(50, 42);
            stageLabel.Size = new Size(560, 20);
            footer.Controls.Add(stageLabel);

            detailsToggleButton = new FlatButton("运行详情", Color.FromArgb(48, 55, 65), TextColor);
            detailsToggleButton.Anchor = AnchorStyles.Right | AnchorStyles.Top;
            detailsToggleButton.Size = new Size(116, 34);
            detailsToggleButton.Location = new Point(footer.Width - 144, 19);
            detailsToggleButton.AccessibleName = "展开运行详情";
            detailsToggleButton.AccessibleDescription = "显示本地分析任务与设备运行数据";
            detailsToggleButton.Click += delegate { SetDetailsExpanded(!detailsExpanded); };
            footer.Controls.Add(detailsToggleButton);

            progressBar = new ProgressBar();
            progressBar.Anchor = AnchorStyles.Right | AnchorStyles.Top;
            progressBar.Location = new Point(footer.Width - 414, 43);
            progressBar.Size = new Size(250, 8);
            progressBar.Style = ProgressBarStyle.Continuous;
            progressBar.Visible = false;

            progressTextLabel = MakeLabel("", 8.5F, FontStyle.Bold, TextColor);
            progressTextLabel.Anchor = AnchorStyles.Right | AnchorStyles.Top;
            progressTextLabel.Location = new Point(footer.Width - 414, 16);
            progressTextLabel.Size = new Size(250, 22);
            progressTextLabel.TextAlign = ContentAlignment.MiddleLeft;
            progressTextLabel.Visible = false;
            progressTextLabel.AccessibleName = "任务数量进度";
            footer.Resize += delegate
            {
                detailsToggleButton.Left = Math.Max(850, footer.Width - 144);
                progressBar.Left = Math.Max(610, detailsToggleButton.Left - progressBar.Width - 20);
                progressTextLabel.Left = progressBar.Left;
            };
            footer.Controls.Add(progressTextLabel);
            footer.Controls.Add(progressBar);
            return footer;
        }

        private static Label MakeLabel(string text, float size, FontStyle style, Color color)
        {
            Label label = new Label();
            label.Text = text;
            label.Font = new Font("Microsoft YaHei UI", size, style);
            label.ForeColor = color;
            label.BackColor = Color.Transparent;
            return label;
        }

        private void SetDetailsExpanded(bool expanded)
        {
            if (runtimeDetailsPanel == null || rootLayout == null) return;
            detailsExpanded = expanded;
            rootLayout.SuspendLayout();
            runtimeDetailsPanel.Visible = expanded;
            rootLayout.RowStyles[2].Height = expanded ? RuntimeDetailsHeight : 0F;
            if (detailsToggleButton != null)
            {
                detailsToggleButton.Text = expanded ? "收起详情" : "运行详情";
                detailsToggleButton.AccessibleName = expanded ? "收起运行详情" : "展开运行详情";
                detailsToggleButton.AccessibleDescription = expanded
                    ? "隐藏本地分析任务与设备运行数据"
                    : "显示本地分析任务与设备运行数据";
            }
            rootLayout.ResumeLayout(true);
        }

        private void ResetRuntimeDetailsForNewAnalysis()
        {
            runtimeDetails.Clear();
            runtimeDetails.State = "running";
            RefreshRuntimeDetails();
        }

        private void ApplyRuntimeDetails(Dictionary<string, object> data)
        {
            ApplyRuntimeDetails(data, false);
        }

        private void ApplyRuntimeDetails(Dictionary<string, object> data, bool preserveNullReadings)
        {
            if (data == null) return;
            UpdateString(data, ref runtimeDetails.Stage, preserveNullReadings, "stage");
            UpdateString(data, ref runtimeDetails.CurrentFile, preserveNullReadings, "current_file");
            UpdateString(data, ref runtimeDetails.Role, preserveNullReadings, "role");
            UpdateString(data, ref runtimeDetails.State, preserveNullReadings, "state");
            UpdateNumber(data, ref runtimeDetails.Completed, preserveNullReadings, "completed");
            UpdateNumber(data, ref runtimeDetails.Total, preserveNullReadings, "total");
            UpdateNumber(data, ref runtimeDetails.Progress, preserveNullReadings,
                "progress", "percent", "progress_percent");
            UpdateNumber(data, ref runtimeDetails.ElapsedSeconds, preserveNullReadings, "elapsed_seconds");
            UpdateNumber(data, ref runtimeDetails.UnitsPerMinute, preserveNullReadings, "units_per_minute");
            UpdateNumber(data, ref runtimeDetails.AverageUnitSeconds, preserveNullReadings,
                "average_unit_seconds", "average_seconds_per_unit");
            UpdateNumber(data, ref runtimeDetails.EtaSeconds, preserveNullReadings, "eta_seconds");

            Dictionary<string, object> gpu = BridgeClient.ObjectValue(data, "gpu");
            UpdateNestedString(gpu, "name", data, ref runtimeDetails.GpuName,
                preserveNullReadings, "gpu_name");
            UpdateNestedNumber(gpu, "utilization_percent", data,
                ref runtimeDetails.GpuUtilizationPercent,
                preserveNullReadings,
                "gpu_percent", "gpu_utilization_percent");
            UpdateNestedNumber(gpu, "memory_used_mb", data,
                ref runtimeDetails.GpuMemoryUsedMb,
                preserveNullReadings,
                "vram_used_mb", "gpu_memory_used_mb");
            UpdateNestedNumber(gpu, "memory_total_mb", data,
                ref runtimeDetails.GpuMemoryTotalMb,
                preserveNullReadings,
                "vram_total_mb", "gpu_memory_total_mb");
            UpdateNestedNumber(gpu, "temperature_c", data,
                ref runtimeDetails.GpuTemperatureC,
                preserveNullReadings,
                "gpu_temperature_c", "gpu_temp_c");
            UpdateNestedNumber(gpu, "power_watts", data,
                ref runtimeDetails.GpuPowerWatts,
                preserveNullReadings,
                "gpu_power_watts", "gpu_power_w");
            UpdateNestedNumber(gpu, "power_limit_watts", data,
                ref runtimeDetails.GpuPowerLimitWatts,
                preserveNullReadings,
                "gpu_power_limit_watts", "gpu_power_limit_w");

            Dictionary<string, object> system = BridgeClient.ObjectValue(data, "system");
            UpdateNestedNumber(system, "cpu_percent", data,
                ref runtimeDetails.CpuPercent, preserveNullReadings, "cpu_percent");
            UpdateNestedNumber(system, "memory_used_mb", data,
                ref runtimeDetails.RamUsedMb, preserveNullReadings,
                "ram_used_mb", "system_memory_used_mb");
            UpdateNestedNumber(system, "memory_total_mb", data,
                ref runtimeDetails.RamTotalMb, preserveNullReadings,
                "ram_total_mb", "system_memory_total_mb");
            UpdateNestedNumber(system, "memory_percent", data,
                ref runtimeDetails.RamPercent, preserveNullReadings,
                "ram_percent", "memory_percent");
            UpdateNestedNumber(system, "disk_read_mb_s", data,
                ref runtimeDetails.DiskReadMbPerSecond, preserveNullReadings, "disk_read_mb_s");
            UpdateNestedNumber(system, "disk_write_mb_s", data,
                ref runtimeDetails.DiskWriteMbPerSecond, preserveNullReadings, "disk_write_mb_s");
            RefreshRuntimeDetails();
        }

        private static void UpdateString(Dictionary<string, object> data,
            ref string destination, bool preserveNull, params string[] keys)
        {
            object raw;
            if (!TryRawValue(data, keys, out raw)) return;
            string candidate = raw == null ? null : Convert.ToString(raw, CultureInfo.InvariantCulture);
            if (string.IsNullOrWhiteSpace(candidate)) candidate = null;
            if (candidate != null || !preserveNull) destination = candidate;
        }

        private static void UpdateNumber(Dictionary<string, object> data,
            ref double? destination, bool preserveNull, params string[] keys)
        {
            object raw;
            if (!TryRawValue(data, keys, out raw)) return;
            double? candidate = NumberOrNull(raw);
            if (candidate.HasValue || !preserveNull) destination = candidate;
        }

        private static void UpdateNestedNumber(Dictionary<string, object> nested,
            string nestedKey, Dictionary<string, object> fallback, ref double? destination,
            bool preserveNull, params string[] fallbackKeys)
        {
            object raw;
            if (nested != null && nested.TryGetValue(nestedKey, out raw))
            {
                double? candidate = NumberOrNull(raw);
                if (candidate.HasValue || !preserveNull) destination = candidate;
                return;
            }
            if (TryRawValue(fallback, fallbackKeys, out raw))
            {
                double? candidate = NumberOrNull(raw);
                if (candidate.HasValue || !preserveNull) destination = candidate;
            }
        }

        private static void UpdateNestedString(Dictionary<string, object> nested,
            string nestedKey, Dictionary<string, object> fallback, ref string destination,
            bool preserveNull, params string[] fallbackKeys)
        {
            object raw;
            if (nested != null && nested.TryGetValue(nestedKey, out raw))
            {
                string candidate = raw == null ? null : Convert.ToString(raw, CultureInfo.InvariantCulture);
                if (string.IsNullOrWhiteSpace(candidate)) candidate = null;
                if (candidate != null || !preserveNull) destination = candidate;
                return;
            }
            if (TryRawValue(fallback, fallbackKeys, out raw))
            {
                string candidate = raw == null ? null : Convert.ToString(raw, CultureInfo.InvariantCulture);
                if (string.IsNullOrWhiteSpace(candidate)) candidate = null;
                if (candidate != null || !preserveNull) destination = candidate;
            }
        }

        private static bool TryRawValue(Dictionary<string, object> data,
            string[] keys, out object raw)
        {
            if (data != null)
            {
                foreach (string key in keys)
                {
                    if (data.TryGetValue(key, out raw)) return true;
                }
            }
            raw = null;
            return false;
        }

        private static double? NumberOrNull(object raw)
        {
            if (raw == null || raw is bool) return null;
            try
            {
                double value = Convert.ToDouble(raw, CultureInfo.InvariantCulture);
                if (double.IsNaN(value) || double.IsInfinity(value)) return null;
                return value;
            }
            catch (Exception)
            {
                return null;
            }
        }

        private void RefreshRuntimeDetails()
        {
            if (runtimeTaskTitleLabel == null) return;
            string stateText = RuntimeStateText(runtimeDetails.State);
            runtimeTaskTitleLabel.Text = "当前任务 · " + stateText;
            runtimeTaskTitleLabel.AccessibleDescription = "当前任务状态：" + stateText;

            string stage = RuntimeStageText(runtimeDetails.Stage);
            SetRuntimeValue(runtimeStageLabel, stage, "当前阶段：" + stage);
            string fullFile = string.IsNullOrEmpty(runtimeDetails.CurrentFile)
                ? "—" : runtimeDetails.CurrentFile;
            string shortFile = fullFile;
            if (fullFile != "—")
            {
                try
                {
                    string candidate = Path.GetFileName(fullFile);
                    if (!string.IsNullOrEmpty(candidate)) shortFile = candidate;
                }
                catch { }
            }
            SetRuntimeValue(runtimeFileLabel, shortFile, "当前文件：" + fullFile);
            string role = RuntimeRoleText(runtimeDetails.Role);
            SetRuntimeValue(runtimeRoleLabel, role, "当前角色：" + role);

            SetRuntimeValue(runtimeCompletedLabel,
                FormatCountPair(runtimeDetails.Completed, runtimeDetails.Total), null);
            SetRuntimeValue(runtimePercentLabel,
                FormatProgress(runtimeDetails.Progress, runtimeDetails.Completed, runtimeDetails.Total), null);
            SetRuntimeValue(runtimeElapsedLabel, FormatDuration(runtimeDetails.ElapsedSeconds), null);
            SetRuntimeValue(runtimeSpeedLabel, FormatRate(runtimeDetails.UnitsPerMinute), null);
            SetRuntimeValue(runtimeAverageLabel,
                runtimeDetails.AverageUnitSeconds.HasValue
                    ? FormatDuration(runtimeDetails.AverageUnitSeconds) + "/项" : "—", null);
            SetRuntimeValue(runtimeEtaLabel,
                runtimeDetails.EtaSeconds.HasValue
                    ? "约 " + FormatDuration(runtimeDetails.EtaSeconds) : "—", null);

            bool readingsAreLive = runtimeDetails.State == "running" ||
                runtimeDetails.State == "started";
            bool hasGpuSnapshot = !string.IsNullOrEmpty(runtimeDetails.GpuName) ||
                runtimeDetails.GpuUtilizationPercent.HasValue ||
                runtimeDetails.GpuMemoryUsedMb.HasValue ||
                runtimeDetails.GpuTemperatureC.HasValue ||
                runtimeDetails.GpuPowerWatts.HasValue;
            bool hasSystemSnapshot = runtimeDetails.CpuPercent.HasValue ||
                runtimeDetails.RamUsedMb.HasValue ||
                runtimeDetails.DiskReadMbPerSecond.HasValue ||
                runtimeDetails.DiskWriteMbPerSecond.HasValue;
            string gpuSnapshotKind = readingsAreLive || !hasGpuSnapshot
                ? "实时快照" : "最后快照";
            string systemSnapshotKind = readingsAreLive || !hasSystemSnapshot
                ? "实时快照" : "最后快照";

            string gpuTitle = "GPU";
            if (!string.IsNullOrEmpty(runtimeDetails.GpuName))
                gpuTitle += " · " + runtimeDetails.GpuName;
            gpuTitle += " · " + gpuSnapshotKind;
            runtimeGpuTitleLabel.Text = gpuTitle;
            runtimeGpuTitleLabel.AccessibleDescription = gpuTitle;
            string systemTitle = "系统 · " + systemSnapshotKind;
            runtimeSystemTitleLabel.Text = systemTitle;
            runtimeSystemTitleLabel.AccessibleDescription = systemTitle;
            SetRuntimeValue(runtimeGpuUtilizationLabel,
                FormatPercentValue(runtimeDetails.GpuUtilizationPercent), null);
            SetRuntimeValue(runtimeGpuMemoryLabel,
                FormatMemoryPair(runtimeDetails.GpuMemoryUsedMb, runtimeDetails.GpuMemoryTotalMb), null);
            SetRuntimeValue(runtimeGpuTemperatureLabel,
                runtimeDetails.GpuTemperatureC.HasValue
                    ? runtimeDetails.GpuTemperatureC.Value.ToString("0", CultureInfo.InvariantCulture) + " °C"
                    : "—", null);
            SetRuntimeValue(runtimeGpuPowerLabel,
                FormatPower(runtimeDetails.GpuPowerWatts, runtimeDetails.GpuPowerLimitWatts), null);

            SetRuntimeValue(runtimeCpuLabel, FormatPercentValue(runtimeDetails.CpuPercent), null);
            SetRuntimeValue(runtimeRamLabel,
                FormatRam(runtimeDetails.RamUsedMb, runtimeDetails.RamTotalMb,
                    runtimeDetails.RamPercent), null);
            SetRuntimeValue(runtimeDiskReadLabel,
                FormatDiskRate(runtimeDetails.DiskReadMbPerSecond), null);
            SetRuntimeValue(runtimeDiskWriteLabel,
                FormatDiskRate(runtimeDetails.DiskWriteMbPerSecond), null);
        }

        private static void SetRuntimeValue(Label label, string value, string description)
        {
            if (label == null) return;
            string rendered = string.IsNullOrEmpty(value) ? "—" : value;
            label.Text = rendered;
            label.AccessibleDescription = string.IsNullOrEmpty(description)
                ? label.AccessibleName + "：" + rendered : description;
        }

        private static string RuntimeStateText(string state)
        {
            if (state == "running" || state == "started") return "运行中";
            if (state == "cancelling") return "正在停止";
            if (state == "cancelled") return "已停止";
            if (state == "completed" || state == "ready") return "已完成";
            if (state == "failed") return "失败";
            return "暂无运行";
        }

        private static string RuntimeStageText(string stage)
        {
            if (string.IsNullOrEmpty(stage)) return "—";
            if (stage == "semantic_analysis") return "语义分析与盲审";
            if (stage == "editing_index") return "确认原片时间段";
            if (stage == "retrieval_index") return "生成检索向量";
            if (stage == "analysis_limited") return "语义与编辑索引已完成（未切换检索库）";
            if (stage == "ready") return "素材库已就绪";
            if (stage == "cancelled") return "已停止";
            if (stage == "failed") return "失败";
            return stage;
        }

        private static string RuntimeRoleText(string role)
        {
            if (string.IsNullOrEmpty(role)) return "—";
            if (role == "generator") return "Qwen 语义生成";
            if (role == "blind_reviewer") return "Gemma 盲审";
            if (role == "adjudicator") return "Gemma 裁决确认";
            if (role == "editing") return "原片时间段确认";
            if (role == "retrieval") return "SigLIP2 检索向量";
            return role;
        }

        private static string FormatCountPair(double? completed, double? total)
        {
            if (!completed.HasValue && !total.HasValue) return "—";
            string left = completed.HasValue
                ? Math.Max(0.0, completed.Value).ToString("0", CultureInfo.InvariantCulture) : "—";
            string right = total.HasValue
                ? Math.Max(0.0, total.Value).ToString("0", CultureInfo.InvariantCulture) : "—";
            return left + " / " + right + " 项";
        }

        private static string FormatProgress(double? progress, double? completed, double? total)
        {
            double? value = RuntimeProgressPercent(progress, completed, total);
            return value.HasValue
                ? value.Value.ToString("0.0", CultureInfo.InvariantCulture) + "%" : "—";
        }

        private static double? RuntimeProgressPercent(
            double? progress, double? completed, double? total)
        {
            double value;
            if (progress.HasValue)
            {
                value = progress.Value;
                if (value >= 0.0 && value <= 1.0) value *= 100.0;
            }
            else if (completed.HasValue && total.HasValue && total.Value > 0.0)
            {
                value = completed.Value / total.Value * 100.0;
            }
            else return null;
            return Math.Max(0.0, Math.Min(100.0, value));
        }

        private static string FormatPercentValue(double? value)
        {
            if (!value.HasValue || value.Value < 0.0) return "—";
            return value.Value.ToString("0", CultureInfo.InvariantCulture) + "%";
        }

        private static string FormatDuration(double? secondsValue)
        {
            if (!secondsValue.HasValue || secondsValue.Value < 0.0) return "—";
            double seconds = secondsValue.Value;
            if (seconds < 10.0)
                return seconds.ToString("0.0", CultureInfo.InvariantCulture) + "秒";
            long rounded = (long)Math.Round(seconds, MidpointRounding.AwayFromZero);
            if (rounded < 60) return rounded.ToString(CultureInfo.InvariantCulture) + "秒";
            long minutes = rounded / 60;
            long remainingSeconds = rounded % 60;
            if (minutes < 60)
                return minutes.ToString(CultureInfo.InvariantCulture) + "分 " +
                    remainingSeconds.ToString("00", CultureInfo.InvariantCulture) + "秒";
            long hours = minutes / 60;
            long remainingMinutes = minutes % 60;
            return hours.ToString(CultureInfo.InvariantCulture) + "小时 " +
                remainingMinutes.ToString("00", CultureInfo.InvariantCulture) + "分";
        }

        private static string FormatRate(double? unitsPerMinute)
        {
            if (!unitsPerMinute.HasValue || unitsPerMinute.Value < 0.0) return "—";
            return unitsPerMinute.Value.ToString("0.0", CultureInfo.InvariantCulture) + " 项/分钟";
        }

        private static string FormatMemory(double? megabytes)
        {
            if (!megabytes.HasValue || megabytes.Value < 0.0) return "—";
            if (megabytes.Value >= 1024.0)
                return (megabytes.Value / 1024.0).ToString("0.0", CultureInfo.InvariantCulture) + " GB";
            return megabytes.Value.ToString("0", CultureInfo.InvariantCulture) + " MB";
        }

        private static string FormatMemoryPair(double? used, double? total)
        {
            if (!used.HasValue && !total.HasValue) return "—";
            return FormatMemory(used) + " / " + FormatMemory(total);
        }

        private static string FormatRam(double? used, double? total, double? percent)
        {
            string memory = FormatMemoryPair(used, total);
            string percentage = FormatPercentValue(percent);
            if (memory == "—") return percentage;
            if (percentage == "—") return memory;
            return memory + " (" + percentage + ")";
        }

        private static string FormatPower(double? watts, double? limit)
        {
            if (!watts.HasValue && !limit.HasValue) return "—";
            string current = watts.HasValue
                ? watts.Value.ToString("0", CultureInfo.InvariantCulture) + " W" : "—";
            if (!limit.HasValue) return current;
            return current + " / " + limit.Value.ToString("0", CultureInfo.InvariantCulture) + " W";
        }

        private static string FormatDiskRate(double? megabytesPerSecond)
        {
            if (!megabytesPerSecond.HasValue || megabytesPerSecond.Value < 0.0) return "—";
            return megabytesPerSecond.Value.ToString("0.0", CultureInfo.InvariantCulture) + " MB/秒";
        }

        private async Task LoadLibraryAsync()
        {
            SetBusyStatus("正在验证本地素材库…", "检查 accepted build、合同与数据库完整性", true);
            try
            {
                Dictionary<string, object> response = await bridge.SendAsync(
                    "system.hello", new Dictionary<string, object>());
                ApplyLibrary(BridgeClient.ObjectValue(response, "library"));
                if (!RestoreAnalysisDetails(response))
                {
                    SetReadyStatus("本地素材库已就绪", "可以用中文或英文描述想找的画面");
                    searchBox.Focus();
                }
            }
            catch (Exception exception)
            {
                SetErrorStatus("素材库不可用", Program.SafeMessage(exception));
                searchButton.Enabled = false;
                analyzeButton.Enabled = false;
            }
        }

        private bool RestoreAnalysisDetails(Dictionary<string, object> response)
        {
            Dictionary<string, object> analysis = BridgeClient.ObjectValue(response, "analysis");
            Dictionary<string, object> telemetry = BridgeClient.ObjectValue(analysis, "telemetry");
            if (telemetry.Count > 0) ApplyRuntimeDetails(telemetry);

            object rawRunning;
            bool running = analysis.TryGetValue("running", out rawRunning) && rawRunning != null &&
                Convert.ToBoolean(rawRunning, CultureInfo.InvariantCulture);
            if (!running)
            {
                if (runtimeDetails.State == "running" || runtimeDetails.State == "started")
                {
                    runtimeDetails.State = null;
                    RefreshRuntimeDetails();
                }
                return false;
            }

            SetAnalysisState(true);
            runtimeDetails.State = "running";
            RefreshRuntimeDetails();
            SetDetailsExpanded(true);
            statusDot.BackColor = AccentColor;
            string message = BridgeClient.StringValue(telemetry, "message");
            statusLabel.Text = string.IsNullOrEmpty(message) ? "正在分析本地视频…" : message;
            stageLabel.Text = RuntimeStageText(runtimeDetails.Stage);
            progressBar.Visible = true;
            if (!ApplyRuntimeProgressBar()) progressBar.Style = ProgressBarStyle.Marquee;
            return true;
        }

        private void ApplyLibrary(Dictionary<string, object> library)
        {
            int videos = BridgeClient.IntValue(library, "video_count");
            int segments = BridgeClient.IntValue(library, "segment_count");
            int readySegments = BridgeClient.IntValue(library, "index_ready_segment_count");
            int limitedSegments = BridgeClient.IntValue(library, "index_limited_segment_count");
            libraryCountLabel.Text = videos.ToString(CultureInfo.InvariantCulture) + " 个视频 · " +
                segments.ToString(CultureInfo.InvariantCulture) + " 段 · " +
                readySegments.ToString(CultureInfo.InvariantCulture) + " 段可自动使用 · " +
                limitedSegments.ToString(CultureInfo.InvariantCulture) + " 段仅供候选检索";
            libraryCountLabel.AccessibleName = videos.ToString(CultureInfo.InvariantCulture) +
                " 个视频，" + segments.ToString(CultureInfo.InvariantCulture) + " 个片段";
            string root = BridgeClient.StringValue(library, "media_root");
            libraryPathLabel.Text = string.IsNullOrEmpty(root) ? "原片目录尚未绑定" : root;
            libraryPathLabel.AccessibleDescription = libraryPathLabel.Text;
        }

        private async void ChooseFolder()
        {
            if (analysisRunning || folderInspectionRunning) return;
            using (FolderBrowserDialog dialog = new FolderBrowserDialog())
            {
                dialog.Description = "选择包含本地原片的视频文件夹";
                dialog.ShowNewFolderButton = false;
                if (!string.IsNullOrEmpty(selectedFolder)) dialog.SelectedPath = selectedFolder;
                if (dialog.ShowDialog(this) != DialogResult.OK) return;
                selectedFolder = dialog.SelectedPath;
                ResetInspectedMediaSelection();
                folderLabel.Text = selectedFolder;
                folderLabel.ForeColor = TextColor;
                folderLabel.AccessibleDescription = selectedFolder;
                await InspectSelectedFolderAsync();
            }
        }

        private void ResetInspectedMediaSelection()
        {
            inspectedVideos.Clear();
            selectedVideoIds.Clear();
            inspectedTotalBytes = 0L;
            if (selectionSummaryLabel != null)
            {
                selectionSummaryLabel.Text = "尚未读取视频列表";
                selectionSummaryLabel.ForeColor = MutedColor;
                selectionSummaryLabel.AccessibleDescription = selectionSummaryLabel.Text;
            }
            if (modifySelectionButton != null) modifySelectionButton.Enabled = false;
            if (analyzeButton != null) analyzeButton.Text = "开始分析（0）";
            UpdateActionState();
        }

        private async Task InspectSelectedFolderAsync()
        {
            if (string.IsNullOrEmpty(selectedFolder) || folderInspectionRunning) return;
            string requestedRoot = selectedFolder;
            folderInspectionRunning = true;
            UpdateActionState();
            SetBusyStatus("正在读取视频参数…", "检查文件数量、时长、画面格式与编码信息", true);
            SetProgressText("正在统计视频…");
            bool inspectionSucceeded = false;
            try
            {
                Dictionary<string, object> parameters = new Dictionary<string, object>();
                parameters["media_root"] = requestedRoot;
                Dictionary<string, object> response = await bridge.SendAsync(
                    "media.inspect_folder", parameters);
                if (!string.Equals(requestedRoot, selectedFolder, StringComparison.OrdinalIgnoreCase))
                    return;

                inspectedVideos.Clear();
                selectedVideoIds.Clear();
                object[] videos = BridgeClient.ArrayValue(response, "videos");
                foreach (object raw in videos)
                {
                    Dictionary<string, object> value = raw as Dictionary<string, object>;
                    if (value == null) continue;
                    MediaInspectionItem item = MediaInspectionItem.FromBridge(value);
                    inspectedVideos.Add(item);
                    if (!string.IsNullOrEmpty(item.SelectionId))
                        selectedVideoIds.Add(item.SelectionId);
                }
                inspectedTotalBytes = OptionalNonNegativeLong(response, "total_bytes");
                if (inspectedTotalBytes == 0L)
                {
                    foreach (MediaInspectionItem item in inspectedVideos)
                        if (item.SizeBytes.HasValue && item.SizeBytes.Value > 0)
                            inspectedTotalBytes += item.SizeBytes.Value;
                }
                inspectionSucceeded = true;
                UpdateSelectionSummary();
                if (inspectedVideos.Count == 0)
                    SetReadyStatus("没有找到视频", "请选择包含受支持视频文件的文件夹");
                else
                    SetReadyStatus("已读取 " + inspectedVideos.Count.ToString(CultureInfo.InvariantCulture) +
                        " 个视频", "默认全部选中，可在开始分析前查看并修改");
            }
            catch (Exception exception)
            {
                if (closing || IsDisposed) return;
                if (!string.Equals(requestedRoot, selectedFolder, StringComparison.OrdinalIgnoreCase))
                    return;
                ResetInspectedMediaSelection();
                selectionSummaryLabel.Text = "视频参数读取失败";
                selectionSummaryLabel.ForeColor = Color.FromArgb(255, 159, 168);
                selectionSummaryLabel.AccessibleDescription =
                    "无法读取这个文件夹的视频参数，当前可搜索素材库仍然可用";
                SetErrorStatus("无法读取视频参数", Program.SafeMessage(exception));
                MessageBox.Show(this,
                    "无法读取这个文件夹中的视频参数。\r\n\r\n" +
                    "当前已经完成的素材库仍可继续搜索。",
                    "读取视频参数失败", MessageBoxButtons.OK, MessageBoxIcon.Error);
            }
            finally
            {
                folderInspectionRunning = false;
                if (!closing && !IsDisposed) UpdateActionState();
            }

            if (inspectionSucceeded && !closing && !IsDisposed)
                ShowVideoSelectionDialog();
        }

        private void ShowVideoSelectionDialog()
        {
            if (analysisRunning || folderInspectionRunning || inspectedVideos.Count == 0) return;
            using (VideoSelectionDialog dialog = new VideoSelectionDialog(
                selectedFolder, inspectedVideos, selectedVideoIds, inspectedTotalBytes))
            {
                if (dialog.ShowDialog(this) != DialogResult.OK) return;
                selectedVideoIds.Clear();
                foreach (string selectionId in dialog.SelectedVideoIds)
                    selectedVideoIds.Add(selectionId);
            }
            UpdateSelectionSummary();
            SetReadyStatus("已确认本次视频选择",
                "开始分析后才会替换当前可搜索素材库");
            UpdateActionState();
        }

        private void UpdateSelectionSummary()
        {
            if (selectionSummaryLabel == null || analyzeButton == null) return;
            int selectedCount = SelectedVideoCount();
            int totalCount = inspectedVideos.Count;
            selectionSummaryLabel.Text = "已选择 " + selectedCount.ToString(CultureInfo.InvariantCulture) +
                " / " + totalCount.ToString(CultureInfo.InvariantCulture) + " 个视频";
            selectionSummaryLabel.ForeColor = selectedCount > 0 ? TextColor : MutedColor;
            selectionSummaryLabel.AccessibleDescription = selectionSummaryLabel.Text;
            analyzeButton.Text = "开始分析（" +
                selectedCount.ToString(CultureInfo.InvariantCulture) + "）";
            analyzeButton.AccessibleName = selectedCount > 0
                ? "开始分析已选择的 " + selectedCount.ToString(CultureInfo.InvariantCulture) + " 个视频"
                : "开始分析，当前没有选择视频";
            if (modifySelectionButton != null)
            {
                modifySelectionButton.AccessibleDescription = "已选择 " +
                    selectedCount.ToString(CultureInfo.InvariantCulture) + " 个视频，共 " +
                    totalCount.ToString(CultureInfo.InvariantCulture) + " 个";
            }
        }

        private int SelectedVideoCount()
        {
            int count = 0;
            foreach (MediaInspectionItem item in inspectedVideos)
                if (!string.IsNullOrEmpty(item.SelectionId) &&
                    selectedVideoIds.Contains(item.SelectionId)) count++;
            return count;
        }

        private string[] OrderedSelectedVideoIds()
        {
            List<string> selected = new List<string>();
            foreach (MediaInspectionItem item in inspectedVideos)
                if (!string.IsNullOrEmpty(item.SelectionId) &&
                    selectedVideoIds.Contains(item.SelectionId))
                    selected.Add(item.SelectionId);
            return selected.ToArray();
        }

        private static long OptionalNonNegativeLong(Dictionary<string, object> value, string key)
        {
            object raw;
            if (value == null || !value.TryGetValue(key, out raw) || raw == null || raw is bool)
                return 0L;
            try { return Math.Max(0L, Convert.ToInt64(raw, CultureInfo.InvariantCulture)); }
            catch { return 0L; }
        }

        private async Task StartAnalysisAsync()
        {
            if (analysisRunning || folderInspectionRunning || string.IsNullOrEmpty(selectedFolder) ||
                SelectedVideoCount() == 0) return;
            string reviewMode = SelectedReviewMode();
            analysisReviewMode = reviewMode;
            Dictionary<string, object> parameters = new Dictionary<string, object>();
            parameters["media_root"] = selectedFolder;
            parameters["selected_video_ids"] = OrderedSelectedVideoIds();
            parameters["review_mode"] = reviewMode;
            try
            {
                ResetRuntimeDetailsForNewAnalysis();
                SetDetailsExpanded(true);
                SetAnalysisState(true);
                SetBusyStatus("正在检查本地视频…", "不会复制原片，也不会连接网络", true);
                ApplyCountProgress(null, 0.0, SelectedVideoCount(), SelectedVideoCount(), "已识别");
                Dictionary<string, object> response = await bridge.SendAsync("analysis.start", parameters);
                // A tiny selection can fail or finish before the start response
                // is dispatched.  Preserve the terminal event instead of
                // overwriting it with a stale "running" message.
                if (!analysisRunning) return;
                int videos = BridgeClient.IntValue(response, "video_count");
                statusLabel.Text = "正在分析 " + videos.ToString(CultureInfo.InvariantCulture) + " 个视频";
                stageLabel.Text = ReviewModeStageText(reviewMode);
            }
            catch (Exception exception)
            {
                SetAnalysisState(false);
                runtimeDetails.State = "failed";
                RefreshRuntimeDetails();
                SetErrorStatus("无法开始分析", Program.SafeMessage(exception));
            }
        }

        private string SelectedReviewMode()
        {
            if (reviewModeComboBox == null) return "standard";
            if (reviewModeComboBox.SelectedIndex == 0) return "fast";
            if (reviewModeComboBox.SelectedIndex == 2) return "conflict_review";
            return "standard";
        }

        private static string ReviewModeStageText(string reviewMode)
        {
            if (reviewMode == "fast")
                return "Qwen 快速识别（未审核） → 原片时间段 → Retrieval v2 候选检索" +
                    "（不可自动剪辑）";
            if (reviewMode == "conflict_review")
                return "Qwen 语义生成 → Gemma 盲审 → 仅真实分歧调用裁决 → Retrieval v2";
            return "Qwen 语义生成 → Gemma 盲审确认 → Retrieval v2 检索";
        }

        private static string ReviewModeLimitedStatusText(string reviewMode)
        {
            if (reviewMode == "fast")
                return "Retrieval v2 候选检索可用；结果未审核，不能自动剪辑";
            if (reviewMode == "conflict_review")
                return "Retrieval v2 已发布；仅真实分歧调用裁决，原始分歧仍保留";
            return "Retrieval v2 已发布；双审冲突保留并标记为候选";
        }

        private static string ReviewModePublishedStatusText(
            string reviewMode, Dictionary<string, object> library)
        {
            string format = BridgeClient.StringValue(library, "retrieval_format");
            if (format == "native-video-retrieval-contract-2")
            {
                if (reviewMode == "fast")
                    return "Retrieval v2 候选检索已原子切换；未审核结果不可自动剪辑";
                if (reviewMode == "conflict_review")
                    return "Retrieval v2 已原子切换；真实分歧按需复核，原始分歧仍保留";
                return "Retrieval v2 已原子切换；双审冲突保留为候选结果";
            }
            return "accepted 素材库已原子切换";
        }

        private async Task CancelAnalysisAsync()
        {
            if (!analysisRunning) return;
            if (MessageBox.Show(this, "停止当前分析？现有可搜索素材库不会被替换。",
                "停止分析", MessageBoxButtons.OKCancel, MessageBoxIcon.Warning) != DialogResult.OK) return;
            cancelButton.Enabled = false;
            runtimeDetails.State = "cancelling";
            RefreshRuntimeDetails();
            try
            {
                await bridge.SendAsync("analysis.cancel", new Dictionary<string, object>());
                SetBusyStatus("正在安全停止…", "等待本地模型进程退出", true);
            }
            catch (Exception exception)
            {
                SetErrorStatus("停止请求失败", Program.SafeMessage(exception));
                runtimeDetails.State = "running";
                RefreshRuntimeDetails();
                cancelButton.Enabled = true;
            }
        }

        private async void BeginSearch()
        {
            if (searchRunning || analysisRunning) return;
            string query = searchBox.Text.Trim();
            if (query.Length == 0)
            {
                ShowEmpty("描述一个画面开始搜索",
                    "支持中文和英文。搜索结果会精确显示原片名称与时间范围。");
                return;
            }
            Dictionary<string, object> parameters = new Dictionary<string, object>();
            parameters["query"] = query;
            parameters["top_k"] = 12;
            searchRunning = true;
            UpdateActionState();
            SetBusyStatus("正在搜索画面…", "首次搜索会在本地加载 SigLIP2 模型", true);
            resultTitle.Text = "搜索中";
            try
            {
                Dictionary<string, object> response = await bridge.SendAsync("retrieval.search", parameters);
                object[] results = BridgeClient.ArrayValue(response, "results");
                RenderResults(results);
                SetReadyStatus("搜索完成", results.Length.ToString(CultureInfo.InvariantCulture) + " 个相关片段");
            }
            catch (Exception exception)
            {
                ShowEmpty("搜索失败", Program.SafeMessage(exception));
                SetErrorStatus("搜索失败", Program.SafeMessage(exception));
            }
            finally
            {
                searchRunning = false;
                UpdateActionState();
            }
        }

        private void RenderResults(object[] results)
        {
            resultsFlow.SuspendLayout();
            try
            {
                resultsFlow.Controls.Clear();
                if (results.Length == 0)
                {
                    ShowEmpty("没有找到相关画面", "换一种更具体的画面描述再试一次。");
                    return;
                }
                resultTitle.Text = results.Length.ToString(CultureInfo.InvariantCulture) + " 个相关片段";
                foreach (object raw in results)
                {
                    Dictionary<string, object> result = raw as Dictionary<string, object>;
                    if (result != null) resultsFlow.Controls.Add(BuildResultCard(result));
                }
                ResizeResultCards();
            }
            finally { resultsFlow.ResumeLayout(true); }
            if (resultsFlow.Controls.Count > 0)
            {
                resultsFlow.AutoScrollPosition = Point.Empty;
                resultsFlow.ScrollControlIntoView(resultsFlow.Controls[0]);
            }
        }

        private Control BuildResultCard(Dictionary<string, object> result)
        {
            CardPanel card = new CardPanel();
            card.Width = Math.Max(620, resultsFlow.ClientSize.Width - 34);
            card.Height = 206;
            card.Margin = new Padding(0, 0, 0, 12);
            card.Padding = new Padding(18);

            int rank = BridgeClient.IntValue(result, "rank");
            Label rankLabel = MakeLabel(rank.ToString(CultureInfo.InvariantCulture).PadLeft(2, '0'),
                9F, FontStyle.Bold, AccentColor);
            rankLabel.Location = new Point(18, 18);
            rankLabel.Size = new Size(34, 24);
            card.Controls.Add(rankLabel);

            Label file = MakeLabel(BridgeClient.StringValue(result, "file_name"),
                11F, FontStyle.Bold, TextColor);
            file.Location = new Point(56, 15);
            file.Size = new Size(Math.Max(300, card.Width - 236), 27);
            file.AutoEllipsis = true;
            file.Anchor = AnchorStyles.Left | AnchorStyles.Top | AnchorStyles.Right;
            card.Controls.Add(file);

            double score = BridgeClient.DoubleValue(result, "similarity");
            Label similarity = MakeLabel("相关度 " + score.ToString("0.0000", CultureInfo.InvariantCulture),
                9F, FontStyle.Bold, MutedColor);
            similarity.Size = new Size(144, 24);
            similarity.TextAlign = ContentAlignment.MiddleRight;
            similarity.Anchor = AnchorStyles.Top | AnchorStyles.Right;
            similarity.Location = new Point(card.Width - similarity.Width - 18, 15);
            card.Controls.Add(similarity);

            Label time = MakeLabel(BridgeClient.StringValue(result, "time_range"),
                9F, FontStyle.Bold, Color.FromArgb(151, 190, 255));
            time.Location = new Point(56, 45);
            time.Size = new Size(330, 22);
            card.Controls.Add(time);

            string semanticStatus = BridgeClient.StringValue(result, "semantic_status");
            string editingStatus = BridgeClient.StringValue(result, "editing_status");
            string badgeText;
            if (semanticStatus == "rejected_machine_conflict" && editingStatus == "index_limited")
                badgeText = "硬冲突";
            else if (semanticStatus == "unverified" || editingStatus == "technical_failure")
                badgeText = "证据不完整";
            else if (semanticStatus == "needs_review" && editingStatus == "index_limited")
                badgeText = "存在分歧，仅供检索";
            else if (semanticStatus == "machine_reviewed" && editingStatus == "index_limited")
                badgeText = "关键判断一致，但可用语义不足";
            else if (semanticStatus == "machine_reviewed" && editingStatus == "index_ready")
                badgeText = "关键语义一致";
            else
                throw new InvalidOperationException("数据库中的语义/编辑状态组合不一致");
            Label badge = MakeLabel(badgeText, 8.5F, FontStyle.Bold, AccentColor);
            badge.Location = new Point(392, 45);
            badge.Size = new Size(300, 22);
            card.Controls.Add(badge);

            string descriptionText = BridgeClient.StringValue(result, "description");
            if (string.IsNullOrEmpty(descriptionText)) descriptionText = "该片段没有可显示的语义描述";
            Label description = MakeLabel(descriptionText, 9.5F, FontStyle.Regular, TextColor);
            description.Location = new Point(56, 73);
            description.Size = new Size(650, 25);
            description.AutoEllipsis = true;
            description.Anchor = AnchorStyles.Left | AnchorStyles.Top | AnchorStyles.Right;
            card.Controls.Add(description);

            string candidateText = BridgeClient.StringValue(result, "candidate_description");
            Label candidateDescription = MakeLabel(
                string.IsNullOrEmpty(candidateText) ? "模型候选描述：无" : "模型候选描述：" + candidateText,
                8.5F, FontStyle.Regular, MutedColor);
            candidateDescription.Location = new Point(56, 101);
            candidateDescription.Size = new Size(650, 23);
            candidateDescription.AutoEllipsis = true;
            candidateDescription.Anchor = AnchorStyles.Left | AnchorStyles.Top | AnchorStyles.Right;
            card.Controls.Add(candidateDescription);

            string tagsText = TagsText(result);
            Label tags = MakeLabel(tagsText, 8.5F, FontStyle.Regular, MutedColor);
            tags.Location = new Point(56, 132);
            tags.Size = new Size(460, 24);
            tags.AutoEllipsis = true;
            tags.Anchor = AnchorStyles.Left | AnchorStyles.Top | AnchorStyles.Right;
            card.Controls.Add(tags);

            FlatButton play = new FlatButton("播放片段", AccentColor, Color.White);
            play.Size = new Size(104, 34);
            play.Anchor = AnchorStyles.Right | AnchorStyles.Bottom;
            play.Location = new Point(card.Width - 122, card.Height - 48);
            play.AccessibleName = "播放原片片段 " + file.Text + " " + time.Text;
            play.Click += async delegate { await ResolveAndPlayAsync(result, false); };
            card.Controls.Add(play);

            FlatButton reveal = new FlatButton("显示原片", Color.FromArgb(48, 55, 65), TextColor);
            reveal.Size = new Size(98, 34);
            reveal.Anchor = AnchorStyles.Right | AnchorStyles.Bottom;
            reveal.Location = new Point(card.Width - 230, card.Height - 48);
            reveal.AccessibleName = "在资源管理器中显示原片 " + file.Text;
            reveal.Click += async delegate { await ResolveAndPlayAsync(result, true); };
            card.Controls.Add(reveal);

            object[] conflicts = BridgeClient.ArrayValue(result, "conflicts");
            if (conflicts.Length > 0)
            {
                FlatButton conflictDetails = new FlatButton("查看分歧", Color.FromArgb(48, 55, 65), TextColor);
                conflictDetails.Size = new Size(94, 34);
                conflictDetails.Anchor = AnchorStyles.Right | AnchorStyles.Bottom;
                conflictDetails.Location = new Point(card.Width - 334, card.Height - 48);
                conflictDetails.AccessibleName = "查看冲突和分歧详情 " + file.Text + " " + time.Text;
                conflictDetails.Click += delegate
                {
                    ShowConflictDetails(result);
                };
                card.Controls.Add(conflictDetails);
            }
            return card;
        }

        private string TagsText(Dictionary<string, object> result)
        {
            object[] tags = BridgeClient.ArrayValue(result, "tags");
            List<string> values = new List<string>();
            for (int index = 0; index < tags.Length && values.Count < 4; index++)
            {
                string tag = Convert.ToString(tags[index], CultureInfo.InvariantCulture);
                if (!string.IsNullOrEmpty(tag)) values.Add(tag);
            }
            object[] conflicts = BridgeClient.ArrayValue(result, "conflicts");
            if (conflicts.Length > 0)
                values.Insert(0, conflicts.Length.ToString(CultureInfo.InvariantCulture) + " 条冲突/分歧详情");
            string mediaState = BridgeClient.StringValue(result, "media_state");
            if (mediaState != "ready") values.Insert(0, mediaState == "changed" ? "原片已变化" : "原片离线");
            return values.Count == 0 ? "原片画面语义" : string.Join("  ·  ", values.ToArray());
        }

        private string ConflictDetailsText(Dictionary<string, object> result)
        {
            object[] conflicts = BridgeClient.ArrayValue(result, "conflicts");
            List<string> rows = new List<string>();
            int count = Math.Min(conflicts.Length, 20);
            for (int index = 0; index < count; index++)
            {
                Dictionary<string, object> conflict = conflicts[index] as Dictionary<string, object>;
                if (conflict == null) continue;
                string kind = BridgeClient.StringValue(conflict, "kind");
                string field = BridgeClient.StringValue(conflict, "field");
                string detail = BridgeClient.StringValue(conflict, "detail");
                if (detail.Length > 400) detail = detail.Substring(0, 397) + "...";
                rows.Add(
                    (index + 1).ToString(CultureInfo.InvariantCulture) + ". kind: " + kind +
                    Environment.NewLine + "field: " + field +
                    Environment.NewLine + "detail: " + detail
                );
            }
            if (conflicts.Length > count)
                rows.Add("其余 " + (conflicts.Length - count).ToString(CultureInfo.InvariantCulture) + " 条未显示。");
            return rows.Count == 0 ? "没有可显示的冲突详情。" : string.Join(Environment.NewLine + Environment.NewLine, rows.ToArray());
        }

        private void ShowConflictDetails(Dictionary<string, object> result)
        {
            using (Form dialog = new Form())
            {
                dialog.Text = "冲突/分歧详情";
                dialog.Icon = SystemIcons.Information;
                dialog.StartPosition = FormStartPosition.CenterParent;
                dialog.FormBorderStyle = FormBorderStyle.Sizable;
                dialog.ClientSize = new Size(680, 410);
                dialog.MinimumSize = new Size(500, 300);
                dialog.BackColor = WindowColor;
                dialog.ForeColor = TextColor;
                dialog.Font = new Font("Microsoft YaHei UI", 9F);
                dialog.ShowInTaskbar = false;
                dialog.MinimizeBox = false;
                dialog.AccessibleName = "冲突和分歧详情";

                Label heading = new Label();
                heading.Text = "原始双模型分歧";
                heading.Font = new Font("Microsoft YaHei UI", 13F, FontStyle.Bold);
                heading.ForeColor = TextColor;
                heading.Location = new Point(24, 20);
                heading.Size = new Size(620, 32);
                heading.Anchor = AnchorStyles.Top | AnchorStyles.Left | AnchorStyles.Right;
                dialog.Controls.Add(heading);

                TextBox details = new TextBox();
                details.Multiline = true;
                details.ReadOnly = true;
                details.ScrollBars = ScrollBars.Vertical;
                details.WordWrap = true;
                details.Text = ConflictDetailsText(result);
                details.AccessibleName = "kind、field、detail 原始分歧字段";
                details.BackColor = SurfaceColor;
                details.ForeColor = TextColor;
                details.BorderStyle = BorderStyle.None;
                details.Font = new Font("Consolas", 10F);
                details.Location = new Point(24, 64);
                details.Size = new Size(632, 274);
                details.Anchor = AnchorStyles.Top | AnchorStyles.Bottom | AnchorStyles.Left | AnchorStyles.Right;
                dialog.Controls.Add(details);

                FlatButton close = new FlatButton("关闭", AccentColor, TextColor);
                close.Size = new Size(96, 36);
                close.Location = new Point(560, 354);
                close.Anchor = AnchorStyles.Bottom | AnchorStyles.Right;
                close.DialogResult = DialogResult.OK;
                dialog.AcceptButton = close;
                dialog.CancelButton = close;
                dialog.Controls.Add(close);
                dialog.ShowDialog(this);
            }
        }

        private async Task ResolveAndPlayAsync(Dictionary<string, object> result, bool revealOnly)
        {
            Dictionary<string, object> parameters = new Dictionary<string, object>();
            parameters["clip_id"] = BridgeClient.StringValue(result, "clip_id");
            parameters["attempt_id"] = BridgeClient.StringValue(result, "attempt_id");
            parameters["segment_index"] = BridgeClient.IntValue(result, "segment_index");
            SetBusyStatus("正在验证原片…", "检查文件大小与 SHA-256", true);
            try
            {
                Dictionary<string, object> media = await bridge.SendAsync("media.resolve", parameters);
                string path = BridgeClient.StringValue(media, "path");
                if (revealOnly)
                {
                    RevealFile(path);
                    SetReadyStatus("已在资源管理器中定位原片", BridgeClient.StringValue(media, "time_range"));
                    return;
                }
                if (string.IsNullOrEmpty(config.FFplayExe) || !File.Exists(config.FFplayExe))
                {
                    RevealFile(path);
                    MessageBox.Show(this, "未找到 ffplay，已在资源管理器中定位原片。",
                        "播放原片", MessageBoxButtons.OK, MessageBoxIcon.Information);
                    SetReadyStatus("已定位原片", BridgeClient.StringValue(media, "time_range"));
                    return;
                }
                double start = BridgeClient.DoubleValue(media, "start_seconds");
                double end = BridgeClient.DoubleValue(media, "end_seconds");
                ProcessStartInfo info = new ProcessStartInfo();
                info.FileName = config.FFplayExe;
                info.Arguments = "-hide_banner -loglevel error -autoexit -ss " +
                    start.ToString("0.######", CultureInfo.InvariantCulture) + " -t " +
                    Math.Max(0.001, end - start).ToString("0.######", CultureInfo.InvariantCulture) +
                    " -window_title " + BridgeClient.Quote("原片片段 · " + Path.GetFileName(path)) +
                    " " + BridgeClient.Quote(path);
                info.UseShellExecute = false;
                info.CreateNoWindow = true;
                Process.Start(info);
                SetReadyStatus("已打开原片片段", BridgeClient.StringValue(media, "time_range"));
            }
            catch (Exception exception)
            {
                SetErrorStatus("无法打开原片", Program.SafeMessage(exception));
            }
        }

        private static void RevealFile(string path)
        {
            ProcessStartInfo info = new ProcessStartInfo();
            info.FileName = "explorer.exe";
            info.Arguments = "/select," + BridgeClient.Quote(path);
            info.UseShellExecute = false;
            Process.Start(info);
        }

        private void ShowEmpty(string title, string body)
        {
            resultsFlow.Controls.Clear();
            emptyTitle = MakeLabel(title, 16F, FontStyle.Bold, TextColor);
            emptyTitle.AutoSize = true;
            emptyTitle.Margin = new Padding(18, 42, 0, 0);
            resultsFlow.Controls.Add(emptyTitle);
            emptyBody = MakeLabel(body, 9.5F, FontStyle.Regular, MutedColor);
            emptyBody.AutoSize = true;
            emptyBody.Margin = new Padding(18, 12, 0, 0);
            resultsFlow.Controls.Add(emptyBody);
            resultTitle.Text = "搜索画面";
        }

        private void ResizeResultCards()
        {
            if (resultsFlow == null) return;
            int width = Math.Max(620, resultsFlow.ClientSize.Width - 34);
            foreach (Control control in resultsFlow.Controls)
            {
                CardPanel card = control as CardPanel;
                if (card != null) card.Width = width;
            }
        }

        private void OnBridgeEvent(Dictionary<string, object> message)
        {
            if (closing || IsDisposed) return;
            try
            {
                BeginInvoke((MethodInvoker)delegate
                {
                    string eventName = BridgeClient.StringValue(message, "event");
                    Dictionary<string, object> data = BridgeClient.ObjectValue(message, "data");
                    if (eventName == "analysis.progress") ApplyAnalysisProgress(data);
                    else if (eventName == "analysis.telemetry") ApplyAnalysisTelemetry(data);
                    else if (eventName == "media.inspection_progress") ApplyMediaInspectionProgress(data);
                    else if (eventName == "analysis.completed")
                    {
                        ApplyRuntimeDetails(data, true);
                        runtimeDetails.State = "completed";
                        RefreshRuntimeDetails();
                        SetAnalysisState(false);
                        if (BridgeClient.BoolValue(data, "library_published", true))
                        {
                            Dictionary<string, object> library =
                                BridgeClient.ObjectValue(data, "library");
                            ApplyLibrary(library);
                            SetReadyStatus(
                                "分析完成，可以语义搜索",
                                ReviewModePublishedStatusText(
                                    BridgeClient.StringValue(data, "review_mode"),
                                    library));
                        }
                        else
                        {
                            SetLimitedStatus(
                                "分析完成，未替换当前搜索库",
                                ReviewModeLimitedStatusText(
                                    BridgeClient.StringValue(data, "review_mode")));
                        }
                        searchBox.Focus();
                    }
                    else if (eventName == "analysis.failed")
                    {
                        ApplyRuntimeDetails(data, true);
                        runtimeDetails.State = "failed";
                        RefreshRuntimeDetails();
                        SetAnalysisState(false);
                        Dictionary<string, object> error = BridgeClient.ObjectValue(data, "error");
                        SetErrorStatus("分析未完成", BridgeClient.StringValue(error, "message"));
                    }
                    else if (eventName == "system.fatal")
                    {
                        if (analysisRunning)
                        {
                            runtimeDetails.State = "failed";
                            RefreshRuntimeDetails();
                        }
                        Dictionary<string, object> error = BridgeClient.ObjectValue(data, "error");
                        SetErrorStatus("本地分析引擎不可用", BridgeClient.StringValue(error, "message"));
                        searchButton.Enabled = false;
                        analyzeButton.Enabled = false;
                    }
                });
            }
            catch { }
        }

        private void ApplyAnalysisProgress(Dictionary<string, object> data)
        {
            string state = BridgeClient.StringValue(data, "state");
            if (!analysisRunning && state == "running") return;
            ApplyRuntimeDetails(data, state == "cancelled" || state == "failed");
            if (state == "cancelled")
            {
                runtimeDetails.State = "cancelled";
                RefreshRuntimeDetails();
                SetAnalysisState(false);
                SetReadyStatus("分析已停止", "现有可搜索素材库保持不变");
                return;
            }
            analysisRunning = true;
            UpdateActionState();
            string message = BridgeClient.StringValue(data, "message");
            if (!string.IsNullOrEmpty(message)) statusLabel.Text = message;
            string stage = BridgeClient.StringValue(data, "stage");
            stageLabel.Text = StageText(stage, analysisReviewMode);
            ApplyVideoCountProgress(data, "已识别");
            progressBar.Visible = true;
            statusDot.BackColor = AccentColor;
        }

        private void ApplyAnalysisTelemetry(Dictionary<string, object> data)
        {
            if (!analysisRunning) return;
            ApplyRuntimeDetails(data);
            string stage = BridgeClient.StringValue(data, "stage");
            if (!string.IsNullOrEmpty(stage)) stageLabel.Text = StageText(stage, analysisReviewMode);
            ApplyVideoCountProgress(data, "已识别");
            progressBar.Visible = true;
            statusDot.BackColor = AccentColor;
        }

        private void ApplyMediaInspectionProgress(Dictionary<string, object> data)
        {
            if (!folderInspectionRunning) return;
            string state = BridgeClient.StringValue(data, "state");
            string message = BridgeClient.StringValue(data, "message");
            if (!string.IsNullOrEmpty(message)) statusLabel.Text = message;
            ApplyCountProgress(
                OptionalNumber(data, "progress"),
                OptionalNumber(data, "completed"),
                OptionalNumber(data, "total"),
                OptionalNumber(data, "remaining"),
                "已读取");
            if (state == "running") statusDot.BackColor = AccentColor;
        }

        private bool ApplyVideoCountProgress(Dictionary<string, object> data, string verb)
        {
            double? completed = OptionalNumber(data, "video_completed");
            double? total = OptionalNumber(data, "video_total");
            double? remaining = OptionalNumber(data, "video_remaining");
            if (!remaining.HasValue) remaining = OptionalNumber(data, "remaining");
            if (!completed.HasValue && total.HasValue && remaining.HasValue)
                completed = Math.Max(0.0, total.Value - remaining.Value);
            double? progress = OptionalNumber(data, "progress");
            if (!completed.HasValue && !total.HasValue && !remaining.HasValue && !progress.HasValue)
                return false;
            ApplyCountProgress(progress, completed, total, remaining, verb);
            return true;
        }

        private void ApplyCountProgress(
            double? progress, double? completed, double? total, double? remaining, string verb)
        {
            double? percentage = RuntimeProgressPercent(progress, completed, total);
            if (percentage.HasValue)
            {
                progressBar.Style = ProgressBarStyle.Continuous;
                progressBar.Value = Math.Max(0, Math.Min(100,
                    (int)Math.Round(percentage.Value, MidpointRounding.AwayFromZero)));
            }
            else progressBar.Style = ProgressBarStyle.Marquee;
            progressBar.Visible = true;

            if (!remaining.HasValue && total.HasValue && completed.HasValue)
                remaining = Math.Max(0.0, total.Value - completed.Value);
            string text;
            if (completed.HasValue && total.HasValue && remaining.HasValue)
                text = verb + " " + Math.Max(0.0, completed.Value).ToString("0", CultureInfo.InvariantCulture) +
                    " / " + Math.Max(0.0, total.Value).ToString("0", CultureInfo.InvariantCulture) +
                    " 个 · 剩余 " + remaining.Value.ToString("0", CultureInfo.InvariantCulture) + " 个";
            else if (completed.HasValue)
                text = verb + " " + Math.Max(0.0, completed.Value).ToString("0", CultureInfo.InvariantCulture) + " 个";
            else text = "正在准备数量进度…";
            SetProgressText(text);
        }

        private void SetProgressText(string text)
        {
            if (progressTextLabel == null) return;
            progressTextLabel.Text = text ?? string.Empty;
            progressTextLabel.AccessibleDescription = progressTextLabel.Text;
            progressTextLabel.Visible = progressTextLabel.Text.Length > 0;
        }

        private static double? OptionalNumber(Dictionary<string, object> value, string key)
        {
            object raw;
            if (value == null || !value.TryGetValue(key, out raw) || raw == null || raw is bool)
                return null;
            try
            {
                double number = Convert.ToDouble(raw, CultureInfo.InvariantCulture);
                return double.IsNaN(number) || double.IsInfinity(number) ? (double?)null : number;
            }
            catch { return null; }
        }

        private bool ApplyRuntimeProgressBar()
        {
            double? percentage = RuntimeProgressPercent(
                runtimeDetails.Progress, runtimeDetails.Completed, runtimeDetails.Total);
            if (!percentage.HasValue) return false;
            progressBar.Style = ProgressBarStyle.Continuous;
            progressBar.Value = Math.Max(0, Math.Min(100,
                (int)Math.Round(percentage.Value, MidpointRounding.AwayFromZero)));
            return true;
        }

        private static string StageText(string stage, string reviewMode)
        {
            if (stage == "semantic_analysis")
            {
                if (reviewMode == "fast") return "Qwen 快速识别（未审核）";
                if (reviewMode == "conflict_review")
                    return "Qwen 语义生成 → Gemma 盲审 → 仅真实分歧调用裁决";
                return "Qwen 语义生成与 Gemma 盲审确认";
            }
            if (stage == "editing_index") return "确认可检索的原片时间段";
            if (stage == "retrieval_index") return "生成 SigLIP2 真实像素检索向量";
            return "本地分析处理中";
        }

        private void OnBridgeClosed()
        {
            if (closing || IsDisposed) return;
            try
            {
                BeginInvoke((MethodInvoker)delegate
                {
                    if (analysisRunning)
                    {
                        runtimeDetails.State = "failed";
                        RefreshRuntimeDetails();
                    }
                    SetErrorStatus("本地分析引擎已退出", "请关闭并重新打开 App");
                    searchButton.Enabled = false;
                    analyzeButton.Enabled = false;
                    cancelButton.Enabled = false;
                });
            }
            catch { }
        }

        private void SetAnalysisState(bool running)
        {
            analysisRunning = running;
            cancelButton.Visible = running;
            cancelButton.Enabled = running;
            analyzeButton.Visible = !running;
            if (reviewModeComboBox != null) reviewModeComboBox.Enabled = !running;
            UpdateActionState();
        }

        private void UpdateActionState()
        {
            searchButton.Enabled = !analysisRunning && !searchRunning;
            searchBox.Enabled = !analysisRunning && !searchRunning;
            chooseFolderButton.Enabled = !analysisRunning && !folderInspectionRunning;
            if (modifySelectionButton != null)
                modifySelectionButton.Enabled = !analysisRunning && !folderInspectionRunning &&
                    inspectedVideos.Count > 0;
            analyzeButton.Enabled = !analysisRunning && !searchRunning && !folderInspectionRunning &&
                !string.IsNullOrEmpty(selectedFolder) && SelectedVideoCount() > 0;
            if (reviewModeComboBox != null)
                reviewModeComboBox.Enabled = !analysisRunning && !searchRunning && !folderInspectionRunning;
        }

        private void SetBusyStatus(string title, string detail, bool indeterminate)
        {
            statusDot.BackColor = AccentColor;
            statusLabel.Text = title;
            stageLabel.Text = detail;
            progressBar.Visible = true;
            progressBar.Style = indeterminate ? ProgressBarStyle.Marquee : ProgressBarStyle.Continuous;
            if (!indeterminate) progressBar.Value = 0;
            SetProgressText(indeterminate ? "正在准备…" : "进度 0%");
        }

        private void SetReadyStatus(string title, string detail)
        {
            statusDot.BackColor = SuccessColor;
            statusLabel.Text = title;
            stageLabel.Text = detail;
            progressBar.Visible = false;
            SetProgressText("");
        }

        private void SetLimitedStatus(string title, string detail)
        {
            statusDot.BackColor = Color.FromArgb(226, 171, 70);
            statusLabel.Text = title;
            stageLabel.Text = string.IsNullOrEmpty(detail)
                ? "当前搜索库保持不变" : detail;
            progressBar.Visible = false;
            SetProgressText("");
        }

        private void SetErrorStatus(string title, string detail)
        {
            statusDot.BackColor = Color.FromArgb(232, 93, 105);
            statusLabel.Text = title;
            stageLabel.Text = string.IsNullOrEmpty(detail) ? "请检查本地运行环境" : detail;
            progressBar.Visible = false;
            SetProgressText("");
        }

        protected override void OnKeyDown(KeyEventArgs e)
        {
            if (e.Control && e.KeyCode == Keys.O)
            {
                e.SuppressKeyPress = true;
                ChooseFolder();
            }
            else if (e.Control && e.KeyCode == Keys.L)
            {
                e.SuppressKeyPress = true;
                searchBox.Focus();
                searchBox.SelectAll();
            }
            else if (e.KeyCode == Keys.Escape && searchBox.TextLength > 0)
            {
                searchBox.Clear();
                ShowEmpty("描述一个画面开始搜索",
                    "支持中文和英文。搜索结果会精确显示原片名称与时间范围。");
            }
            base.OnKeyDown(e);
        }

        private void OnFormClosing(object sender, FormClosingEventArgs e)
        {
            if (closing) return;
            if (analysisRunning && MessageBox.Show(this,
                "分析仍在运行。停止分析并退出？现有可搜索素材库不会受影响。",
                "退出本地视频语义", MessageBoxButtons.OKCancel,
                MessageBoxIcon.Warning) != DialogResult.OK)
            {
                e.Cancel = true;
                return;
            }
            closing = true;
            bridge.Dispose();
        }

        [DllImport("user32.dll", CharSet = CharSet.Unicode)]
        private static extern IntPtr SendMessage(IntPtr handle, int message, IntPtr wParam, string lParam);

        private static void SetCueBanner(TextBox box, string text)
        {
            EventHandler handler = null;
            handler = delegate
            {
                if (!box.IsHandleCreated) return;
                SendMessage(box.Handle, 0x1501, new IntPtr(1), text);
                box.HandleCreated -= handler;
            };
            box.HandleCreated += handler;
        }
    }
}
