using NAudio.CoreAudioApi;
using NAudio.Wave;
using NAudio.Wave.SampleProviders;

namespace MeetingRecorder;

/// <summary>
/// Records the call: the microphone (left channel) and everything the call's speaker device
/// plays (WASAPI loopback, right channel), both as 16 kHz mono, written as 10-second stereo
/// 16-bit WAV chunks into the upload queue (file name = chunk start, epoch milliseconds).
/// The microphone is the clock: when nothing plays, loopback delivers no data and the call
/// channel is padded with silence.
/// </summary>
public sealed class CallRecorder : IDisposable
{
    const int Rate = 16000, ChunkSamples = 10 * Rate;
    readonly WasapiCapture _mic;
    readonly WasapiLoopbackCapture _loop;
    readonly Source _micSrc, _loopSrc;
    readonly List<float> _m = new(), _c = new();
    readonly System.Threading.Timer _pump;
    readonly object _gate = new();
    readonly long _startMs;
    long _written;   // samples (per channel) already written to chunks
    bool _stopped;
    volatile bool _micFailed;
    DateTime _lastMicData = DateTime.Now;

    public string MicName { get; }
    public string SpeakerName { get; }
    public string MicId { get; }
    public string SpeakerId { get; }
    /// <summary>Started without explicit devices (manual start): follows the default devices.</summary>
    public bool FollowsDefaults { get; }
    public DateTime Started { get; } = DateTime.Now;
    public int Chunks { get; private set; }

    /// <summary>The microphone stopped (device removed/invalidated) or has delivered nothing
    /// for 3 s — the caller should start a new recorder on the current devices.</summary>
    public bool Broken => _micFailed || (DateTime.Now - _lastMicData).TotalSeconds > 3;

    public CallRecorder(string? micId, string? speakerId)
    {
        using var en = new MMDeviceEnumerator();
        var micDev = micId != null ? en.GetDevice(micId) : en.GetDefaultAudioEndpoint(DataFlow.Capture, Role.Communications);
        var spkDev = speakerId != null ? en.GetDevice(speakerId) : en.GetDefaultAudioEndpoint(DataFlow.Render, Role.Communications);
        MicName = micDev.FriendlyName;
        SpeakerName = spkDev.FriendlyName;
        MicId = micDev.ID;
        SpeakerId = spkDev.ID;
        FollowsDefaults = micId == null;
        _mic = new WasapiCapture(micDev, true, 50);
        _loop = new WasapiLoopbackCapture(spkDev);
        _micSrc = new Source(_mic.WaveFormat);
        _loopSrc = new Source(_loop.WaveFormat);
        _mic.DataAvailable += (_, e) => { if (e.BytesRecorded > 0) _lastMicData = DateTime.Now; _micSrc.Add(e.Buffer, e.BytesRecorded); };
        _loop.DataAvailable += (_, e) => _loopSrc.Add(e.Buffer, e.BytesRecorded);
        _mic.RecordingStopped += (_, e) =>
        {
            if (e.Exception != null) Log.Write("mic stopped: " + e.Exception.Message);
            if (!_stopped) _micFailed = true;   // not by us: device removed or invalidated
        };
        _loop.RecordingStopped += (_, e) => { if (e.Exception != null) Log.Write("loopback stopped: " + e.Exception.Message); };
        _startMs = DateTimeOffset.UtcNow.ToUnixTimeMilliseconds();
        _mic.StartRecording();
        _loop.StartRecording();
        _pump = new System.Threading.Timer(_ => Pump(false), null, 200, 200);
        Log.Write($"recording: mic '{MicName}' ({_mic.WaveFormat}), call audio '{SpeakerName}' ({_loop.WaveFormat})");
    }

    void Pump(bool final)
    {
        lock (_gate)
        {
            if (_stopped && !final) return;
            _micSrc.ReadInto(_m);
            _loopSrc.ReadInto(_c);
            // the microphone is the clock; while it delivers nothing (device gone), the wall
            // clock takes over with silence so the call audio keeps flowing until the restart
            if (!final && (DateTime.Now - _lastMicData).TotalSeconds > 1.5)
            {
                long due = (long)(((DateTime.Now - Started).TotalSeconds - 0.3) * Rate) - _written - _m.Count;
                if (due > 0) _m.AddRange(new float[due]);
            }
            while (_m.Count >= ChunkSamples) Cut(ChunkSamples);
            if (final && _m.Count > Rate / 2) Cut(_m.Count);   // the last bit (>0.5 s)
        }
    }

