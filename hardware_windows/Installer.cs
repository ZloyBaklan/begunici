using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.IO.Compression;
using System.Reflection;
using System.Security.AccessControl;
using System.Security.Principal;
using System.ServiceProcess;
using System.Text;
using System.Web.Script.Serialization;
using System.Windows.Forms;

internal static class Installer
{
    private const string Title = "Ферма Бегуницы: подключение устройств";
    private static readonly string[] Names = { "BeguniciScanner", "BeguniciProgrammer" };
    private static readonly JavaScriptSerializer Json = new JavaScriptSerializer();

    [STAThread]
    private static int Main(string[] args)
    {
        try
        {
            if (args.Length == 2 && args[0] == "--verify-payload")
            {
                VerifyPayload(args[1]);
                return 0;
            }
            var setup = ReadSetup();
            var principal = new WindowsPrincipal(WindowsIdentity.GetCurrent());
            if (!principal.IsInRole(WindowsBuiltInRole.Administrator))
            {
                Process.Start(new ProcessStartInfo(Application.ExecutablePath) { UseShellExecute = true, Verb = "runas" });
                return 0;
            }
            if (!Install(setup)) return 0;
            MessageBox.Show("Сканер и программатор установлены. Службы будут запускаться вместе с Windows. Установщик можно удалить.", Title);
            return 0;
        }
        catch (Exception error)
        {
            if (args.Length > 0) { Console.Error.WriteLine(error.Message); return 1; }
            MessageBox.Show(error.Message, Title, MessageBoxButtons.OK, MessageBoxIcon.Error);
            return 1;
        }
    }

    private static Dictionary<string, object> ReadSetup()
    {
        using (var stream = File.OpenRead(Application.ExecutablePath))
        using (var reader = new BinaryReader(stream))
        {
            long end = stream.Length;
            if (end < 12) throw new InvalidDataException("Скачайте установщик со страницы сканера в учёте.");
            stream.Seek(-12, SeekOrigin.End);
            int size = reader.ReadInt32();
            string marker = Encoding.ASCII.GetString(reader.ReadBytes(8));
            if (marker != "BGNSET01" || size < 1 || size > 4096 || end < size + 12)
                throw new InvalidDataException("Скачайте установщик со страницы сканера в учёте.");
            stream.Position = end - 12 - size;
            var config = Json.Deserialize<Dictionary<string, object>>(Encoding.UTF8.GetString(reader.ReadBytes(size)));
            if (!config.ContainsKey("server") || !config.ContainsKey("install"))
                throw new InvalidDataException("В установщике отсутствуют данные сервера.");
            return config;
        }
    }

    private static void VerifyPayload(string path)
    {
        string root = Path.GetFullPath(path);
        if (Directory.Exists(root) || File.Exists(root)) throw new IOException("Папка для проверки уже существует.");
        ExtractPayload(root);
        string output = Execute(Path.Combine(root, "runtime", "python.exe"), "-B -c " + Quote("import hid, serial, scanner_agent, programmer_service; print('payload OK')"), root);
        File.WriteAllText(Path.Combine(root, "verify.txt"), output, Encoding.UTF8);
    }

    private static void ExtractPayload(string root)
    {
        Directory.CreateDirectory(root);
        string prefix = Path.GetFullPath(root).TrimEnd(Path.DirectorySeparatorChar) + Path.DirectorySeparatorChar;
        using (Stream bundle = Assembly.GetExecutingAssembly().GetManifestResourceStream("hardware.zip"))
        using (var zip = new ZipArchive(bundle, ZipArchiveMode.Read))
        {
            foreach (ZipArchiveEntry entry in zip.Entries)
            {
                string path = Path.GetFullPath(Path.Combine(root, entry.FullName));
                if (!path.StartsWith(prefix, StringComparison.OrdinalIgnoreCase)) throw new InvalidDataException("Некорректный архив служб.");
                Directory.CreateDirectory(Path.GetDirectoryName(path));
                using (var input = entry.Open())
                using (var target = File.Create(path)) input.CopyTo(target);
            }
        }
    }

    private static void ProtectConfig(string directory)
    {
        var permissions = new DirectorySecurity();
        permissions.SetAccessRuleProtection(true, false);
        var inheritance = InheritanceFlags.ContainerInherit | InheritanceFlags.ObjectInherit;
        foreach (var account in new[] { WellKnownSidType.BuiltinAdministratorsSid, WellKnownSidType.LocalSystemSid, WellKnownSidType.LocalServiceSid })
        {
            var rights = account == WellKnownSidType.LocalServiceSid ? FileSystemRights.ReadAndExecute : FileSystemRights.FullControl;
            permissions.AddAccessRule(new FileSystemAccessRule(new SecurityIdentifier(account, null), rights, inheritance, PropagationFlags.None, AccessControlType.Allow));
        }
        Directory.CreateDirectory(directory).SetAccessControl(permissions);
    }

