using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.Drawing.Drawing2D;
using System.IO;
using System.IO.Compression;
using System.Net;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Threading.Tasks;
using System.Windows.Forms;
using Microsoft.Win32;

[assembly: AssemblyTitle("MYTOON Studio Setup")]
[assembly: AssemblyDescription("MYTOON Studio — Webtoon & Video/SRT Автомат суулгагч")]
[assembly: AssemblyProduct("MYTOON Studio")]
[assembly: AssemblyVersion("2.0.0.0")]
[assembly: AssemblyFileVersion("2.0.0.0")]

namespace MytoonSetup
{
    static class BuildConfig
    {
        public const string AppName = "MYTOON Studio";
        public const string AppVersion = "__APP_VERSION__";
        public const string UvZipUrl = "https://github.com/astral-sh/uv/releases/latest/download/uv-x86_64-pc-windows-msvc.zip";
        public static readonly string[] FfmpegZipUrls = new string[]
        {
            "https://github.com/GyanD/codexffmpeg/releases/download/9.1/ffmpeg-9.1-essentials_build.zip",
            "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-win64-gpl.zip",
            "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip"
        };
        public const string YtdlpUrl = "https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp.exe";
        public const string PayloadResourceName = "app-payload.zip";
    }

    internal sealed class CliOptions
    {
        public string InstallDir;
        public bool AutoStart;
        public bool SkipAi;
        public bool NoLaunch;
        public bool NoShortcut;
    }

    internal sealed class ModernProgressBar : Control
    {
        private double _value;
        public double Value
        {
            get { return _value; }
            set
            {
                double clamped = Math.Max(0.0, Math.Min(100.0, value));
                if (Math.Abs(_value - clamped) > 0.05)
                {
                    _value = clamped;
                    Invalidate();
                }
            }
        }

        public Color TrackColor { get; set; }
        public Color FillStartColor { get; set; }
        public Color FillEndColor { get; set; }

        public ModernProgressBar()
        {
            SetStyle(ControlStyles.UserPaint | ControlStyles.AllPaintingInWmPaint | ControlStyles.OptimizedDoubleBuffer, true);
            TrackColor = Color.FromArgb(30, 35, 48);
            FillStartColor = Color.FromArgb(200, 22, 22);
            FillEndColor = Color.FromArgb(239, 51, 51);
            Height = 14;
        }

        protected override void OnPaint(PaintEventArgs e)
        {
            e.Graphics.SmoothingMode = SmoothingMode.AntiAlias;
            int radius = Height / 2;
            Rectangle rect = new Rectangle(0, 0, Width - 1, Height - 1);

            using (GraphicsPath trackPath = RoundedRect(rect, radius))
            using (SolidBrush trackBrush = new SolidBrush(TrackColor))
            {
                e.Graphics.FillPath(trackBrush, trackPath);
            }

            int fillWidth = (int)Math.Round((Width - 1) * (_value / 100.0));
            if (fillWidth > 2)
            {
                int w = Math.Max(Height, fillWidth);
                if (w > Width - 1) w = Width - 1;
                Rectangle fillRect = new Rectangle(0, 0, w, Height - 1);
                using (GraphicsPath fillPath = RoundedRect(fillRect, radius))
                using (LinearGradientBrush fillBrush = new LinearGradientBrush(fillRect, FillStartColor, FillEndColor, LinearGradientMode.Horizontal))
                {
                    e.Graphics.FillPath(fillBrush, fillPath);
                }
            }
        }

        private static GraphicsPath RoundedRect(Rectangle bounds, int radius)
        {
            GraphicsPath path = new GraphicsPath();
            int d = radius * 2;
            if (d > bounds.Height) d = bounds.Height;
            if (d > bounds.Width) d = bounds.Width;
            path.AddArc(bounds.X, bounds.Y, d, d, 180, 90);
            path.AddArc(bounds.Right - d, bounds.Y, d, d, 270, 90);
            path.AddArc(bounds.Right - d, bounds.Bottom - d, d, d, 0, 90);
            path.AddArc(bounds.X, bounds.Bottom - d, d, d, 90, 90);
            path.CloseFigure();
            return path;
        }
    }

    internal sealed class InstallerForm : Form
    {
        [DllImport("dwmapi.dll")]
        private static extern int DwmSetWindowAttribute(IntPtr hwnd, int attr, ref int attrValue, int attrSize);

        private readonly CliOptions _cli;
        private readonly Color _bgDark = Color.FromArgb(9, 11, 16);
        private readonly Color _headerBg = Color.FromArgb(14, 17, 25);
        private readonly Color _cardBg = Color.FromArgb(18, 22, 33);
        private readonly Color _borderCol = Color.FromArgb(36, 43, 61);
        private readonly Color _textPrimary = Color.FromArgb(241, 245, 249);
        private readonly Color _textMuted = Color.FromArgb(148, 163, 184);
        private readonly Color _accent = Color.FromArgb(230, 25, 25);
        private readonly Color _successCol = Color.FromArgb(52, 211, 153);
        private readonly Color _errorCol = Color.FromArgb(248, 113, 113);

        private TextBox _txtDir;
        private Button _btnBrowse;
        private CheckBox _chkAi;
        private CheckBox _chkShortcut;
        private CheckBox _chkAutoLaunch;
        private Label _lblStatusCore;
        private Label _lblStatusTools;
        private Label _lblStatusAi;
        private Label _lblProgressText;
        private Label _lblPercentText;
        private ModernProgressBar _progressBar;
        private TextBox _txtLog;
        private Button _btnInstall;
        private Button _btnCancel;

        private CancellationTokenSource _cts;
        private bool _isInstalling;
        private bool _installSucceeded;
        private string _logFilePath;
        private bool _hasNvidiaGpu;

        public int ExitCode { get; private set; }

        public InstallerForm(CliOptions cli)
        {
            _cli = cli;
            ExitCode = 0;
            _hasNvidiaGpu = DetectNvidiaGpu();
            InitializeUi();
            RefreshExistingStatus();
        }

        protected override void OnHandleCreated(EventArgs e)
        {
            base.OnHandleCreated(e);
            try
            {
                int dark = 1;
                DwmSetWindowAttribute(Handle, 20, ref dark, sizeof(int));
            }
            catch { }
        }

