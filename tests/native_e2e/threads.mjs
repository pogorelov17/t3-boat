// What T3 0.1.11 shows for each thread, from its own projection (test harness only; runs in the coordinator).
//   node threads.mjs PORT THREAD... < bearer        one JSON object: {THREAD: summary, ...}
// A summary holds the thread's provider instance, its sessions (id, instance, status, lastError), its latest run's
// status, the assistant messages' texts and `banner`: the thread error T3's web client shows as the red banner,
// derived as T3 0.1.11 derives it (client-runtime threadExecution.ts deriveThreadStructureRuntime and
// shared orchestrationV2ThreadError.ts): the lastError of the thread's last session of its own provider instance,
// else the message of the latest run's root failure when that run failed; none when the thread never ran.
import { readFileSync } from "node:fs";

const [port, ...threads] = process.argv.slice(2);
const origin = "http://127.0.0.1:" + port;

function latestUnheldRun(runs) {
  let latest = null;
  for (const run of runs) {
    if (run.status === "queued" && run.queueHeld === true) continue;
    if (latest === null || run.ordinal > latest.ordinal) latest = run;
  }
  return latest;
}

function rootFailure(run, items) {
  if (run?.status !== "failed") return null;
  let latest = null;
  for (const item of items) {
    if (item.type !== "error" || item.status !== "failed" || item.runId !== run.id || item.nodeId !== run.rootNodeId) continue;
    if (latest === null || Date.parse(item.updatedAt) > Date.parse(latest.updatedAt)) latest = item;
  }
  return latest?.failure ?? null;
}

export function summary(projection) {
  const instance = projection.thread.providerInstanceId;
  const session = projection.providerSessions.findLast((s) => s.providerInstanceId === instance);
  const run = latestUnheldRun(projection.runs);
  const failure = rootFailure(run, projection.turnItems ?? []);
  return {
    instance,
    cwd: projection.thread.worktreePath,
    sessions: projection.providerSessions.map(({ id, providerInstanceId, status, lastError }) =>
      ({ id, providerInstanceId, status, lastError })),
    latestRun: run?.status ?? null,
    banner: run === null ? null : (session?.lastError ?? failure?.message ?? null),
    assistant: projection.messages.filter((m) => m.role === "assistant").map((m) => m.text),
  };
}

async function main() {
  const bearer = readFileSync(0, "utf8").trim();
  const response = await fetch(origin + "/api/auth/websocket-ticket/rpc", {
    method: "POST", headers: { Authorization: "Bearer " + bearer }, redirect: "error" });
  if (!response.ok) throw new Error("session rejected");
  const { ticket } = await response.json();
  const url = new URL("/ws", origin);
  url.protocol = "ws:";
  url.searchParams.set("wsTicket", ticket);
  url.searchParams.set("orchestrationProtocol", "2");
  const socket = new WebSocket(url);
  await new Promise((ok, fail) => { socket.onopen = ok; socket.onerror = fail; });
  const out = {};
  try {
    for (const [index, threadId] of threads.entries()) {
      const id = String(index + 1);
      const exit = await new Promise((ok, fail) => {
        const timer = setTimeout(() => fail(new Error("timeout")), 20000);
        socket.onmessage = ({ data }) => {
          const reply = JSON.parse(data);
          if (reply._tag === "Exit" && reply.requestId === id) { clearTimeout(timer); ok(reply.exit); }
        };
        socket.send(JSON.stringify({ _tag: "Request", id, tag: "orchestration.getThreadProjection",
          payload: { threadId }, headers: [] }));
      });
      out[threadId] = exit._tag === "Success" ? summary(exit.value) : { error: "projection not available" };
    }
  } finally {
    socket.close();
  }
  console.log(JSON.stringify(out));
}

main().then(() => process.exit(0), (error) => { console.error(String(error).slice(0, 200)); process.exit(1); });