    private static bool Install(Dictionary<string, object> setup)
    {
        var server = new Uri((string)setup["server"]);
        setup["private_http"] = server.Scheme == "http" && !server.IsLoopback;
        if ((bool)setup["private_http"] && MessageBox.Show("Учёт открыт по HTTP без шифрования. Продолжайте только в доверенной локальной сети. Установить службы?", Title, MessageBoxButtons.YesNo, MessageBoxIcon.Warning) != DialogResult.Yes)
            return false;
        string root = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.ProgramFiles), "BeguniciHardware");
        string privateDir = Path.Combine(root, "private");
        string setupFile = Path.Combine(privateDir, "setup-" + Guid.NewGuid().ToString("N") + ".json");
        string pending = setupFile + ".connection";
        string config = Path.Combine(privateDir, "connection.json");
        ProtectConfig(privateDir);
        try
        {
            foreach (string name in Names) StopIfInstalled(name);
            ExtractPayload(root);
            string python = Path.Combine(root, "runtime", "python.exe");
            Execute(python, "-B -c " + Quote("import hid, serial, scanner_agent, programmer_service"), root);
            File.WriteAllText(setupFile, Json.Serialize(setup), new UTF8Encoding(false));
            Execute(python, "-X utf8 -B scanner_agent.py --provision " + Quote(setupFile) + " " + Quote(pending), root);
            if (File.Exists(config)) File.Replace(pending, config, null);
            else File.Move(pending, config);

            string host = Path.Combine(root, "HardwareService.exe");
            Register(Names[0], host, "scanner", "Begunici USB Scanner");
            Register(Names[1], host, "programmer", "Begunici RFID Programmer");
            foreach (string name in Names) StartIfInstalled(name);
        }
        catch
        {
            if (File.Exists(config))
                foreach (string name in Names) try { StartIfInstalled(name); } catch (Exception) { }
            throw;
        }
        finally
        {
            if (File.Exists(setupFile)) File.Delete(setupFile);
            if (File.Exists(pending)) File.Delete(pending);
        }
        return true;
    }

    private static ServiceController Lookup(string name)
    {
        var service = new ServiceController(name);
        try { var status = service.Status; return service; }
        catch (InvalidOperationException) { service.Dispose(); return null; }
    }

    private static void StopIfInstalled(string name)
    {
        using (var service = Lookup(name))
        {
            if (service == null || service.Status == ServiceControllerStatus.Stopped) return;
            if (service.Status != ServiceControllerStatus.StopPending) service.Stop();
            service.WaitForStatus(ServiceControllerStatus.Stopped, TimeSpan.FromSeconds(20));
        }
    }

    private static void StartIfInstalled(string name)
    {
        using (var service = Lookup(name))
        {
            if (service == null || service.Status == ServiceControllerStatus.Running) return;
            if (service.Status != ServiceControllerStatus.StartPending) service.Start();
            service.WaitForStatus(ServiceControllerStatus.Running, TimeSpan.FromSeconds(20));
        }
    }

    private static void Register(string name, string host, string kind, string label)
    {
        string mode;
        using (var service = Lookup(name)) mode = service == null ? "create" : "config";
        string args = mode + " " + name + " binPath= " + Quote(Quote(host) + " " + kind) +
            " start= auto obj= " + Quote("NT AUTHORITY\\LocalService") + " DisplayName= " + Quote(label);
        Execute(Path.Combine(Environment.SystemDirectory, "sc.exe"), args, Environment.SystemDirectory);
    }

    private static string Quote(string text)
    {
        return "\"" + text.Replace("\"", "\\\"") + "\"";
    }

    private static string Execute(string file, string args, string workingDirectory)
    {
        var info = new ProcessStartInfo(file, args) {
            WorkingDirectory = workingDirectory, CreateNoWindow = true, UseShellExecute = false,
            RedirectStandardOutput = true, RedirectStandardError = true,
            StandardOutputEncoding = Encoding.UTF8, StandardErrorEncoding = Encoding.UTF8
        };
        info.EnvironmentVariables["PYTHONIOENCODING"] = "utf-8";
        using (Process process = Process.Start(info))
        {
            var output = process.StandardOutput.ReadToEndAsync();
            var error = process.StandardError.ReadToEndAsync();
            if (!process.WaitForExit(25000)) { process.Kill(); throw new IOException("Не дождались ответа при установке служб."); }
            if (process.ExitCode != 0) throw new IOException((output.Result + error.Result).Trim());
            return output.Result;
        }
    }
}
