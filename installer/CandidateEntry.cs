using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Text;
using System.Threading.Tasks;
using System.Web.Script.Serialization;
using System.Windows.Forms;

internal static class CandidateEntry
{
    private static readonly string AppRoot = AppDomain.CurrentDomain.BaseDirectory;
    private static readonly string DefaultWorkspace = Path.Combine(
        Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),
        "MontageAgent", "WindowsRetrieval");

    // Windows passes a single UTF-16 command line to a child process.
    private static string Quote(string path)
    {
        return "\"" + path.TrimEnd('\\').Replace("\"", "\\\"") +
            new string('\\', 2 * (path.Length - path.TrimEnd('\\').Length)) + "\"";
    }

    [STAThread]
    private static int Main(string[] args)
    {
        try
        {
            if (args.Length > 0 && args[0] != "--workspace")
                return RunUtility(args);

            if (args.Length != 0 && args.Length != 2) return 2;
            string workspace = args.Length == 2 ? Path.GetFullPath(args[1]) : DefaultWorkspace;
            Application.EnableVisualStyles();
            Application.SetCompatibleTextRenderingDefault(false);
            Application.Run(new IndexWindow(workspace));
            return 0;
        }
        catch (Exception error)
        {
            MessageBox.Show(error.Message, "Montage Agent · Windows Indexer");
            return 1;
        }
    }

    private static void OpenPath(string path)
    {
        Process.Start(new ProcessStartInfo(path) { UseShellExecute = true });
    }

    private static int RunUtility(string[] args)
    {
        string script;
        string arguments;
        if (args[0] == "--production" && args.Length == 3)
        {
            script = "production.ps1";
            arguments = "-Profile " + Quote(args[1]) + " -WorkRoot " + Quote(args[2]);
        }
        else if (args[0] == "--bootstrap" && args.Length == 2)
        {
            script = "bootstrap.ps1";
            arguments = "-RuntimeRoot " + Quote(args[1]) + " -IncludeMediaTools";
        }
        else if (args[0] == "--scan" && args.Length == 5)
        {
            script = "scan.ps1";
            arguments = "-RuntimeRoot " + Quote(args[1]) + " -Media " + Quote(args[2]) +
                " -Output " + Quote(args[3]) + " -FFprobe " + Quote(args[4]);
        }
        else return 2;

        string powershell = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.System),
            @"WindowsPowerShell\v1.0\powershell.exe");
        return Run(powershell, "-NoProfile -ExecutionPolicy Bypass -File " +
            Quote(Path.Combine(AppRoot, "installer", script)) + " " + arguments,
            Console.WriteLine, Console.Error.WriteLine);
    }

    private static int Run(string executable, string arguments, Action<string> output, Action<string> error)
    {
        var info = new ProcessStartInfo(executable, arguments)
        {
            UseShellExecute = false,
            RedirectStandardOutput = true,
            RedirectStandardError = true,
            StandardOutputEncoding = Encoding.UTF8,
            StandardErrorEncoding = Encoding.UTF8,
            CreateNoWindow = true,
            WorkingDirectory = AppRoot
        };
        using (var process = Process.Start(info))
        {
            process.OutputDataReceived += (sender, data) => { if (data.Data != null) output(data.Data); };
            process.ErrorDataReceived += (sender, data) => { if (data.Data != null) error(data.Data); };
            process.BeginOutputReadLine();
            process.BeginErrorReadLine();
            process.WaitForExit();
            return process.ExitCode;
        }
    }

    private sealed class IndexWindow : Form
    {
        private readonly string workspace;
        private readonly string profilePath;
        private readonly TextBox media = new TextBox { AccessibleName = "Footage folder", Dock = DockStyle.Fill };
        private readonly Button browse = new Button { Text = "Browse…", AutoSize = true };
        private readonly Button index = new Button { Text = "Build Mac index", AutoSize = true };
        private readonly Button settings = new Button { Text = "Index environment…", AutoSize = true };
        private readonly Button open = new Button { Text = "Open Mac import folder", AutoSize = true, Enabled = false };
        private readonly Label status = new Label { AccessibleName = "Index status", Dock = DockStyle.Fill, AutoSize = true };
        private readonly ProgressBar progress = new ProgressBar { Dock = DockStyle.Fill, Visible = false };
        private readonly Button log = new Button { Text = "Open index log", AutoSize = true, Enabled = false };
        private bool running;
        private string delivery;
        private string logPath;

        internal IndexWindow(string workspace)
        {
            this.workspace = workspace;
            profilePath = Path.Combine(workspace, "index-environment.json");
            Text = "Montage Agent · Windows Indexer";
            Font = SystemFonts.MessageBoxFont;
            AutoScaleMode = AutoScaleMode.Font;
            StartPosition = FormStartPosition.CenterScreen;
            ClientSize = new Size(710, 300);
            MinimumSize = new Size(550, 265);

            var layout = new TableLayoutPanel
            {
                Dock = DockStyle.Fill, ColumnCount = 2, RowCount = 6,
                Padding = new Padding(24), AutoSize = true
            };
            layout.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 100));
            layout.ColumnStyles.Add(new ColumnStyle(SizeType.AutoSize));
            var title = new Label { Text = "Footage folder", AutoSize = true, Font = new Font(Font.FontFamily, 20) };
            layout.Controls.Add(title, 0, 0);
            layout.SetColumnSpan(title, 2);
            layout.Controls.Add(media, 0, 1);
            layout.Controls.Add(browse, 1, 1);
            var actions = new FlowLayoutPanel { AutoSize = true, Dock = DockStyle.Fill, WrapContents = true };
            actions.Controls.Add(index);
            actions.Controls.Add(settings);
            actions.Controls.Add(open);
            actions.Controls.Add(log);
            layout.Controls.Add(actions, 0, 2);
            layout.SetColumnSpan(actions, 2);
            layout.Controls.Add(status, 0, 3);
            layout.SetColumnSpan(status, 2);
            layout.Controls.Add(progress, 0, 4);
            layout.SetColumnSpan(progress, 2);
            Controls.Add(layout);

            status.Text = File.Exists(profilePath) ? "Choose a footage folder to build a searchable Mac index."
                : "Set up the index environment once, then choose a footage folder.";
            browse.Click += (sender, args) =>
            {
                using (var dialog = new FolderBrowserDialog { Description = "Choose the footage folder", ShowNewFolderButton = false })
                {
                    if (Directory.Exists(media.Text)) dialog.SelectedPath = media.Text;
                    if (dialog.ShowDialog(this) == DialogResult.OK) media.Text = dialog.SelectedPath;
                }
            };
            index.Click += async (sender, args) => await StartIndex();
            settings.Click += (sender, args) => Configure();
            open.Click += (sender, args) => OpenPath(delivery);
            log.Click += (sender, args) => OpenPath(logPath);
            FormClosing += (sender, args) => { if (running) args.Cancel = true; };
        }

        private static Dictionary<string, string> ReadProfile(string path)
        {
            return new JavaScriptSerializer().Deserialize<Dictionary<string, string>>(File.ReadAllText(path));
        }

        private void Configure()
        {
            try
            {
                Dictionary<string, string> saved = File.Exists(profilePath) ? ReadProfile(profilePath)
                    : new Dictionary<string, string>();
                using (var dialog = new EnvironmentWindow(saved))
                {
                    if (dialog.ShowDialog(this) != DialogResult.OK) return;
                    Directory.CreateDirectory(workspace);
                    string temporary = Path.Combine(workspace, Guid.NewGuid().ToString("N") + ".json");
                    try
                    {
                        File.WriteAllText(temporary, new JavaScriptSerializer().Serialize(dialog.Profile),
                            new UTF8Encoding(false));
                        if (File.Exists(profilePath)) File.Replace(temporary, profilePath, null);
                        else File.Move(temporary, profilePath);
                    }
                    finally
                    {
                        if (File.Exists(temporary)) File.Delete(temporary);
                    }
                    status.Text = "Index environment saved. Choose a footage folder to build an index.";
                }
            }
            catch (Exception error)
            {
                status.Text = error.Message;
            }
        }

        private async Task StartIndex()
        {
            if (!Directory.Exists(media.Text))
            {
                status.Text = "Choose an existing footage folder.";
                return;
            }
            if (!File.Exists(profilePath))
            {
                Configure();
                if (!File.Exists(profilePath)) return;
            }

            SetRunning(true);
            status.Text = "Checking the index environment…";
            open.Enabled = log.Enabled = false;
            try
            {
                var profile = ReadProfile(profilePath);
                string selected = Path.GetFullPath(media.Text);
                string job = DateTime.UtcNow.ToString("yyyyMMdd-HHmmss") + "-" + Guid.NewGuid().ToString("N").Substring(0, 8);
                string work = Path.Combine(workspace, "Indexes", job);
                logPath = Path.Combine(work, "index.log");
                delivery = Path.Combine(work, "Mac Import");
                if (Path.GetFullPath(workspace).TrimEnd('\\').StartsWith(
                    selected.TrimEnd('\\') + "\\", StringComparison.OrdinalIgnoreCase) ||
                    String.Equals(workspace.TrimEnd('\\'), selected.TrimEnd('\\'), StringComparison.OrdinalIgnoreCase))
                    throw new ArgumentException("Choose a footage folder outside the app's index workspace.");

                var notifier = (IProgress<string>)new Progress<string>(ShowStage);
                string script = Path.Combine(AppRoot, "installer", "index_folder.py");
                var transcript = new Queue<string>();
                string errorDetail = "";
                Action<string> record = line =>
                {
                    lock (transcript)
                    {
                        if (transcript.Count >= 200) transcript.Dequeue();
                        transcript.Enqueue(line);
                    }
                };
                int exitCode = await Task.Run(() => Run(profile["PythonExe"],
                    "-B -u -X utf8 " + Quote(script) +
                    " --profile " + Quote(profilePath) + " --media " + Quote(selected) +
                    " --work " + Quote(work),
                    line =>
                    {
                        record(line);
                        if (line.StartsWith("STAGE:", StringComparison.Ordinal)) notifier.Report(line);
                    },
                    line =>
                    {
                        record(line);
                        if (!String.IsNullOrWhiteSpace(line)) errorDetail = line.Trim();
                    }));
                if (Directory.Exists(work)) File.WriteAllLines(logPath, transcript, new UTF8Encoding(false));

                if (exitCode != 0 || !Directory.Exists(delivery))
                {
                    status.Text = File.Exists(logPath) ? "Indexing stopped. Open the index log for details."
                        : String.IsNullOrWhiteSpace(errorDetail) ? "Indexing stopped. Check the index environment."
                        : errorDetail.Substring(0, Math.Min(errorDetail.Length, 160));
                    return;
                }
                status.Text = "Index ready. Open the Mac import folder to transfer it.";
                open.Enabled = true;
            }
            catch (Exception error)
            {
                status.Text = error.Message;
            }
            finally
            {
                log.Enabled = File.Exists(logPath);
                SetRunning(false);
            }
        }

        private void SetRunning(bool active)
        {
            running = active;
            media.Enabled = browse.Enabled = index.Enabled = settings.Enabled = !active;
            progress.Visible = active;
            progress.Style = active ? ProgressBarStyle.Marquee : ProgressBarStyle.Blocks;
        }

        private void ShowStage(string line)
        {
            if (!running) return;
            if (line == "STAGE:discover") status.Text = "Checking the footage folder and CUDA…";
            else if (line.StartsWith("STAGE:analyze:", StringComparison.Ordinal))
                status.Text = "Analyzing " + line.Substring("STAGE:analyze:".Length) + " video files on the GPU…";
            else if (line == "STAGE:edit") status.Text = "Preparing searchable footage segments…";
            else if (line == "STAGE:encode") status.Text = "Building the semantic index…";
            else if (line == "STAGE:verify") status.Text = "Checking the Mac import files…";
        }
    }

    private sealed class EnvironmentWindow : Form
    {
        private readonly TextBox python = new TextBox();
        private readonly TextBox tools = new TextBox();
        private readonly TextBox models = new TextBox();
        private readonly TextBox bundle = new TextBox();
        private readonly ComboBox device = new ComboBox { DropDownStyle = ComboBoxStyle.DropDownList };
        internal Dictionary<string, string> Profile { get; private set; }

        internal EnvironmentWindow(Dictionary<string, string> values)
        {
            Text = "Index environment";
            Font = SystemFonts.MessageBoxFont;
            AutoScaleMode = AutoScaleMode.Font;
            ClientSize = new Size(700, 300);
            StartPosition = FormStartPosition.CenterParent;
            var form = new TableLayoutPanel { ColumnCount = 3, Dock = DockStyle.Fill, Padding = new Padding(20) };
            form.ColumnStyles.Add(new ColumnStyle(SizeType.AutoSize));
            form.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 100));
            form.ColumnStyles.Add(new ColumnStyle(SizeType.AutoSize));
            AddRow(form, 0, "CUDA Python", python, Read(values, "PythonExe"), "Python executable|python.exe");
            string ffmpeg = Read(values, "FFmpeg");
            AddRow(form, 1, "FFmpeg folder", tools, ffmpeg.Length == 0 ? "" : Path.GetDirectoryName(ffmpeg), null);
            AddRow(form, 2, "Qwen cache folder", models, Read(values, "ModelCacheRoot"), null);
            AddRow(form, 3, "SigLIP2 bundle lock", bundle, Read(values, "ModelBundleLock"), "JSON file|*.json");
            AddLabel(form, "Retrieval encoder", 4);
            device.Items.AddRange(new object[] { "CPU", "CUDA" });
            device.SelectedIndex = Read(values, "EncoderDevice") == "cuda" ? 1 : 0;
            form.Controls.Add(device, 1, 4);
            var guide = new LinkLabel { Text = "Index setup guide", AutoSize = true };
            guide.LinkClicked += (sender, args) => OpenPath(Path.Combine(AppRoot, "installer", "ACCEPTANCE.md"));
            form.Controls.Add(guide, 1, 5);
            var buttons = new FlowLayoutPanel { AutoSize = true, Dock = DockStyle.Fill };
            var save = new Button { Text = "Save environment", AutoSize = true };
            var cancel = new Button { Text = "Cancel", DialogResult = DialogResult.Cancel, AutoSize = true };
            save.Click += (sender, args) => Save();
            buttons.Controls.Add(save);
            buttons.Controls.Add(cancel);
            form.Controls.Add(buttons, 1, 6);
            AcceptButton = save;
            CancelButton = cancel;
            Controls.Add(form);
        }

        private static string Read(Dictionary<string, string> values, string key)
        {
            string value;
            return values.TryGetValue(key, out value) ? value : "";
        }

        private static void AddLabel(TableLayoutPanel form, string title, int row)
        {
            form.Controls.Add(new Label { Text = title, Anchor = AnchorStyles.Left, AutoSize = true }, 0, row);
        }

        private void AddRow(TableLayoutPanel form, int row, string title, TextBox field, string value, string filter)
        {
            AddLabel(form, title, row);
            field.AccessibleName = title;
            field.Text = value;
            field.Dock = DockStyle.Fill;
            form.Controls.Add(field, 1, row);
            var select = new Button { Text = "Browse…", AccessibleName = "Browse " + title, AutoSize = true };
            select.Click += (sender, args) =>
            {
                if (filter == null)
                {
                    using (var dialog = new FolderBrowserDialog { Description = title, ShowNewFolderButton = false })
                        if (dialog.ShowDialog(this) == DialogResult.OK) field.Text = dialog.SelectedPath;
                }
                else
                {
                    using (var dialog = new OpenFileDialog { Title = title, Filter = filter })
                        if (dialog.ShowDialog(this) == DialogResult.OK) field.Text = dialog.FileName;
                }
            };
            form.Controls.Add(select, 2, row);
        }

        private void Save()
        {
            try
            {
                string ffmpeg = Path.Combine(tools.Text.Trim(), "ffmpeg.exe");
                string ffprobe = Path.Combine(tools.Text.Trim(), "ffprobe.exe");
                if (!File.Exists(python.Text.Trim()) || !File.Exists(ffmpeg) || !File.Exists(ffprobe) ||
                    !Directory.Exists(models.Text.Trim()) || !File.Exists(bundle.Text.Trim()))
                    throw new ArgumentException("Choose a CUDA Python executable, an FFmpeg folder, a Qwen cache folder, and a SigLIP2 lock file.");
                Profile = new Dictionary<string, string>
                {
                    { "PythonExe", Path.GetFullPath(python.Text.Trim()) },
                    { "FFmpeg", Path.GetFullPath(ffmpeg) },
                    { "FFprobe", Path.GetFullPath(ffprobe) },
                    { "ModelCacheRoot", Path.GetFullPath(models.Text.Trim()) },
                    { "ModelBundleLock", Path.GetFullPath(bundle.Text.Trim()) },
                    { "EncoderDevice", device.SelectedIndex == 1 ? "cuda" : "cpu" }
                };
                DialogResult = DialogResult.OK;
            }
            catch (Exception error)
            {
                MessageBox.Show(this, error.Message, Text);
            }
        }
    }
}
