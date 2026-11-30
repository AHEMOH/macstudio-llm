using System.Net.Http.Headers;

namespace MeetingRecorder;

/// <summary>
/// Sends queued chunks to the Mac Studio in order (oldest first). Chunks wait on disk
/// (%LOCALAPPDATA%\MeetingRecorder\queue) while the server is unreachable — e.g. away from
/// home — and are sent later; a chunk is deleted only after the server stored it.
/// "&lt;ms&gt;.end" markers tell the server that the call ended.
/// </summary>
public static class Uploader
{
    static readonly string Queue = Path.Combine(Config.DataDir, "queue");
    static readonly HttpClient Http = new() { Timeout = TimeSpan.FromSeconds(60) };
    static Config _cfg = new();
    static Thread? _thread;
    static readonly AutoResetEvent Wake = new(false);

    public static string LastError { get; private set; } = "";
    public static int Pending => Directory.Exists(Queue) ? Directory.GetFiles(Queue).Length : 0;

    public static void Start(Config cfg)
    {
        _cfg = cfg;
        Directory.CreateDirectory(Queue);
        _thread = new Thread(Loop) { IsBackground = true, Name = "uploader" };
        _thread.Start();
    }

    public static void Enqueue(long startMs, byte[] wav)
    {
        Directory.CreateDirectory(Queue);
        var path = Path.Combine(Queue, $"{startMs:D13}.wav");
        File.WriteAllBytes(path + ".tmp", wav);
        File.Move(path + ".tmp", path, true);
        Wake.Set();
    }

    public static void EnqueueEnd()
    {
        Directory.CreateDirectory(Queue);
        File.WriteAllText(Path.Combine(Queue, $"{DateTimeOffset.UtcNow.ToUnixTimeMilliseconds() + 1:D13}.end"), "");
        Wake.Set();
    }

    static void Loop()
    {
        while (true)
        {
            try
            {
                foreach (var f in Directory.GetFiles(Queue).Where(f => !f.EndsWith(".tmp")).OrderBy(f => Path.GetFileName(f), StringComparer.Ordinal))
                {
                    if (!Send(f)) break;   // server unreachable: keep order, retry later
                    File.Delete(f);
                }
            }
            catch (Exception e) { LastError = e.Message; }
            Wake.WaitOne(TimeSpan.FromSeconds(LastError == "" ? 3 : 15));
        }
    }

    static bool Send(string file)
    {
        var name = Path.GetFileNameWithoutExtension(file);
        var src = Uri.EscapeDataString(_cfg.Source);
        try
        {
            HttpResponseMessage r;
            if (file.EndsWith(".end"))
            {
                using var req = new HttpRequestMessage(HttpMethod.Post, $"{_cfg.Server}/api/ingest/end?source={src}");
                req.Headers.Add("X-Requested-With", "meetings");
                r = Http.Send(req);
            }
            else
            {
                using var req = new HttpRequestMessage(HttpMethod.Post, $"{_cfg.Server}/api/ingest?source={src}&start={long.Parse(name)}");
                req.Headers.Add("X-Requested-With", "meetings");
                req.Content = new ByteArrayContent(File.ReadAllBytes(file));
                req.Content.Headers.ContentType = new MediaTypeHeaderValue("audio/wav");
                r = Http.Send(req);
            }
            if ((int)r.StatusCode == 400)
            {
                Log.Write($"server refused {Path.GetFileName(file)}: {r.Content.ReadAsStringAsync().Result}");
                return true;   // a bad chunk must not block the queue — drop it
            }
            r.EnsureSuccessStatusCode();
            LastError = "";
            return true;
        }
        catch (Exception e)
        {
            if (LastError != e.Message) Log.Write("upload: " + e.Message);
            LastError = e.Message;
            return false;
        }
    }
}
