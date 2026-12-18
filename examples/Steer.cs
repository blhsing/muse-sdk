// Drive Muse from C# via the JSONL app-server, steering mid-turn.
//
// Drop this into a console project (net8.0+) in D:\source\muse-sdk and run
// it; it spawns `uv run muse-sdk serve` and speaks newline-delimited JSON.
// The server is the SDK; this file is only a thin client.
using System.Diagnostics;
using System.Text.Json;

var psi = new ProcessStartInfo("uv", "run muse-sdk serve")
{
    RedirectStandardInput = true,
    RedirectStandardOutput = true,
    UseShellExecute = false,
};
using var server = Process.Start(psi)!;
var stdin = server.StandardInput;
var stdout = server.StandardOutput;
int nextId = 1;
var pending = new Dictionary<int, TaskCompletionSource<JsonElement>>();
var gate = new object();
string? turnId = null;
var done = new TaskCompletionSource<JsonElement>();

_ = Task.Run(async () =>
{
    string? line;
    while ((line = await stdout.ReadLineAsync()) != null)
    {
        using var doc = JsonDocument.Parse(line);
        var root = doc.RootElement.Clone();
        if (root.TryGetProperty("method", out var m) && m.GetString() == "event")
        {
            var ev = root.GetProperty("params").GetProperty("event");
            var type = ev.GetProperty("type").GetString();
            if (type == "message.delta")
                Console.Write(ev.GetProperty("delta").GetString());
            if (type is "turn.completed" or "turn.interrupted" or "turn.failed")
                done.TrySetResult(ev.GetProperty("result").Clone());
        }
        else if (root.TryGetProperty("id", out var idEl))
        {
            lock (gate)
            {
                if (pending.Remove(idEl.GetInt32(), out var tcs))
                    tcs.TrySetResult(root.Clone());
            }
        }
    }
});

async Task<JsonElement> Call(string method, object? parameters = null)
{
    int id = Interlocked.Increment(ref nextId);
    var tcs = new TaskCompletionSource<JsonElement>();
    lock (gate) pending[id] = tcs;
    var req = JsonSerializer.Serialize(new { id, method, @params = parameters ?? new { } });
    await stdin.WriteLineAsync(req);
    await stdin.FlushAsync();
    var resp = await tcs.Task;
    if (resp.TryGetProperty("error", out var err))
        throw new Exception(err.GetProperty("message").GetString());
    return resp.GetProperty("result").Clone();
}

var thread = await Call("thread/start", new { title = "csharp steer demo" });
var turn = await Call("turn/start", new
{
    thread_id = thread.GetProperty("thread_id").GetString(),
    prompt = "Write a long, detailed essay about the history of bridges. " +
             "Take your time and be thorough.",
});
turnId = turn.GetProperty("turn_id").GetString();

// The point of the exercise: redirect the agent while it is working.
_ = Task.Run(async () =>
{
    await Task.Delay(8000);
    await Call("turn/steer", new
    {
        turn_id = turnId,
        prompt = "Change of plan: stop the essay. Instead reply with " +
                 "exactly one sentence about bridges.",
    });
    Console.WriteLine("\n[steer sent]");
});

var result = await done.Task;
Console.WriteLine($"\nfinal: {result.GetProperty("final_response").GetString()}");
await Call("shutdown");
