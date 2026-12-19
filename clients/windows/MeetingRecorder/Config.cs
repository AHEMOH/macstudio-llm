using System.Text.Json;

namespace MeetingRecorder;

/// <summary>Settings in %APPDATA%\MeetingRecorder\config.json (created with defaults).</summary>
public sealed class Config
{
    public string Server { get; set; } = "http://mac.home.arpa:8765";
    /// <summary>Name of this computer as a meeting source (letters, digits, _ . -).</summary>
    public string Source { get; set; } = SafeName(Environment.MachineName);
    /// <summary>Record automatically while a call app uses the microphone.</summary>
    public bool Auto { get; set; } = true;
    /// <summary>Process names (without .exe) that count as a call app.</summary>
    public string[] CallApps { get; set; } = ["ms-teams", "Teams", "msteams"];
    /// <summary>Seconds without an active call before the recording stops.</summary>
    public int EndAfterSec { get; set; } = 8;

    public static string Dir => Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.ApplicationData), "MeetingRecorder");
    public static string DataDir => Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "MeetingRecorder");
    static string FilePath => Path.Combine(Dir, "config.json");
    static readonly JsonSerializerOptions Json = new() { WriteIndented = true };

    public static Config Load()
    {
        try
        {
            if (File.Exists(FilePath))
                return JsonSerializer.Deserialize<Config>(File.ReadAllText(FilePath)) ?? new Config();
        }
        catch (Exception e) { Log.Write("config unreadable, using defaults: " + e.Message); }
        var c = new Config();
        c.Save();
        return c;
    }

    public void Save()
    {
        Directory.CreateDirectory(Dir);
        File.WriteAllText(FilePath, JsonSerializer.Serialize(this, Json));
    }

    public static string SafeName(string s)
    {
        var t = new string(s.ToLowerInvariant().Select(ch => char.IsLetterOrDigit(ch) || ch is '_' or '-' or '.' ? ch : '-').ToArray()).Trim('-');
        return string.IsNullOrEmpty(t) ? "pc" : (t.Length > 40 ? t[..40] : t);
    }
}

public static class Log
{
    static readonly object Gate = new();

    public static void Write(string msg)
    {
        try
        {
            lock (Gate)
            {
                Directory.CreateDirectory(Config.DataDir);
                var p = Path.Combine(Config.DataDir, "log.txt");
                if (File.Exists(p) && new FileInfo(p).Length > 2_000_000) File.Delete(p);
                File.AppendAllText(p, $"{DateTime.Now:yyyy-MM-dd HH:mm:ss} {msg}{Environment.NewLine}");
            }
        }
        catch { /* logging must never break recording */ }
    }
}
