using System.Diagnostics;
using System.Drawing.Drawing2D;
using Microsoft.Win32;

namespace MeetingRecorder;

/// <summary>
/// Tray app. Watches for a Teams call (CallDetector), records it while it runs
/// (CallRecorder), uploads the chunks (Uploader) and tells the server when the call ended.
/// </summary>
static class Program
{
    [STAThread]
    static void Main()
    {
        using var single = new Mutex(true, @"Local\MeetingRecorder.single", out bool first);
        if (!first) return;   // already running
        ApplicationConfiguration.Initialize();
        Application.Run(new TrayApp());
    }
}

sealed class TrayApp : ApplicationContext
{
    readonly Config _cfg = Config.Load();
    readonly NotifyIcon _icon = new();
    readonly System.Windows.Forms.Timer _tick = new() { Interval = 2000 };
    readonly CallDetector _detector;
    readonly ToolStripMenuItem _status = new() { Enabled = false };
    readonly ToolStripMenuItem _auto, _manual, _autostart;
    readonly Icon _idle = Dot(Color.FromArgb(150, 150, 150)), _rec = Dot(Color.FromArgb(220, 50, 50)), _warn = Dot(Color.FromArgb(230, 150, 30));
    CallRecorder? _recorder;
    bool _manualRun;
    DateTime _lastCall = DateTime.MinValue;
    DateTime _retryAt = DateTime.MinValue;
    string? _callDevKey;

    public TrayApp()
    {
        _detector = new CallDetector(_cfg.CallApps);
        _auto = new ToolStripMenuItem("Record Teams calls automatically", null, (_, _) => { _cfg.Auto = !_cfg.Auto; _cfg.Save(); Refresh(); });
        _manual = new ToolStripMenuItem("Start recording now", null, (_, _) => ToggleManual());
        _autostart = new ToolStripMenuItem("Start with Windows", null, (_, _) => ToggleAutostart());
        var menu = new ContextMenuStrip();
        menu.Items.AddRange([
            _status, new ToolStripSeparator(), _auto, _manual,
            new ToolStripMenuItem("Open meetings page", null, (_, _) => Open(_cfg.Server)),
            new ToolStripSeparator(), _autostart,
            new ToolStripMenuItem("Settings file…", null, (_, _) => Open(Config.Dir)),
            new ToolStripMenuItem("Log…", null, (_, _) => Open(Path.Combine(Config.DataDir, "log.txt"))),
            new ToolStripSeparator(),
            new ToolStripMenuItem("Exit", null, (_, _) => Quit()),
        ]);
        _icon.ContextMenuStrip = menu;
        _icon.DoubleClick += (_, _) => Open(_cfg.Server);
        _icon.Visible = true;
        Uploader.Start(_cfg);
        _tick.Tick += (_, _) => Tick();
        _tick.Start();
        Log.Write($"started — server {_cfg.Server}, source '{_cfg.Source}', auto {_cfg.Auto}");
        Refresh();
    }

    void Tick()
    {
        try
        {
            if (_recorder != null && _recorder.Broken)   // microphone gone (unplugged, switched off)
            {
                var c = _manualRun ? null : _detector.Find();
                Restart(c?.MicId, c?.SpeakerId, "microphone stopped — restarting on the current devices");
                _callDevKey = c == null ? null : c.MicId + "|" + c.SpeakerId;
            }
            else if (_recorder != null && _recorder.FollowsDefaults && DefaultsChanged(_recorder))
            {
                Restart(null, null, "default audio device changed — restarting capture");
            }
            if (_manualRun && _recorder == null && DateTime.Now >= _retryAt)   // restart failed: try again
            {
                _retryAt = DateTime.Now.AddSeconds(10);
                Start(null, null, "retrying the recording by hand", quiet: true);
            }
            if (_manualRun) { Refresh(); return; }
            var call = _cfg.Auto ? _detector.Find() : null;
            if (call != null)
            {
                _lastCall = DateTime.Now;
                var key = call.MicId + "|" + call.SpeakerId;
                if (_recorder == null) { Start(call.MicId, call.SpeakerId, $"{call.App} call"); _callDevKey = key; }
                else if (key != _callDevKey)   // the call switched devices (e.g. headset plugged in)
                {
                    Log.Write("call devices changed — restarting capture");
                    _recorder.Dispose();
                    _recorder = null;
                    Start(call.MicId, call.SpeakerId, $"{call.App} call");
                    _callDevKey = key;
                }
            }
            else if (_recorder != null && (DateTime.Now - _lastCall).TotalSeconds >= _cfg.EndAfterSec)
            {
                Stop("call ended");
            }
        }
        catch (Exception e) { Log.Write("tick: " + e.Message); }
        Refresh();
    }