    void Cut(int n)
    {
        var pcm = new byte[n * 4];
        for (int i = 0; i < n; i++)
        {
            short l = ToShort(_m[i]);
            short r = i < _c.Count ? ToShort(_c[i]) : (short)0;
            pcm[i * 4] = (byte)l; pcm[i * 4 + 1] = (byte)(l >> 8);
            pcm[i * 4 + 2] = (byte)r; pcm[i * 4 + 3] = (byte)(r >> 8);
        }
        _m.RemoveRange(0, n);
        // keep the call channel aligned to the mic clock: drop what this chunk used; if the
        // loopback ran ahead by more than 0.5 s (it was silent before), resync to now
        _c.RemoveRange(0, Math.Min(n, _c.Count));
        if (_c.Count > _m.Count + Rate / 2) _c.RemoveRange(0, _c.Count - _m.Count);
        long ms = _startMs + _written * 1000 / Rate;
        _written += n;
        Uploader.Enqueue(ms, Wav(pcm));
        Chunks++;
    }

    static short ToShort(float v) => (short)Math.Clamp((int)(v * 32767f), short.MinValue, short.MaxValue);

    static byte[] Wav(byte[] pcm)
    {
        using var ms = new MemoryStream();
        using (var w = new WaveFileWriter(ms, new WaveFormat(Rate, 16, 2))) w.Write(pcm, 0, pcm.Length);
        return ms.ToArray();
    }

    public void Dispose()
    {
        lock (_gate) { _stopped = true; }
        _pump.Dispose();
        try { _mic.StopRecording(); } catch { }
        try { _loop.StopRecording(); } catch { }
        Thread.Sleep(150);
        Pump(true);
        _mic.Dispose();
        _loop.Dispose();
        Log.Write($"recording stopped after {Chunks} chunks");
    }

    /// <summary>Device audio (any format) → 16 kHz mono float, read as it arrives.</summary>
    sealed class Source
    {
        readonly BufferedWaveProvider _buf;
        readonly ISampleProvider _out;
        readonly float[] _tmp = new float[8192];

        public Source(WaveFormat fmt)
        {
            _buf = new BufferedWaveProvider(fmt) { ReadFully = false, BufferDuration = TimeSpan.FromSeconds(30), DiscardOnBufferOverflow = true };
            ISampleProvider s = _buf.ToSampleProvider();
            if (s.WaveFormat.Channels > 1) s = new DownMix(s);
            _out = s.WaveFormat.SampleRate == Rate ? s : new WdlResamplingSampleProvider(s, Rate);
        }

        public void Add(byte[] b, int n) { if (n > 0) _buf.AddSamples(b, 0, n); }

        public void ReadInto(List<float> dst)
        {
            int got;
            while ((got = _out.Read(_tmp, 0, _tmp.Length)) > 0)
                for (int i = 0; i < got; i++) dst.Add(_tmp[i]);
        }
    }

    /// <summary>Any channel count → mono (average).</summary>
    sealed class DownMix : ISampleProvider
    {
        readonly ISampleProvider _src;
        readonly int _ch;
        float[] _buf = [];
        public WaveFormat WaveFormat { get; }

        public DownMix(ISampleProvider src)
        {
            _src = src;
            _ch = src.WaveFormat.Channels;
            WaveFormat = WaveFormat.CreateIeeeFloatWaveFormat(src.WaveFormat.SampleRate, 1);
        }

        public int Read(float[] buffer, int offset, int count)
        {
            int need = count * _ch;
            if (_buf.Length < need) _buf = new float[need];
            int got = _src.Read(_buf, 0, need) / _ch;
            for (int i = 0; i < got; i++)
            {
                float s = 0;
                for (int c = 0; c < _ch; c++) s += _buf[i * _ch + c];
                buffer[offset + i] = s / _ch;
            }
            return got;
        }
    }
}
