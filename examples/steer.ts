// Drive Muse from TypeScript via the JSONL app-server, steering mid-turn.
//
//   node examples/steer.ts        (Node 22+; spawns `uv run muse-sdk serve`)
//
// The server is the SDK; this file is only a thin client. The same shape
// works from any language that can spawn a process and read lines.
import { spawn } from "node:child_process";
import { createInterface } from "node:readline";

const server = spawn("uv", ["run", "muse-sdk", "serve"], {
  stdio: ["pipe", "pipe", "inherit"],
});

let nextId = 1;
const pending = new Map<number, (msg: any) => void>();
const eventHandlers = new Map<string, (event: any) => void>();

createInterface({ input: server.stdout }).on("line", (line) => {
  const msg = JSON.parse(line);
  if (msg.method === "event") {
    eventHandlers.get(msg.params.turn_id)?.(msg.params.event);
  } else if (msg.id != null && pending.has(msg.id)) {
    pending.get(msg.id)!(msg);
    pending.delete(msg.id);
  }
});

function call(method: string, params: object = {}): Promise<any> {
  const id = nextId++;
  server.stdin.write(JSON.stringify({ id, method, params }) + "\n");
  return new Promise((resolve, reject) => {
    pending.set(id, (msg) =>
      msg.error ? reject(new Error(msg.error.message)) : resolve(msg.result),
    );
  });
}

const { thread_id } = await call("thread/start", { title: "ts steer demo" });
const { turn_id } = await call("turn/start", {
  thread_id,
  prompt:
    "Write a long, detailed essay about the history of bridges. " +
    "Take your time and be thorough.",
});

const done = new Promise<any>((resolve) => {
  eventHandlers.set(turn_id, (event) => {
    if (event.type === "message.delta") process.stdout.write(event.delta);
    if (event.type.startsWith("turn.")) console.log(`\n[${event.type}]`);
    if (["turn.completed", "turn.interrupted", "turn.failed"].includes(event.type))
      resolve(event.result);
  });
});

// The point of the exercise: redirect the agent while it is working.
setTimeout(async () => {
  await call("turn/steer", {
    turn_id,
    prompt:
      "Change of plan: stop the essay. Instead reply with exactly " +
      "one sentence about bridges.",
  });
  console.log("\n[steer sent]");
}, 8000);

const result = await done;
console.log(`\nfinal: ${result.final_response}`);
await call("shutdown");
server.kill();