    void Restart(string? mic, string? speaker, string why)
    {
        Log.Write(why);
        _recorder?.Dispose();
        _recorder = null;
        Start(mic, speaker, why, quiet: true);
    }

    /// <summary>A recorder on the default devices whose defaults are no longer the default.</summary>
    static bool DefaultsChanged(CallRecorder r)
    {
        try
        {
            using var en = new NAudio.CoreAudioApi.MMDeviceEnumerator();
            var mic = en.GetDefaultAudioEndpoint(NAudio.CoreAudioApi.DataFlow.Capture, NAudio.CoreAudioApi.Role.Communications).ID;
            var spk = en.GetDefaultAudioEndpoint(NAudio.CoreAudioApi.DataFlow.Render, NAudio.CoreAudioApi.Role.Communications).ID;
            return mic != r.MicId || spk != r.SpeakerId;
        }
        catch { return false; }   // no device at all right now — Broken handles a dead mic
    }

    void Start(string? mic, string? speaker, string why, bool quiet = false)
    {
        try
        {
            _recorder = new CallRecorder(mic, speaker);
            Log.Write("start: " + why);
            if (!quiet) _icon.ShowBalloonTip(2500, "Meeting recorder", $"Recording ({why}) → {_cfg.Server}", ToolTipIcon.Info);
        }
        catch (Exception e)
        {
            _recorder = null;
            Log.Write("cannot record: " + e.Message);
            _icon.ShowBalloonTip(4000, "Meeting recorder", "Cannot record: " + e.Message, ToolTipIcon.Error);
        }
    }

    void Stop(string why)
    {
        _recorder?.Dispose();
        _recorder = null;
        _callDevKey = null;
        Uploader.EnqueueEnd();
        Log.Write("stop: " + why);
    }

    void ToggleManual()
    {
        if (_recorder != null && _manualRun) { _manualRun = false; Stop("stopped by hand"); }
        else if (_recorder == null) { _manualRun = true; Start(null, null, "started by hand"); }
        Refresh();
    }

    void Refresh()
    {
        var pending = Uploader.Pending;
        var offline = Uploader.LastError != "";
        string text;
        if (_recorder != null)
            text = $"● Recording {(DateTime.Now - _recorder.Started):mm\\:ss} — {_recorder.MicName}";
        else
            text = _cfg.Auto ? "Waiting for a Teams call" : "Idle (automatic recording off)";
        if (pending > 0) text += $" · {pending} to send" + (offline ? " (server unreachable)" : "");
        _status.Text = text;
        _icon.Text = text.Length > 120 ? text[..120] : text;
        _icon.Icon = _recorder != null ? _rec : (offline && pending > 0 ? _warn : _idle);
        _auto.Checked = _cfg.Auto;
        _manual.Text = _recorder != null && _manualRun ? "Stop recording" : "Start recording now";
        _manual.Enabled = _recorder == null || _manualRun;
        _autostart.Checked = Autostart;
    }

    const string RunKey = @"Software\Microsoft\Windows\CurrentVersion\Run";
    static bool Autostart => Registry.CurrentUser.OpenSubKey(RunKey)?.GetValue("MeetingRecorder") != null;

    void ToggleAutostart()
    {
        using var k = Registry.CurrentUser.CreateSubKey(RunKey);
        if (Autostart) k.DeleteValue("MeetingRecorder", false);
        else k.SetValue("MeetingRecorder", $"\"{Environment.ProcessPath}\"");
        Refresh();
    }

    static void Open(string target)
    {
        try { Process.Start(new ProcessStartInfo(target) { UseShellExecute = true }); } catch { }
    }

    void Quit()
    {
        if (_recorder != null) Stop("app closed");
        _icon.Visible = false;
        Application.Exit();
    }

    static Icon Dot(Color c)
    {
        using var bmp = new Bitmap(32, 32);
        using (var g = Graphics.FromImage(bmp))
        {
            g.SmoothingMode = SmoothingMode.AntiAlias;
            g.Clear(Color.Transparent);
            using var b = new SolidBrush(c);
            g.FillEllipse(b, 4, 4, 24, 24);
            using var p = new Pen(Color.White, 2);
            g.DrawEllipse(p, 4, 4, 24, 24);
        }
        return Icon.FromHandle(bmp.GetHicon());
    }
}
