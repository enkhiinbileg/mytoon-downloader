using System;
using System.Diagnostics;
using System.IO;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Text;
using System.Windows.Forms;

[assembly: AssemblyTitle("MYTOON Studio")]
[assembly: AssemblyDescription("MYTOON Studio — Webtoon & Video/SRT Downloader")]
[assembly: AssemblyProduct("MYTOON Studio")]
[assembly: AssemblyCompany("MYTOON")]
[assembly: AssemblyVersion("2.0.0.0")]
[assembly: AssemblyFileVersion("2.0.0.0")]

namespace MytoonLauncher
{
    static class Program
    {
        [DllImport("shell32.dll", CharSet = CharSet.Unicode)]
        private static extern int SetCurrentProcessExplicitAppUserModelID(string AppID);

        private static string QuoteArg(string arg)
        {
            if (string.IsNullOrEmpty(arg)) return "\"\"";
            if (arg.IndexOfAny(new char[] { ' ', '\t', '"' }) < 0) return arg;
            StringBuilder sb = new StringBuilder();
            sb.Append('"');
            int bs = 0;
            for (int i = 0; i < arg.Length; i++)
            {
                char c = arg[i];
                if (c == '\\')
                {
                    bs++;
                }
                else if (c == '"')
                {
                    sb.Append('\\', bs * 2 + 1);
                    sb.Append('"');
                    bs = 0;
                }
                else
                {
                    if (bs > 0) { sb.Append('\\', bs); bs = 0; }
                    sb.Append(c);
                }
            }
            if (bs > 0) sb.Append('\\', bs * 2);
            sb.Append('"');
            return sb.ToString();
        }

        [STAThread]
        static int Main(string[] args)
        {
            try { SetCurrentProcessExplicitAppUserModelID("MYTOON.Studio.App"); } catch { }

            string baseDir = AppDomain.CurrentDomain.BaseDirectory;
            string pyw = Path.Combine(baseDir, "venv", "Scripts", "pythonw.exe");
            string py = Path.Combine(baseDir, "venv", "Scripts", "python.exe");
            string entry = Path.Combine(baseDir, "mytoon_studio.py");

            string targetExe = File.Exists(pyw) ? pyw : (File.Exists(py) ? py : null);
            if (targetExe == null || !File.Exists(entry))
            {
                MessageBox.Show(
                    "MYTOON Studio суулгалтын файлууд дутуу байна.\n" +
                    "MYTOON-Studio-WebSetup.exe файлыг дахин ажиллуулж шинэчилнэ үү.",
                    "MYTOON Studio",
                    MessageBoxButtons.OK,
                    MessageBoxIcon.Error
                );
                return 1;
            }

            StringBuilder sb = new StringBuilder();
            sb.Append(QuoteArg(entry));
            if (args != null)
            {
                for (int i = 0; i < args.Length; i++)
                {
                    sb.Append(' ');
                    sb.Append(QuoteArg(args[i]));
                }
            }

            try
            {
                ProcessStartInfo psi = new ProcessStartInfo();
                psi.FileName = targetExe;
                psi.Arguments = sb.ToString();
                psi.WorkingDirectory = baseDir;
                psi.UseShellExecute = false;
                psi.CreateNoWindow = true;
                Process.Start(psi);
                return 0;
            }
            catch (Exception ex)
            {
                MessageBox.Show(
                    "MYTOON Studio нээхэд алдаа гарлаа:\n" + ex.Message,
                    "MYTOON Studio",
                    MessageBoxButtons.OK,
                    MessageBoxIcon.Error
                );
                return 1;
            }
        }
    }
}
