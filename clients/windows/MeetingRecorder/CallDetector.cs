using System.Diagnostics;
using System.Runtime.InteropServices;
using NAudio.CoreAudioApi;
using NAudio.CoreAudioApi.Interfaces;

namespace MeetingRecorder;

/// <summary>
/// A call is running while a call app (Teams) has an ACTIVE audio session on a microphone.
/// New Teams runs its media in child processes (e.g. msedgewebview2), so a session also
/// counts when one of its ancestors is a call app. Also reports which microphone and which
/// speaker device the call uses, so the recorder captures exactly those.
/// </summary>
public sealed class CallDetector
{
    readonly HashSet<string> _apps;

    public CallDetector(IEnumerable<string> apps) =>
        _apps = new HashSet<string>(apps, StringComparer.OrdinalIgnoreCase);

    public sealed record Call(string MicId, string? SpeakerId, string App);

    public Call? Find()
    {
        var parents = ParentMap();
        string? mic = null, app = null;
        using var en = new MMDeviceEnumerator();
        foreach (var dev in en.EnumerateAudioEndPoints(DataFlow.Capture, DeviceState.Active))
        {
            using (dev)
            {
                var hit = ActiveCallSession(dev, parents);
                if (hit != null) { mic = dev.ID; app = hit; break; }
            }
        }
        if (mic == null) return null;
        string? speaker = null;
        foreach (var dev in en.EnumerateAudioEndPoints(DataFlow.Render, DeviceState.Active))
        {
            using (dev)
            {
                if (ActiveCallSession(dev, parents) != null) { speaker = dev.ID; break; }
            }
        }
        return new Call(mic, speaker, app!);
    }

    string? ActiveCallSession(MMDevice dev, Dictionary<int, int> parents)
    {
        try
        {
            var sm = dev.AudioSessionManager;
            sm.RefreshSessions();
            var sessions = sm.Sessions;
            for (int i = 0; i < sessions.Count; i++)
            {
                var s = sessions[i];
                if (s.State != AudioSessionState.AudioSessionStateActive) continue;
                var app = CallApp((int)s.GetProcessID, parents);
                if (app != null) return app;
            }
        }
        catch (Exception e) { Log.Write($"session scan {dev.FriendlyName}: {e.Message}"); }
        return null;
    }

    string? CallApp(int pid, Dictionary<int, int> parents)
    {
        for (int depth = 0; depth < 4 && pid > 4; depth++)
        {
            try
            {
                using var p = Process.GetProcessById(pid);
                if (_apps.Contains(p.ProcessName)) return p.ProcessName;
            }
            catch { return null; }
            if (!parents.TryGetValue(pid, out pid)) return null;
        }
        return null;
    }

    // --- pid → parent pid (Toolhelp snapshot, one per scan) -------------------------
    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
    struct PROCESSENTRY32W
    {
        public uint dwSize, cntUsage, th32ProcessID;
        public IntPtr th32DefaultHeapID;
        public uint th32ModuleID, cntThreads, th32ParentProcessID;
        public int pcPriClassBase;
        public uint dwFlags;
        [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 260)] public string szExeFile;
    }

    [DllImport("kernel32.dll", SetLastError = true)] static extern IntPtr CreateToolhelp32Snapshot(uint flags, uint pid);
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode)] static extern bool Process32FirstW(IntPtr snap, ref PROCESSENTRY32W e);
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode)] static extern bool Process32NextW(IntPtr snap, ref PROCESSENTRY32W e);
    [DllImport("kernel32.dll")] static extern bool CloseHandle(IntPtr h);

    static Dictionary<int, int> ParentMap()
    {
        var map = new Dictionary<int, int>();
        var snap = CreateToolhelp32Snapshot(0x2 /* TH32CS_SNAPPROCESS */, 0);
        if (snap == IntPtr.Zero || snap == new IntPtr(-1)) return map;
        try
        {
            var e = new PROCESSENTRY32W { dwSize = (uint)Marshal.SizeOf<PROCESSENTRY32W>() };
            if (Process32FirstW(snap, ref e))
                do { map[(int)e.th32ProcessID] = (int)e.th32ParentProcessID; } while (Process32NextW(snap, ref e));
        }
        finally { CloseHandle(snap); }
        return map;
    }
}
