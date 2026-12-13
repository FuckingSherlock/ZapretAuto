using System;
using System.Diagnostics;
using System.IO;
using System.Security.AccessControl;
using System.Security.Cryptography;
using System.Security.Principal;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Windows.Forms;

// Стабильная точка входа для восстановления прерванного обновления.
internal static class ZapretAutoLauncher
{
    private static readonly SecurityIdentifier SystemSid =
        new SecurityIdentifier(WellKnownSidType.LocalSystemSid, null);
    private static readonly SecurityIdentifier AdministratorsSid =
        new SecurityIdentifier(WellKnownSidType.BuiltinAdministratorsSid, null);

    [STAThread]
    private static int Main(string[] args)
    {
        try
        {
            string root = Path.GetFullPath(AppDomain.CurrentDomain.BaseDirectory).TrimEnd(Path.DirectorySeparatorChar);
            string backend = Path.Combine(root, "ZapretAuto.Backend.exe");
            string identity = root.ToLowerInvariant();
            string mutexName;
            using (SHA256 sha = SHA256.Create())
            {
                mutexName = "Global\\ZapretAuto.Update." +
                    BitConverter.ToString(sha.ComputeHash(Encoding.UTF8.GetBytes(identity)))
                        .Replace("-", "").ToLowerInvariant();
            }

            using (var mutex = new Mutex(false, mutexName))
            {
                bool acquired = false;
                try
                {
                    try
                    {
                        acquired = mutex.WaitOne(TimeSpan.FromMinutes(3));
                    }
                    catch (AbandonedMutexException)
                    {
                        acquired = true;
                    }
                    if (!acquired)
                        throw new IOException("Не удалось дождаться завершения обновления.");

                    RecoverIncompleteUpdates(root);
                    if (!File.Exists(backend))
                        throw new FileNotFoundException("Не найден файл бэкенда ZapretAuto.", backend);

                    var start = new ProcessStartInfo
                    {
                        FileName = backend,
                        Arguments = JoinArguments(args),
                        WorkingDirectory = root,
                        UseShellExecute = false,
                        CreateNoWindow = true,
                    };
                    Process.Start(start);
                }
                finally
                {
                    if (acquired)
                        mutex.ReleaseMutex();
                }
            }
            return 0;
        }
        catch (Exception ex)
        {
            MessageBox.Show(ex.Message, "ZapretAuto", MessageBoxButtons.OK, MessageBoxIcon.Error);
            return 1;
        }
    }

    private static void RecoverIncompleteUpdates(string root)
    {
        string programData = Environment.GetFolderPath(Environment.SpecialFolder.CommonApplicationData);
        if (String.IsNullOrEmpty(programData))
            throw new IOException("Не удалось определить каталог ProgramData.");
        EnsureNoReparsePoints(programData);
        foreach (string stage in Directory.EnumerateDirectories(programData, "ZapretAuto-update-*"))
        {
            if (!Regex.IsMatch(Path.GetFileName(stage), @"^ZapretAuto-update-[0-9a-f]{32}$"))
                continue;
            EnsureNoReparsePoints(stage);
            string journal = Path.Combine(stage, "journal.json");
            if (!File.Exists(journal))
                continue;
            ValidateStagePermissions(stage);
            EnsureNoReparsePoints(journal);
            string helper = Path.Combine(stage, "update_helper.ps1");
            EnsureNoReparsePoints(helper);
            if (!File.Exists(helper))
                throw new IOException("Не найден файл восстановления обновления.");

            string powershell = Path.Combine(
                Environment.GetFolderPath(Environment.SpecialFolder.System),
                @"WindowsPowerShell\v1.0\powershell.exe");
            var start = new ProcessStartInfo
            {
                FileName = powershell,
                Arguments = JoinArguments(new[] {
                    "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                    "-File", helper, "-Stage", stage, "-RecoverOnly", "-ExpectedRoot", root
                }),
                WorkingDirectory = stage,
                UseShellExecute = false,
                CreateNoWindow = true,
            };
            using (Process recovery = Process.Start(start))
            {
                if (recovery == null || !recovery.WaitForExit(120000))
                    throw new IOException("Восстановление обновления не завершилось вовремя.");
                if (recovery.ExitCode != 0)
                    throw new IOException("Не удалось восстановить прерванное обновление.");
            }
        }
    }

    private static void EnsureNoReparsePoints(string path)
    {
        string current = Path.GetFullPath(path);
        while (!String.IsNullOrEmpty(current))
        {
            if ((File.Exists(current) || Directory.Exists(current)) &&
                (File.GetAttributes(current) & FileAttributes.ReparsePoint) != 0)
                throw new IOException("Ссылка в пути восстановления обновления.");
            string parent = Path.GetDirectoryName(current.TrimEnd(Path.DirectorySeparatorChar));
            if (String.IsNullOrEmpty(parent) || parent == current)
                break;
            current = parent;
        }
    }

    private static void ValidateStagePermissions(string stage)
    {
        DirectorySecurity security = Directory.GetAccessControl(stage);
        var owner = (SecurityIdentifier)security.GetOwner(typeof(SecurityIdentifier));
        if (!owner.Equals(SystemSid) && !owner.Equals(AdministratorsSid))
            throw new IOException("Недопустимый владелец каталога обновления.");
        if (!security.AreAccessRulesProtected)
            throw new IOException("Права каталога обновления не защищены.");
        foreach (FileSystemAccessRule rule in security.GetAccessRules(true, true, typeof(SecurityIdentifier)))
        {
            if (rule.AccessControlType != AccessControlType.Allow)
                continue;
            var sid = (SecurityIdentifier)rule.IdentityReference;
            if (!sid.Equals(SystemSid) && !sid.Equals(AdministratorsSid))
                throw new IOException("Недопустимые права каталога обновления.");
        }
    }

    private static string JoinArguments(string[] arguments)
    {
        var result = new StringBuilder();
        foreach (string argument in arguments)
        {
            if (result.Length > 0) result.Append(' ');
            result.Append('"');
            int slashes = 0;
            foreach (char character in argument)
            {
                if (character == '\\') { slashes++; continue; }
                if (character == '"')
                    result.Append('\\', slashes * 2 + 1);
                else
                    result.Append('\\', slashes);
                slashes = 0;
                result.Append(character);
            }
            result.Append('\\', slashes * 2);
            result.Append('"');
        }
        return result.ToString();
    }
}
