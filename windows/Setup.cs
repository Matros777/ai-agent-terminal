using System;
using System.Diagnostics;
using System.IO;
using System.Reflection;
using System.Runtime.InteropServices;

[assembly: AssemblyTitle("AI Agent Terminal Windows Setup")]
[assembly: AssemblyDescription("One-click Windows installer for AI Agent Terminal (Docker)")]
[assembly: AssemblyCompany("Matros777 / AI Agent Terminal")]
[assembly: AssemblyProduct("AI Agent Terminal")]
[assembly: AssemblyCopyright("Copyright (c) 2026 Matros777")]
[assembly: AssemblyVersion("0.1.2.0")]
[assembly: AssemblyFileVersion("0.1.2.0")]
[assembly: AssemblyInformationalVersion("0.1.2")]
[assembly: ComVisible(false)]

namespace AiAgentTerminalSetup
{
    internal static class Program
    {
        private static string ExtractScript()
        {
            string tmp = Path.Combine(Path.GetTempPath(),
                "ai-agent-terminal-setup-" + Guid.NewGuid().ToString("N") + ".ps1");
            using (Stream s = Assembly.GetExecutingAssembly().GetManifestResourceStream("install.ps1"))
            {
                if (s == null) throw new Exception("Embedded install script not found");
                using (FileStream fs = File.Create(tmp))
                {
                    s.CopyTo(fs);
                }
            }
            return tmp;
        }

        private static int Main(string[] args)
        {
            string script = null;
            try
            {
                bool extractOnly = args.Length > 0 && args[0] == "--extract-only";
                bool noPause = args.Length > 0 && args[0] == "--no-pause";
                script = ExtractScript();

                if (extractOnly)
                {
                    if (args.Length > 1)
                    {
                        File.Copy(script, args[1], true);
                        Console.WriteLine("Script extracted to " + args[1]);
                        try { File.Delete(script); } catch { }
                        return 0;
                    }
                    Console.WriteLine(script);
                    return 0;
                }

                Console.Title = "AI Agent Terminal - Windows setup";
                Console.WriteLine("AI Agent Terminal - Windows setup");
                Console.WriteLine();

                ProcessStartInfo psi = new ProcessStartInfo();
                psi.FileName = "powershell.exe";
                psi.Arguments = "-NoProfile -ExecutionPolicy Bypass -File \"" + script + "\"";
                psi.UseShellExecute = false;
                psi.EnvironmentVariables["AAT_SETUP_EXE"] = "1";

                Process p = Process.Start(psi);
                p.WaitForExit();
                int code = p.ExitCode;

                Console.WriteLine();
                if (code == 0)
                    Console.WriteLine("Setup finished. Press Enter to close.");
                else
                    Console.WriteLine("Setup failed (exit code " + code + "). Press Enter to close.");
                if (!noPause)
                {
                    try { Console.ReadLine(); } catch { }
                }
                return code;
            }
            catch (Exception ex)
            {
                Console.WriteLine("ERROR: " + ex.Message);
                try { Console.ReadLine(); } catch { }
                return 1;
            }
            finally
            {
                if (script != null)
                {
                    try { if (File.Exists(script)) File.Delete(script); } catch { }
                }
            }
        }
    }
}