        private static bool DetectNvidiaGpu()
        {
            try
            {
                string[] candidates = new string[]
                {
                    Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.System), "nvidia-smi.exe"),
                    Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.ProgramFiles), "NVIDIA Corporation", "NVSMI", "nvidia-smi.exe")
                };
                foreach (string c in candidates)
                {
                    if (File.Exists(c))
                    {
                        ProcessStartInfo psi = new ProcessStartInfo(c, "-L");
                        psi.UseShellExecute = false;
                        psi.CreateNoWindow = true;
                        psi.RedirectStandardOutput = true;
                        using (Process p = Process.Start(psi))
                        {
                            string outStr = p.StandardOutput.ReadToEnd();
                            p.WaitForExit(3000);
                            if (p.ExitCode == 0 && outStr.IndexOf("GPU", StringComparison.OrdinalIgnoreCase) >= 0)
                                return true;
                        }
                    }
                }
            }
            catch { }
            return false;
        }

        private void InitializeUi()
        {
            Text = BuildConfig.AppName + " — Автомат суулгагч";
            FormBorderStyle = FormBorderStyle.FixedSingle;
            MaximizeBox = false;
            StartPosition = FormStartPosition.CenterScreen;
            ClientSize = new Size(588, 540);
            AutoScaleMode = AutoScaleMode.Font;
            BackColor = _bgDark;
            ForeColor = _textPrimary;
            Font = new Font("Segoe UI", 9.5f, FontStyle.Regular);

            try
            {
                Icon = Icon.ExtractAssociatedIcon(Application.ExecutablePath);
            }
            catch { }

            // Header panel
            Panel header = new Panel();
            header.Bounds = new Rectangle(0, 0, 588, 86);
            header.BackColor = _headerBg;
            Controls.Add(header);

            PictureBox picLogo = new PictureBox();
            picLogo.Bounds = new Rectangle(22, 19, 64, 46);
            picLogo.SizeMode = PictureBoxSizeMode.Zoom;
            picLogo.BackColor = Color.Transparent;
            Image logoImg = LoadEmbeddedLogo();
            if (logoImg != null) picLogo.Image = logoImg;
            header.Controls.Add(picLogo);

            Label lblTitle = new Label();
            lblTitle.Text = "MYTOON STUDIO";
            lblTitle.Font = new Font("Segoe UI Semibold", 15.5f, FontStyle.Bold);
            lblTitle.ForeColor = _textPrimary;
            lblTitle.AutoSize = true;
            lblTitle.Location = new Point(96, 17);
            header.Controls.Add(lblTitle);

            Label lblVer = new Label();
            lblVer.Text = "v" + BuildConfig.AppVersion;
            lblVer.Font = new Font("Segoe UI Semibold", 8.5f, FontStyle.Bold);
            lblVer.ForeColor = Color.White;
            lblVer.BackColor = _accent;
            lblVer.AutoSize = true;
            lblVer.Padding = new Padding(6, 2, 6, 2);
            lblVer.Location = new Point(lblTitle.Left + lblTitle.PreferredWidth + 10, 22);
            header.Controls.Add(lblVer);

            Label lblSub = new Label();
            lblSub.Text = "Webtoon + Video & SRT Downloader · Бүх хэрэгслийг ноут дээр автоматаар суулгана.";
            lblSub.Font = new Font("Segoe UI", 8.8f);
            lblSub.ForeColor = _textMuted;
            lblSub.AutoSize = true;
            lblSub.Location = new Point(97, 48);
            header.Controls.Add(lblSub);

            Panel divider = new Panel();
            divider.Bounds = new Rectangle(0, 85, 588, 1);
            divider.BackColor = _borderCol;
            header.Controls.Add(divider);

            // Install folder row
            Label lblDirTitle = new Label();
            lblDirTitle.Text = "Суулгах хавтас";
            lblDirTitle.Font = new Font("Segoe UI Semibold", 9f);
            lblDirTitle.ForeColor = _textMuted;
            lblDirTitle.AutoSize = true;
            lblDirTitle.Location = new Point(24, 100);
            Controls.Add(lblDirTitle);

            _txtDir = new TextBox();
            _txtDir.Bounds = new Rectangle(24, 121, 442, 26);
            _txtDir.BackColor = _cardBg;
            _txtDir.ForeColor = _textPrimary;
            _txtDir.BorderStyle = BorderStyle.FixedSingle;
            _txtDir.Font = new Font("Segoe UI", 9.5f);
            _txtDir.Text = !string.IsNullOrEmpty(_cli.InstallDir)
                ? _cli.InstallDir
                : Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "MYTOON-Studio");
            _txtDir.TextChanged += delegate { RefreshExistingStatus(); };
            Controls.Add(_txtDir);

            _btnBrowse = new Button();
            _btnBrowse.Text = "Өөрчлөх...";
            _btnBrowse.Bounds = new Rectangle(474, 120, 90, 27);
            _btnBrowse.FlatStyle = FlatStyle.Flat;
            _btnBrowse.FlatAppearance.BorderColor = _borderCol;
            _btnBrowse.BackColor = _cardBg;
            _btnBrowse.ForeColor = _textPrimary;
            _btnBrowse.Cursor = Cursors.Hand;
            _btnBrowse.Click += delegate
            {
                using (FolderBrowserDialog fbd = new FolderBrowserDialog())
                {
                    fbd.Description = "MYTOON Studio суулгах хавтас сонгоно уу";
                    fbd.SelectedPath = _txtDir.Text;
                    if (fbd.ShowDialog(this) == DialogResult.OK && !string.IsNullOrEmpty(fbd.SelectedPath))
                    {
                        string chosen = fbd.SelectedPath;
                        if (!chosen.EndsWith("MYTOON-Studio", StringComparison.OrdinalIgnoreCase))
                            chosen = Path.Combine(chosen, "MYTOON-Studio");
                        _txtDir.Text = chosen;
                    }
                }
            };
            Controls.Add(_btnBrowse);

            // Components Card
            Panel card = new Panel();
            card.Bounds = new Rectangle(24, 158, 540, 162);
            card.BackColor = _cardBg;
            card.Paint += delegate(object s, PaintEventArgs pe)
            {
                using (Pen p = new Pen(_borderCol))
                    pe.Graphics.DrawRectangle(p, 0, 0, card.Width - 1, card.Height - 1);
            };
            Controls.Add(card);

            Label lblCompHeader = new Label();
            lblCompHeader.Text = "СУУХ БҮРЭЛДЭХҮҮНҮҮД";
            lblCompHeader.Font = new Font("Segoe UI Semibold", 8f, FontStyle.Bold);
            lblCompHeader.ForeColor = _textMuted;
            lblCompHeader.AutoSize = true;
            lblCompHeader.Location = new Point(14, 11);
            card.Controls.Add(lblCompHeader);

            _lblStatusCore = new Label();
            _lblStatusCore.AutoSize = true;
            _lblStatusCore.Location = new Point(14, 34);
            _lblStatusCore.ForeColor = _textPrimary;
            card.Controls.Add(_lblStatusCore);

            _lblStatusTools = new Label();
            _lblStatusTools.AutoSize = true;
            _lblStatusTools.Location = new Point(14, 58);
            _lblStatusTools.ForeColor = _textPrimary;
            card.Controls.Add(_lblStatusTools);

            string gpuTag = _hasNvidiaGpu ? " + NVIDIA CUDA GPU" : " (CPU горим)";
            _chkAi = new CheckBox();
            _chkAi.Text = "Whisper AI + Video OCR хадмал суулгах" + gpuTag;
            _chkAi.AutoSize = true;
            _chkAi.Location = new Point(14, 85);
            _chkAi.ForeColor = _textPrimary;
            _chkAi.Checked = !_cli.SkipAi;
            card.Controls.Add(_chkAi);

            _lblStatusAi = new Label();
            _lblStatusAi.AutoSize = true;
            _lblStatusAi.Location = new Point(32, 108);
            _lblStatusAi.Font = new Font("Segoe UI", 8.2f);
            _lblStatusAi.ForeColor = _textMuted;
            _lblStatusAi.Text = "Чимээгүй/хурдан суулгах бол чагтыг авч болно (Webtoon + шууд MP4/SRT хэвийн ажиллана).";
            card.Controls.Add(_lblStatusAi);

            _chkShortcut = new CheckBox();
            _chkShortcut.Text = "Desktop болон Start цэсэнд MYTOON Studio товчлол үүсгэх";
            _chkShortcut.AutoSize = true;
            _chkShortcut.Location = new Point(14, 132);
            _chkShortcut.Font = new Font("Segoe UI", 8.5f);
            _chkShortcut.ForeColor = _textMuted;
            _chkShortcut.Checked = !_cli.NoShortcut;
            card.Controls.Add(_chkShortcut);

            // Progress area
            _lblProgressText = new Label();
            _lblProgressText.Text = "Бэлэн байна. \"Суулгах\" товч дарж эхлүүлнэ үү.";
            _lblProgressText.Font = new Font("Segoe UI Semibold", 9f);
            _lblProgressText.ForeColor = _textPrimary;
            _lblProgressText.AutoEllipsis = true;
            _lblProgressText.Bounds = new Rectangle(24, 332, 472, 20);
            Controls.Add(_lblProgressText);

            _lblPercentText = new Label();
            _lblPercentText.Text = "0%";
            _lblPercentText.Font = new Font("Segoe UI Semibold", 9f);
            _lblPercentText.ForeColor = _accent;
            _lblPercentText.TextAlign = ContentAlignment.MiddleRight;
            _lblPercentText.Bounds = new Rectangle(500, 332, 64, 20);
            Controls.Add(_lblPercentText);

            _progressBar = new ModernProgressBar();
            _progressBar.Bounds = new Rectangle(24, 356, 540, 14);
            _progressBar.Value = 0;
            Controls.Add(_progressBar);

            // Log output box
            _txtLog = new TextBox();
            _txtLog.Bounds = new Rectangle(24, 380, 540, 96);
            _txtLog.Multiline = true;
            _txtLog.ReadOnly = true;
            _txtLog.ScrollBars = ScrollBars.Vertical;
            _txtLog.BackColor = Color.FromArgb(12, 14, 20);
            _txtLog.ForeColor = Color.FromArgb(170, 180, 195);
            _txtLog.BorderStyle = BorderStyle.FixedSingle;
            _txtLog.Font = new Font("Consolas", 8.2f);
            Controls.Add(_txtLog);

            // Bottom bar
            _chkAutoLaunch = new CheckBox();
            _chkAutoLaunch.Text = "Дууссаны дараа MYTOON Studio нээх";
            _chkAutoLaunch.AutoSize = true;
            _chkAutoLaunch.Location = new Point(24, 496);
            _chkAutoLaunch.ForeColor = _textMuted;
            _chkAutoLaunch.Checked = !_cli.NoLaunch;
            Controls.Add(_chkAutoLaunch);

            _btnCancel = new Button();
            _btnCancel.Text = "Хаах";
            _btnCancel.Bounds = new Rectangle(358, 488, 96, 34);
            _btnCancel.FlatStyle = FlatStyle.Flat;
            _btnCancel.FlatAppearance.BorderColor = _borderCol;
            _btnCancel.BackColor = _cardBg;
            _btnCancel.ForeColor = _textPrimary;
            _btnCancel.Cursor = Cursors.Hand;
            _btnCancel.Click += OnCancelClick;
            Controls.Add(_btnCancel);

            _btnInstall = new Button();
            _btnInstall.Text = "Суулгах";
            _btnInstall.Bounds = new Rectangle(462, 488, 102, 34);
            _btnInstall.FlatStyle = FlatStyle.Flat;
            _btnInstall.FlatAppearance.BorderSize = 0;
            _btnInstall.BackColor = _accent;
            _btnInstall.ForeColor = Color.White;
            _btnInstall.Font = new Font("Segoe UI Semibold", 9.5f, FontStyle.Bold);
            _btnInstall.Cursor = Cursors.Hand;
            _btnInstall.Click += OnInstallClick;
            Controls.Add(_btnInstall);

            Shown += delegate
            {
                if (_cli.AutoStart) StartInstallAsync();
            };

            FormClosing += delegate
            {
                if (_isInstalling && _cts != null) _cts.Cancel();
            };
        }

        private Image LoadEmbeddedLogo()
        {
            try
            {
                Stream zipStream = Assembly.GetExecutingAssembly().GetManifestResourceStream(BuildConfig.PayloadResourceName);
                if (zipStream != null)
                {
                    using (zipStream)
                    using (ZipArchive archive = new ZipArchive(zipStream, ZipArchiveMode.Read))
                    {
                        foreach (ZipArchiveEntry entry in archive.Entries)
                        {
                            if (entry.Name.Equals("logo.png", StringComparison.OrdinalIgnoreCase))
                            {
                                using (Stream es = entry.Open())
                                using (MemoryStream ms = new MemoryStream())
                                {
                                    es.CopyTo(ms);
                                    ms.Position = 0;
                                    return Image.FromStream(ms);
                                }
                            }
                        }
                    }
                }
            }
            catch { }
            return null;
        }

        private static string StateFile(string dir, string name)
        {
            return Path.Combine(dir, ".installer-state", name);
        }

        private static bool IsCoreVenvReady(string dir)
        {
            if (string.IsNullOrEmpty(dir)) return false;
            return File.Exists(Path.Combine(dir, "venv", "Scripts", "pythonw.exe"))
                && File.Exists(StateFile(dir, "core-venv.ready"));
        }

        private static bool IsFfmpegReady(string dir)
        {
            if (string.IsNullOrEmpty(dir)) return false;
            return File.Exists(Path.Combine(dir, "tools", "ffmpeg.exe"))
                && File.Exists(Path.Combine(dir, "tools", "ffprobe.exe"));
        }

        private static bool IsYtdlpReady(string dir)
        {
            if (string.IsNullOrEmpty(dir)) return false;
            return File.Exists(Path.Combine(dir, "tools", "yt-dlp.exe"));
        }

        private static bool IsAiReady(string dir)
        {
            if (string.IsNullOrEmpty(dir)) return false;
            return IsCoreVenvReady(dir) && File.Exists(StateFile(dir, "ai-pkgs.ready"));
        }

        private void RefreshExistingStatus()
        {
            if (_isInstalling) return;
            string dir = (_txtDir.Text ?? "").Trim();
            bool hasVenv = IsCoreVenvReady(dir);
            bool hasFfmpeg = IsFfmpegReady(dir);
            bool hasYtdlp = IsYtdlpReady(dir);
            bool hasAi = IsAiReady(dir);

            _lblStatusCore.Text = hasVenv
                ? "• MYTOON Studio + Python 3.12 орчин — Бэлэн ✓ (зөвхөн програм шинэчилнэ)"
                : "• MYTOON Studio + Python 3.12 орчин (автоматаар татаж суулгана)";

            if (hasFfmpeg && hasYtdlp)
                _lblStatusTools.Text = "• FFmpeg + FFprobe + yt-dlp — Бэлэн ✓ (дахиж татахгүй)";
            else if (hasFfmpeg)
                _lblStatusTools.Text = "• FFmpeg бэлэн ✓, yt-dlp (~22 MB татна)";
            else
                _lblStatusTools.Text = "• FFmpeg + FFprobe + yt-dlp (~136 MB — GitHub-аас татна)";

            if (hasAi)
            {
                _lblStatusAi.Text = "Whisper AI + Video OCR багцууд суусан байна ✓ (дахиж татахгүй).";
                _lblStatusAi.ForeColor = _successCol;
            }
            else
            {
                _lblStatusAi.Text = _hasNvidiaGpu
                    ? "NVIDIA GPU илэрлээ — CUDA хурдасгагчтай Whisper AI + OCR сууна."
                    : "Хурдан суулгах бол чагтыг авч болно (Webtoon + шууд MP4/SRT хэвийн ажиллана).";
                _lblStatusAi.ForeColor = _textMuted;
            }

            _btnInstall.Text = hasVenv ? "Шинэчлэх" : "Суулгах";
        }

        private void AppendLog(string message)
        {
            string line = "[" + DateTime.Now.ToString("HH:mm:ss") + "] " + message;
            if (!string.IsNullOrEmpty(_logFilePath))
            {
                try { File.AppendAllText(_logFilePath, line + Environment.NewLine, Encoding.UTF8); } catch { }
            }
            AppendLogUi(line);
        }

        private void AppendLogUi(string line)
        {
            if (IsDisposed) return;
            if (InvokeRequired)
            {
                try { BeginInvoke(new Action<string>(AppendLogUi), line); } catch { }
                return;
            }
            _txtLog.AppendText(line + Environment.NewLine);
        }

        private void SetProgress(double percent, string text)
        {
            if (IsDisposed) return;
            if (InvokeRequired)
            {
                try { BeginInvoke(new Action<double, string>(SetProgress), percent, text); } catch { }
                return;
            }
            double clamped = Math.Max(0.0, Math.Min(100.0, percent));
            _progressBar.Value = clamped;
            _lblPercentText.Text = ((int)Math.Round(clamped)) + "%";
            if (!string.IsNullOrEmpty(text)) _lblProgressText.Text = text;
        }

        private void OnCancelClick(object sender, EventArgs e)
        {
            if (_isInstalling)
            {
                if (_cts != null)
                {
                    _btnCancel.Enabled = false;
                    AppendLog("Цуцалж байна...");
                    _cts.Cancel();
                }
            }
            else
            {
                Close();
            }
        }

        private void OnInstallClick(object sender, EventArgs e)
        {
            if (_installSucceeded)
            {
                LaunchInstalledApp(_txtDir.Text.Trim());
                Close();
                return;
            }
            StartInstallAsync();
        }

        private async void StartInstallAsync()
        {
            if (_isInstalling) return;
            string installDir = (_txtDir.Text ?? "").Trim();
            if (string.IsNullOrEmpty(installDir))
            {
                MessageBox.Show(this, "Суулгах хавтасны зам хоосон байна.", "Алдаа", MessageBoxButtons.OK, MessageBoxIcon.Warning);
                return;
            }

            bool installAi = _chkAi.Checked;
            bool createShortcuts = _chkShortcut.Checked;
            bool autoLaunch = _chkAutoLaunch.Checked;

            _isInstalling = true;
            _installSucceeded = false;
            _cts = new CancellationTokenSource();

            _txtDir.Enabled = false;
            _btnBrowse.Enabled = false;
            _chkAi.Enabled = false;
            _chkShortcut.Enabled = false;
            _btnInstall.Enabled = false;
            _btnCancel.Text = "Болих";
            _lblProgressText.ForeColor = _textPrimary;
            _txtLog.Clear();

            try
            {
                Directory.CreateDirectory(installDir);
                _logFilePath = Path.Combine(installDir, "install.log");
                try { File.WriteAllText(_logFilePath, "=== MYTOON Studio Setup v" + BuildConfig.AppVersion + " ===" + Environment.NewLine, Encoding.UTF8); } catch { }

                await Task.Run(delegate
                {
                    RunInstallPipeline(installDir, installAi, createShortcuts, _cts.Token);
                }, _cts.Token);

                _installSucceeded = true;
                ExitCode = 0;
                SetProgress(100, "MYTOON Studio амжилттай суулаа!");
                _lblProgressText.ForeColor = _successCol;
                AppendLog("Бүх алхам амжилттай дууслаа.");

                _btnInstall.Text = "Studio нээх";
                _btnInstall.Enabled = true;
                _btnCancel.Text = "Хаах";
                _btnCancel.Enabled = true;

                if (autoLaunch)
                {
                    AppendLog("MYTOON Studio нээж байна...");
                    LaunchInstalledApp(installDir);
                }

                if (_cli.AutoStart) Close();
            }
            catch (OperationCanceledException)
            {
                ExitCode = 2;
                SetProgress(0, "Суулгалт цуцлагдлаа.");
                _lblProgressText.ForeColor = _textMuted;
                AppendLog("Хэрэглэгч суулгалтыг цуцаллаа.");
                RestoreIdleUi();
                if (_cli.AutoStart) Close();
            }
            catch (Exception ex)
            {
                ExitCode = 1;
                SetProgress(_progressBar.Value, "Алдаа гарлаа: " + ex.Message);
                _lblProgressText.ForeColor = _errorCol;
                AppendLog("АЛДАА: " + ex.ToString());
                RestoreIdleUi();
                if (!_cli.AutoStart)
                {
                    MessageBox.Show(
                        this,
                        "Суулгах явцад алдаа гарлаа:\r\n\r\n" + ex.Message + "\r\n\r\nИнтернэт холболтоо шалгаад дахин \"Суулгах\" дарна уу (суусан хэсгүүд хадгалагдана).",
                        "MYTOON Studio Суулгагч",
                        MessageBoxButtons.OK,
                        MessageBoxIcon.Error
                    );
                }
                else
                {
                    Close();
                }
            }
            finally
            {
                _isInstalling = false;
                if (_cts != null)
                {
                    _cts.Dispose();
                    _cts = null;
                }
            }
        }

        private void RestoreIdleUi()
        {
            _txtDir.Enabled = true;
            _btnBrowse.Enabled = true;
            _chkAi.Enabled = true;
            _chkShortcut.Enabled = true;
            _btnInstall.Enabled = true;
            _btnCancel.Text = "Хаах";
            _btnCancel.Enabled = true;
            RefreshExistingStatus();
        }

        private void RunInstallPipeline(string installDir, bool installAi, bool createShortcuts, CancellationToken token)
        {
            string stateDir = Path.Combine(installDir, ".installer-state");
            string toolsDir = Path.Combine(installDir, "tools");
            string venvDir = Path.Combine(installDir, "venv");
            string uvPyDir = Path.Combine(installDir, "uv-python");
            string tempDir = Path.Combine(Path.GetTempPath(), "mytoon-setup-cache");

            Directory.CreateDirectory(installDir);
            Directory.CreateDirectory(stateDir);
            Directory.CreateDirectory(toolsDir);
            Directory.CreateDirectory(uvPyDir);
            Directory.CreateDirectory(tempDir);

            // STEP 1: Extract embedded MYTOON Studio app files (~190 KB, always updated)
            SetProgress(3, "MYTOON Studio програмын файлуудыг суулгаж байна...");
            AppendLog("1/5 · MYTOON Studio v" + BuildConfig.AppVersion + " эх файлуудыг суулгаж байна...");
            ExtractEmbeddedPayload(installDir, token);
            AppendLog("Програмын файлууд болон Chrome Extension бэлэн боллоо.");
            SetProgress(8, "Python орчин шалгаж байна...");
            token.ThrowIfCancellationRequested();

            string uvExe = Path.Combine(toolsDir, "uv.exe");
            string pyExe = Path.Combine(venvDir, "Scripts", "python.exe");

            Dictionary<string, string> uvEnv = new Dictionary<string, string>();
            uvEnv["UV_PYTHON_INSTALL_DIR"] = uvPyDir;
            uvEnv["UV_CACHE_DIR"] = Path.Combine(tempDir, "uv-cache");

            // STEP 2: Ensure uv + standalone Python 3.12 + core packages
            bool needVenv = !IsCoreVenvReady(installDir);
            bool needAi = installAi && !IsAiReady(installDir);

            if (needVenv || needAi)
            {
                if (!File.Exists(uvExe))
                {
                    AppendLog("2/5 · Хурдан суулгагч (uv ~15 MB) татаж байна...");
                    string uvZip = Path.Combine(tempDir, "uv-win64.zip");
                    DownloadWithRetry(
                        new string[] { BuildConfig.UvZipUrl },
                        uvZip,
                        "Python суулгагч (uv) татаж байна",
                        8, 16, 3 * 1024 * 1024, token
                    );
                    using (ZipArchive archive = ZipFile.OpenRead(uvZip))
                    {
                        foreach (ZipArchiveEntry entry in archive.Entries)
                        {
                            if (string.Equals(Path.GetFileName(entry.FullName), "uv.exe", StringComparison.OrdinalIgnoreCase))
                            {
                                entry.ExtractToFile(uvExe, true);
                                break;
                            }
                        }
                    }
                    try { File.Delete(uvZip); } catch { }
                    if (!File.Exists(uvExe)) throw new Exception("uv.exe олдсонгүй.");
                }
            }
            token.ThrowIfCancellationRequested();

            if (needVenv)
            {
                if (!File.Exists(pyExe))
                {
                    SetProgress(18, "Бие даасан Python 3.12 татаж үүсгэж байна...");
                    AppendLog("2/5 · Бие даасан Python 3.12 орчин үүсгэж байна (гараар Python суулгах шаардлагагүй)...");
                    RunProcess(uvExe, "venv --managed-python --python 3.12 \"" + venvDir + "\"", installDir, uvEnv, delegate(string line)
                    {
                        if (line.Contains("Downloading") || line.Contains("Using") || line.Contains("Creating"))
                            AppendLog("  " + TrimLine(line, 92));
                    }, token);
                }

                SetProgress(24, "Үндсэн сангууд суулгаж байна (CustomTkinter, HTTPX, Playwright, yt-dlp)...");
                AppendLog("2/5 · Үндсэн сангуудыг суулгаж байна...");
                string reqCore = Path.Combine(installDir, "requirements_core.txt");
                RunProcess(uvExe, "pip install --python \"" + pyExe + "\" -r \"" + reqCore + "\"", installDir, uvEnv, delegate(string line)
                {
                    if (line.Contains("Resolved") || line.Contains("Installed") || line.Contains("Downloaded"))
                        AppendLog("  " + TrimLine(line, 92));
                }, token);

                File.WriteAllText(StateFile(installDir, "core-venv.ready"), DateTime.UtcNow.ToString("o"), Encoding.UTF8);
                AppendLog("Python 3.12 болон үндсэн сангууд бэлэн боллоо.");
            }
            else
            {
                AppendLog("2/5 · Python 3.12 болон үндсэн сангууд бэлэн байна — алгаслаа.");
            }
            SetProgress(installAi ? 38 : 48, "FFmpeg шалгаж байна...");
            token.ThrowIfCancellationRequested();

            // STEP 3: Optional AI (Whisper + OCR + auto CUDA if NVIDIA GPU present)
            if (needAi)
            {
                string reqAi = Path.Combine(installDir, "requirements_ai.txt");
                SetProgress(42, "Whisper AI + Video OCR сангууд суулгаж байна...");
                AppendLog("3/5 · Whisper AI + Video OCR сангуудыг суулгаж байна...");
                RunProcess(uvExe, "pip install --python \"" + pyExe + "\" -r \"" + reqAi + "\"", installDir, uvEnv, delegate(string line)
                {
                    if (line.Contains("Resolved") || line.Contains("Installed") || line.Contains("Downloaded"))
                        AppendLog("  " + TrimLine(line, 92));
                }, token);

                if (_hasNvidiaGpu)
                {
                    SetProgress(54, "NVIDIA GPU илэрлээ — CUDA хурдасгагч суулгаж байна...");
                    AppendLog("3/5 · NVIDIA GPU илэрсэн тул CUDA сангууд (cuBLAS/cuDNN) суулгаж байна...");
                    try
                    {
                        RunProcess(uvExe, "pip install --python \"" + pyExe + "\" nvidia-cublas-cu12 nvidia-cudnn-cu12", installDir, uvEnv, delegate(string line)
                        {
                            if (line.Contains("Installed") || line.Contains("Downloaded"))
                                AppendLog("  " + TrimLine(line, 92));
                        }, token);
                    }
                    catch (Exception cudaEx)
                    {
                        AppendLog("Анхааруулга (CUDA алгасаад CPU горимоор үргэлжилнэ): " + TrimLine(cudaEx.Message, 110));
                    }
                }

                File.WriteAllText(StateFile(installDir, "ai-pkgs.ready"), DateTime.UtcNow.ToString("o"), Encoding.UTF8);
                AppendLog("Whisper AI + Video OCR бэлэн боллоо.");
            }
            else if (installAi)
            {
                AppendLog("3/5 · Whisper AI + Video OCR аль хэдийн бэлэн байна — алгаслаа.");
            }
            else
            {
                AppendLog("3/5 · Whisper AI + OCR алгаслаа.");
            }
            SetProgress(64, "FFmpeg шалгаж байна...");
            token.ThrowIfCancellationRequested();

            // STEP 4: FFmpeg + FFprobe
            if (!IsFfmpegReady(installDir))
            {
                AppendLog("4/5 · FFmpeg + FFprobe татаж байна (GitHub CDN)...");
                string ffZip = Path.Combine(tempDir, "ffmpeg-essentials.zip");
                DownloadWithRetry(
                    BuildConfig.FfmpegZipUrls,
                    ffZip,
                    "FFmpeg + FFprobe татаж байна",
                    64, 84, 20 * 1024 * 1024, token
                );
                SetProgress(86, "FFmpeg + FFprobe задалж байна...");
                ExtractFfmpegBinaries(ffZip, toolsDir, token);
                try { File.Delete(ffZip); } catch { }
                AppendLog("FFmpeg + FFprobe суулаа.");
            }
            else
            {
                AppendLog("4/5 · FFmpeg + FFprobe аль хэдийн бэлэн байна — алгаслаа.");
            }
            SetProgress(88, "yt-dlp шалгаж байна...");
            token.ThrowIfCancellationRequested();

            // STEP 5: yt-dlp.exe (latest release)
            if (!IsYtdlpReady(installDir))
            {
                AppendLog("5/5 · yt-dlp сүүлийн хувилбар татаж байна...");
                string ytdlpDest = Path.Combine(toolsDir, "yt-dlp.exe");
                DownloadWithRetry(
                    new string[] { BuildConfig.YtdlpUrl },
                    ytdlpDest,
                    "yt-dlp татаж байна",
                    88, 95, 5 * 1024 * 1024, token
                );
                AppendLog("yt-dlp суулаа.");
            }
            else
            {
                AppendLog("5/5 · yt-dlp аль хэдийн бэлэн байна — алгаслаа.");
            }

            // STEP 6: Launchers, Shortcuts & Uninstall registration
            SetProgress(97, "Товчлол болон бүртгэл үүсгэж байна...");
            WriteHelperScripts(installDir);
            if (createShortcuts)
            {
                CreateShortcuts(installDir);
                RegisterPerUserUninstall(installDir);
                AppendLog("Desktop болон Start цэсний товчлол үүслээ.");
            }
        }

        private void DownloadWithRetry(string[] urls, string destPath, string label, double pStart, double pEnd, long minBytes, CancellationToken token)
        {
            Exception lastErr = null;
            for (int uIdx = 0; uIdx < urls.Length; uIdx++)
            {
                string url = urls[uIdx];
                for (int attempt = 1; attempt <= 3; attempt++)
                {
                    token.ThrowIfCancellationRequested();
                    string partPath = destPath + ".part";
                    try
                    {
                        if (attempt > 1)
                        {
                            AppendLog(string.Format("Дахин оролдож байна ({0}/3)...", attempt));
                            Thread.Sleep(1500 * attempt);
                        }

                        HttpWebRequest req = (HttpWebRequest)WebRequest.Create(url);
                        req.UserAgent = "MYTOON-Setup/" + BuildConfig.AppVersion;
                        req.AllowAutoRedirect = true;
                        req.Timeout = 30000;
                        req.ReadWriteTimeout = 30000;

                        using (HttpWebResponse resp = (HttpWebResponse)req.GetResponse())
                        using (Stream netStream = resp.GetResponseStream())
                        using (FileStream fs = new FileStream(partPath, FileMode.Create, FileAccess.Write, FileShare.None, 65536))
                        {
                            long totalBytes = resp.ContentLength;
                            byte[] buffer = new byte[65536];
                            long downloaded = 0;
                            Stopwatch sw = Stopwatch.StartNew();
                            long lastUiMs = 0;

                            int read;
                            while ((read = netStream.Read(buffer, 0, buffer.Length)) > 0)
                            {
                                token.ThrowIfCancellationRequested();
                                fs.Write(buffer, 0, read);
                                downloaded += read;

                                long nowMs = sw.ElapsedMilliseconds;
                                if (nowMs - lastUiMs >= 140)
                                {
                                    lastUiMs = nowMs;
                                    double mbDone = downloaded / (1024.0 * 1024.0);
                                    double speed = nowMs > 250 ? mbDone / (nowMs / 1000.0) : 0;
                                    if (totalBytes > 0)
                                    {
                                        double frac = (double)downloaded / totalBytes;
                                        double mbTotal = totalBytes / (1024.0 * 1024.0);
                                        double curP = pStart + (pEnd - pStart) * Math.Min(1.0, frac);
                                        SetProgress(curP, string.Format("{0}... {1:F1} / {2:F1} MB ({3:F1} MB/s)", label, mbDone, mbTotal, speed));
                                    }
                                    else
                                    {
                                        SetProgress((pStart + pEnd) * 0.5, string.Format("{0}... {1:F1} MB ({2:F1} MB/s)", label, mbDone, speed));
                                    }
                                }
                            }
                            fs.Flush();
                        }

                        FileInfo fi = new FileInfo(partPath);
                        if (!fi.Exists || fi.Length < minBytes)
                            throw new IOException("Татсан файл дутуу байна (" + (fi.Exists ? fi.Length.ToString() : "0") + " байт).");

                        if (File.Exists(destPath)) File.Delete(destPath);
                        File.Move(partPath, destPath);
                        return;
                    }
                    catch (OperationCanceledException)
                    {
                        try { if (File.Exists(partPath)) File.Delete(partPath); } catch { }
                        throw;
                    }
                    catch (Exception ex)
                    {
                        lastErr = ex;
                        try { if (File.Exists(partPath)) File.Delete(partPath); } catch { }
                        AppendLog("Таталтын анхааруулга: " + ex.Message);
                    }
                }
            }
            throw new Exception(label + " амжилтгүй боллоо: " + (lastErr != null ? lastErr.Message : "Unknown error"));
        }

        private void ExtractEmbeddedPayload(string installDir, CancellationToken token)
        {
            Stream resStream = Assembly.GetExecutingAssembly().GetManifestResourceStream(BuildConfig.PayloadResourceName);
            if (resStream == null)
                throw new Exception("Дотоод програмын багц олдсонгүй (" + BuildConfig.PayloadResourceName + ").");

            string fullRoot = Path.GetFullPath(installDir);
            if (!fullRoot.EndsWith(Path.DirectorySeparatorChar.ToString())) fullRoot += Path.DirectorySeparatorChar;

            using (resStream)
            using (ZipArchive archive = new ZipArchive(resStream, ZipArchiveMode.Read))
            {
                foreach (ZipArchiveEntry entry in archive.Entries)
                {
                    token.ThrowIfCancellationRequested();
                    if (string.IsNullOrEmpty(entry.Name)) continue;
                    string norm = entry.FullName.Replace('/', '\\');
                    string targetPath = Path.GetFullPath(Path.Combine(installDir, norm));
                    if (!targetPath.StartsWith(fullRoot, StringComparison.OrdinalIgnoreCase)) continue;
                    Directory.CreateDirectory(Path.GetDirectoryName(targetPath));
                    entry.ExtractToFile(targetPath, true);
                }
            }
        }

        private void ExtractFfmpegBinaries(string zipPath, string toolsDir, CancellationToken token)
        {
            bool foundFfmpeg = false;
            bool foundFfprobe = false;
            using (ZipArchive archive = ZipFile.OpenRead(zipPath))
            {
                foreach (ZipArchiveEntry entry in archive.Entries)
                {
                    token.ThrowIfCancellationRequested();
                    string name = Path.GetFileName(entry.FullName);
                    if (string.Equals(name, "ffmpeg.exe", StringComparison.OrdinalIgnoreCase))
                    {
                        entry.ExtractToFile(Path.Combine(toolsDir, "ffmpeg.exe"), true);
                        foundFfmpeg = true;
                    }
                    else if (string.Equals(name, "ffprobe.exe", StringComparison.OrdinalIgnoreCase))
                    {
                        entry.ExtractToFile(Path.Combine(toolsDir, "ffprobe.exe"), true);
                        foundFfprobe = true;
                    }
                }
            }
            if (!foundFfmpeg || !foundFfprobe)
                throw new Exception("FFmpeg архив дотор ffmpeg.exe эсвэл ffprobe.exe олдсонгүй.");
        }

        private static string TrimLine(string s, int max)
        {
            string t = (s ?? "").Trim();
            return t.Length <= max ? t : t.Substring(0, max) + "...";
        }

        private void RunProcess(string fileName, string arguments, string workDir, Dictionary<string, string> envOverrides, Action<string> onLine, CancellationToken token)
        {
            ProcessStartInfo psi = new ProcessStartInfo();
            psi.FileName = fileName;
            psi.Arguments = arguments;
            psi.WorkingDirectory = workDir;
            psi.UseShellExecute = false;
            psi.CreateNoWindow = true;
            psi.RedirectStandardOutput = true;
            psi.RedirectStandardError = true;
            psi.StandardOutputEncoding = Encoding.UTF8;
            psi.StandardErrorEncoding = Encoding.UTF8;

            if (envOverrides != null)
            {
                foreach (KeyValuePair<string, string> kv in envOverrides)
                {
                    if (string.IsNullOrEmpty(kv.Value))
                    {
                        if (psi.EnvironmentVariables.ContainsKey(kv.Key)) psi.EnvironmentVariables.Remove(kv.Key);
                    }
                    else
                    {
                        psi.EnvironmentVariables[kv.Key] = kv.Value;
                    }
                }
            }

            StringBuilder stderrTail = new StringBuilder();
            using (Process proc = new Process())
            {
                proc.StartInfo = psi;
                proc.OutputDataReceived += delegate(object s, DataReceivedEventArgs e)
                {
                    if (!string.IsNullOrEmpty(e.Data) && onLine != null) onLine(e.Data);
                };
                proc.ErrorDataReceived += delegate(object s, DataReceivedEventArgs e)
                {
                    if (!string.IsNullOrEmpty(e.Data))
                    {
                        lock (stderrTail)
                        {
                            if (stderrTail.Length > 4000) stderrTail.Remove(0, 2000);
                            stderrTail.AppendLine(e.Data);
                        }
                        if (onLine != null) onLine(e.Data);
                    }
                };

                proc.Start();
                proc.BeginOutputReadLine();
                proc.BeginErrorReadLine();

                while (!proc.WaitForExit(200))
                {
                    if (token.IsCancellationRequested)
                    {
                        try { proc.Kill(); } catch { }
                        token.ThrowIfCancellationRequested();
                    }
                }
                proc.WaitForExit();

                if (proc.ExitCode != 0)
                    throw new Exception(Path.GetFileName(fileName) + " алдаатай дууслаа (код " + proc.ExitCode + "): " + stderrTail.ToString().Trim());
            }
        }

        private static void WriteHelperScripts(string installDir)
        {
            string runCmd = Path.Combine(installDir, "MYTOON-Studio.cmd");
            string runContent =
                "@echo off\r\n" +
                "cd /d \"%~dp0\"\r\n" +
                "if exist \"%~dp0MYTOON-Studio.exe\" (\r\n" +
                "    start \"\" \"%~dp0MYTOON-Studio.exe\" %*\r\n" +
                ") else (\r\n" +
                "    start \"\" \"%~dp0venv\\Scripts\\pythonw.exe\" \"%~dp0mytoon_studio.py\" %*\r\n" +
                ")\r\n" +
                "exit /b 0\r\n";
            try { File.WriteAllText(runCmd, runContent, new UTF8Encoding(false)); } catch { }

            string unCmd = Path.Combine(installDir, "Uninstall-MYTOON-Studio.cmd");
            string escapedPs = installDir.Replace("'", "''");
            string unContent =
                "@echo off\r\n" +
                "chcp 65001 > nul\r\n" +
                "echo MYTOON Studio устгаж байна...\r\n" +
                "del /F /Q \"%USERPROFILE%\\Desktop\\MYTOON Studio.lnk\" >nul 2>&1\r\n" +
                "rmdir /S /Q \"%APPDATA%\\Microsoft\\Windows\\Start Menu\\Programs\\MYTOON Studio\" >nul 2>&1\r\n" +
                "reg delete \"HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\MYTOON-Studio\" /f >nul 2>&1\r\n" +
                "cd /d \"%TEMP%\"\r\n" +
                "powershell -NoProfile -WindowStyle Hidden -Command \"Start-Sleep -Seconds 2; Remove-Item -LiteralPath '" + escapedPs + "' -Recurse -Force -ErrorAction SilentlyContinue\"\r\n" +
                "exit /b 0\r\n";
            try { File.WriteAllText(unCmd, unContent, new UTF8Encoding(false)); } catch { }
        }

        [ComImport]
        [Guid("00021401-0000-0000-C000-000000000046")]
        private class ShellLinkCoClass { }

        [ComImport]
        [InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
        [Guid("000214F9-0000-0000-C000-000000000046")]
        private interface IShellLinkW
        {
            void GetPath([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder pszFile, int cchMaxPath, IntPtr pfd, uint fFlags);
            void GetIDList(out IntPtr ppidl);
            void SetIDList(IntPtr pidl);
            void GetDescription([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder pszName, int cchMaxName);
            void SetDescription([MarshalAs(UnmanagedType.LPWStr)] string pszName);
            void GetWorkingDirectory([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder pszDir, int cchMaxPath);
            void SetWorkingDirectory([MarshalAs(UnmanagedType.LPWStr)] string pszDir);
            void GetArguments([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder pszArgs, int cchMaxPath);
            void SetArguments([MarshalAs(UnmanagedType.LPWStr)] string pszArgs);
            void GetHotkey(out short pwHotkey);
            void SetHotkey(short wHotkey);
            void GetShowCmd(out int piShowCmd);
            void SetShowCmd(int iShowCmd);
            void GetIconLocation([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder pszIconPath, int cchIconPath, out int piIcon);
            void SetIconLocation([MarshalAs(UnmanagedType.LPWStr)] string pszIconPath, int iIcon);
            void SetRelativePath([MarshalAs(UnmanagedType.LPWStr)] string pszPathRel, uint dwReserved);
            void Resolve(IntPtr hwnd, uint fFlags);
            void SetPath([MarshalAs(UnmanagedType.LPWStr)] string pszFile);
        }

        [ComImport]
        [InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
        [Guid("0000010b-0000-0000-C000-000000000046")]
        private interface IPersistFile
        {
            void GetClassID(out Guid pClassID);
            [PreserveSig] int IsDirty();
            void Load([MarshalAs(UnmanagedType.LPWStr)] string pszFileName, uint dwMode);
            void Save([MarshalAs(UnmanagedType.LPWStr)] string pszFileName, [MarshalAs(UnmanagedType.Bool)] bool fRemember);
            void SaveCompleted([MarshalAs(UnmanagedType.LPWStr)] string pszFileName);
            void GetCurFile([MarshalAs(UnmanagedType.LPWStr)] out string ppszFileName);
        }

        [StructLayout(LayoutKind.Sequential, Pack = 4)]
        private struct PROPERTYKEY
        {
            public Guid fmtid;
            public uint pid;
        }

        [StructLayout(LayoutKind.Explicit)]
        private struct PROPVARIANT
        {
            [FieldOffset(0)] public ushort vt;
            [FieldOffset(8)] public IntPtr pwszVal;
            [FieldOffset(16)] public ulong pad;
        }

        [ComImport]
        [InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
        [Guid("886D8EEB-8CF2-4446-8D02-CDBA1DBDCF99")]
        private interface IPropertyStore
        {
            void GetCount(out uint cProps);
            void GetAt(uint iProp, out PROPERTYKEY pkey);
            void GetValue(ref PROPERTYKEY key, out PROPVARIANT pv);
            void SetValue(ref PROPERTYKEY key, ref PROPVARIANT pv);
            void Commit();
        }

        private static void CreateShortcuts(string installDir)
        {
            string launcherExe = Path.Combine(installDir, "MYTOON-Studio.exe");
            string pywExe = Path.Combine(installDir, "venv", "Scripts", "pythonw.exe");
            string entryPy = "\"" + Path.Combine(installDir, "mytoon_studio.py") + "\"";
            string iconPath = Path.Combine(installDir, "logo.ico");

            bool useLauncher = File.Exists(launcherExe);
            string targetExe = useLauncher ? launcherExe : pywExe;
            string targetArgs = useLauncher ? "" : entryPy;
            string targetIcon = useLauncher ? launcherExe : iconPath;

            string desktopLnk = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.DesktopDirectory), "MYTOON Studio.lnk");
            string startMenuDir = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.Programs), "MYTOON Studio");
            Directory.CreateDirectory(startMenuDir);
            string startMenuLnk = Path.Combine(startMenuDir, "MYTOON Studio.lnk");

            CreateWindowsShortcut(desktopLnk, targetExe, targetArgs, installDir, targetIcon, "MYTOON Studio — Webtoon & Video/SRT Downloader");
            CreateWindowsShortcut(startMenuLnk, targetExe, targetArgs, installDir, targetIcon, "MYTOON Studio — Webtoon & Video/SRT Downloader");
        }

        private static void CreateWindowsShortcut(string shortcutPath, string targetPath, string arguments, string workingDir, string iconPath, string description)
        {
            // Create shortcut via native COM IShellLinkW + IPropertyStore so AppUserModelID matches the running window!
            try
            {
                IShellLinkW link = (IShellLinkW)new ShellLinkCoClass();
                try
                {
                    link.SetPath(targetPath);
                    if (!string.IsNullOrEmpty(arguments))
                        link.SetArguments(arguments);
                    link.SetWorkingDirectory(workingDir);
                    link.SetDescription(description);
                    if (File.Exists(iconPath))
                        link.SetIconLocation(iconPath, 0);

                    IPropertyStore propStore = (IPropertyStore)link;
                    PROPERTYKEY pkeyAumid = new PROPERTYKEY
                    {
                        fmtid = new Guid("9F4C2855-9F79-4B39-A8D0-E1D42DE1D5F3"),
                        pid = 5
                    };
                    IntPtr ptrVal = Marshal.StringToCoTaskMemUni("MYTOON.Studio.App");
                    try
                    {
                        PROPVARIANT pv = new PROPVARIANT { vt = 31, pwszVal = ptrVal };
                        propStore.SetValue(ref pkeyAumid, ref pv);
                        propStore.Commit();
                    }
                    finally
                    {
                        Marshal.FreeCoTaskMem(ptrVal);
                    }

                    IPersistFile pf = (IPersistFile)link;
                    pf.Save(shortcutPath, true);
                    return;
                }
                finally
                {
                    Marshal.FinalReleaseComObject(link);
                }
            }
            catch { }

            // Fallback to WScript.Shell
            Type shellType = Type.GetTypeFromProgID("WScript.Shell");
            if (shellType == null) return;
            object shell = Activator.CreateInstance(shellType);
            try
            {
                object shortcut = shellType.InvokeMember("CreateShortcut", BindingFlags.InvokeMethod, null, shell, new object[] { shortcutPath });
                Type scType = shortcut.GetType();
                scType.InvokeMember("TargetPath", BindingFlags.SetProperty, null, shortcut, new object[] { targetPath });
                scType.InvokeMember("Arguments", BindingFlags.SetProperty, null, shortcut, new object[] { arguments });
                scType.InvokeMember("WorkingDirectory", BindingFlags.SetProperty, null, shortcut, new object[] { workingDir });
                scType.InvokeMember("Description", BindingFlags.SetProperty, null, shortcut, new object[] { description });
                if (File.Exists(iconPath))
                    scType.InvokeMember("IconLocation", BindingFlags.SetProperty, null, shortcut, new object[] { iconPath + ",0" });
                scType.InvokeMember("Save", BindingFlags.InvokeMethod, null, shortcut, null);
                Marshal.FinalReleaseComObject(shortcut);
            }
            finally
            {
                Marshal.FinalReleaseComObject(shell);
            }
        }

        private static void RegisterPerUserUninstall(string installDir)
        {
            try
            {
                using (RegistryKey key = Registry.CurrentUser.CreateSubKey(@"Software\Microsoft\Windows\CurrentVersion\Uninstall\MYTOON-Studio"))
                {
                    if (key == null) return;
                    string launcherExe = Path.Combine(installDir, "MYTOON-Studio.exe");
                    key.SetValue("DisplayName", "MYTOON Studio");
                    key.SetValue("DisplayVersion", BuildConfig.AppVersion);
                    key.SetValue("Publisher", "MYTOON");
                    key.SetValue("InstallLocation", installDir);
                    key.SetValue("DisplayIcon", File.Exists(launcherExe) ? (launcherExe + ",0") : Path.Combine(installDir, "logo.ico"));
                    key.SetValue("UninstallString", "\"" + Path.Combine(installDir, "Uninstall-MYTOON-Studio.cmd") + "\"");
                    key.SetValue("NoModify", 1, RegistryValueKind.DWord);
                    key.SetValue("NoRepair", 1, RegistryValueKind.DWord);
                }
            }
            catch { }
        }

        private static void LaunchInstalledApp(string installDir)
        {
            try
            {
                string launcherExe = Path.Combine(installDir, "MYTOON-Studio.exe");
                if (File.Exists(launcherExe))
                {
                    ProcessStartInfo psi = new ProcessStartInfo(launcherExe);
                    psi.WorkingDirectory = installDir;
                    psi.UseShellExecute = false;
                    Process.Start(psi);
                    return;
                }
                string pyw = Path.Combine(installDir, "venv", "Scripts", "pythonw.exe");
                string entry = Path.Combine(installDir, "mytoon_studio.py");
                if (File.Exists(pyw) && File.Exists(entry))
                {
                    ProcessStartInfo psi = new ProcessStartInfo(pyw, "\"" + entry + "\"");
                    psi.WorkingDirectory = installDir;
                    psi.UseShellExecute = false;
                    Process.Start(psi);
                }
            }
            catch { }
        }
    }

    static class Program
    {
        [STAThread]
        static int Main(string[] args)
        {
            try
            {
                ServicePointManager.SecurityProtocol = (SecurityProtocolType)3072 | (SecurityProtocolType)12288;
            }
            catch
            {
                ServicePointManager.SecurityProtocol = (SecurityProtocolType)3072;
            }
            ServicePointManager.DefaultConnectionLimit = 8;

            CliOptions cli = ParseArgs(args);

            Application.EnableVisualStyles();
            Application.SetCompatibleTextRenderingDefault(false);
            using (InstallerForm form = new InstallerForm(cli))
            {
                Application.Run(form);
                return form.ExitCode;
            }
        }

        private static CliOptions ParseArgs(string[] args)
        {
            CliOptions opt = new CliOptions();
            if (args == null) return opt;
            for (int i = 0; i < args.Length; i++)
            {
                string a = args[i] ?? "";
                if (a.Equals("--auto", StringComparison.OrdinalIgnoreCase)) opt.AutoStart = true;
                else if (a.Equals("--no-ai", StringComparison.OrdinalIgnoreCase)) opt.SkipAi = true;
                else if (a.Equals("--no-launch", StringComparison.OrdinalIgnoreCase)) opt.NoLaunch = true;
                else if (a.Equals("--no-shortcut", StringComparison.OrdinalIgnoreCase)) opt.NoShortcut = true;
                else if (a.Equals("--dir", StringComparison.OrdinalIgnoreCase) && i + 1 < args.Length)
                {
                    opt.InstallDir = args[++i];
                }
            }
            return opt;
        }
    }
}
