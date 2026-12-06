using System;
using System.Diagnostics;
using System.IO;
using System.ServiceProcess;
using System.Threading;

internal sealed class HardwareService : ServiceBase
{
    private readonly string kind;
    private readonly ManualResetEvent stopping = new ManualResetEvent(false);
    private readonly object processLock = new object();
    private Thread monitor;
    private Process child;

    private HardwareService(string kind)
    {
        this.kind = kind;
        ServiceName = kind == "scanner" ? "BeguniciScanner" : "BeguniciProgrammer";
        AutoLog = false;
        CanStop = true;
    }

    private static void Main(string[] args)
    {
        if (args.Length != 1 || (args[0] != "scanner" && args[0] != "programmer")) Environment.Exit(2);
        Run(new HardwareService(args[0]));
    }

    protected override void OnStart(string[] args)
    {
        monitor = new Thread(Monitor) { IsBackground = true };
        monitor.Start();
    }

    private void Monitor()
    {
        string root = AppDomain.CurrentDomain.BaseDirectory;
        string config = "\"" + Path.Combine(root, "private", "connection.json") + "\"";
        string command = kind == "scanner" ? "scanner_agent.py --service " : "programmer_service.py ";
        while (!stopping.WaitOne(0))
        {
            try
            {
                lock (processLock)
                {
                    if (stopping.WaitOne(0)) return;
                    var start = new ProcessStartInfo(Path.Combine(root, "runtime", "python.exe"), "-X utf8 -B " + command + config);
                    start.WorkingDirectory = root;
                    start.UseShellExecute = false;
                    start.CreateNoWindow = true;
                    start.RedirectStandardInput = true;
                    start.EnvironmentVariables["PYTHONIOENCODING"] = "utf-8";
                    child = Process.Start(start);
                }
                while (!stopping.WaitOne(500) && !child.HasExited) { }
            }
            catch (Exception) { }
            finally
            {
                lock (processLock)
                {
                    if (child != null)
                    {
                        if (!child.HasExited && stopping.WaitOne(0))
                        {
                            try { child.StandardInput.WriteLine("stop"); child.StandardInput.Flush(); }
                            catch (IOException) { }
                            catch (InvalidOperationException) { }
                            child.WaitForExit(11000);
                        }
                        try { if (!child.HasExited) child.Kill(); } catch (InvalidOperationException) { }
                        try { child.WaitForExit(3000); } catch (InvalidOperationException) { }
                        child.Dispose();
                        child = null;
                    }
                }
            }
            if (stopping.WaitOne(5000)) return;
        }
    }

    protected override void OnStop()
    {
        stopping.Set();
        if (monitor != null) monitor.Join(15000);
    }
}
