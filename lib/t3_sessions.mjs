// T3 0.1.11's WebSocket RPC, for the two operations lib/t3_sessions.py needs when a run retires.
//   node t3_sessions.mjs PORT    < {"bearer": T3 session token, "ops": [OP, ...], "budgetMs": MS (optional)}
// OP is {"op": "sessions", threadId} (orchestration.getThreadProjection) or {"op": "detach", threadId,
// providerSessionId, commandId} (orchestration.dispatchCommand with provider-session.detach, reason
// client-requested). Prints one JSON array, one answer per op, in order: {ok: true, sessions: [{id,
// providerInstanceId, status}]}, {ok: true, sequence}, or {ok: false, error: TAG}. Nothing else of T3's answers is
// printed: a projection holds the thread's messages, and answers and URLs can hold private account information.
// Everything it does ends within budgetMs: an op it had no time left to send is answered {ok: false, error:
// "NotSent"}; one that T3 did not answer in time, or before the socket closed, {ok: false, error: "NoAnswer"} (it may
// still have been carried out), and no op after it is sent. Exits 1, printing nothing, when an op is malformed or T3
// cannot be reached; then no op is sent.
import { readFileSync } from "node:fs";

const [port] = process.argv.slice(2);
const origin = "http://127.0.0.1:" + port;
const TIMEOUT_MS = 20000;

// An ID as T3 0.1.11 takes it (TrimmedNonEmptyString): a non-blank string that trimming leaves as it is, of any
// length (a child's thread ID holds its delegate_task clientRequestId percent-encoded twice), in valid Unicode.
const isId = (v) => typeof v === "string" && v.length > 0 && v.trim() === v && v.isWellFormed();

function command(op) {
  if (op?.op === "sessions" && isId(op.threadId)) {
    return ["orchestration.getThreadProjection", { threadId: op.threadId }];
  }
  if (op?.op === "detach" && [op.threadId, op.providerSessionId, op.commandId].every(isId)) {
    return ["orchestration.dispatchCommand", {
      type: "provider-session.detach", commandId: op.commandId, threadId: op.threadId,
      providerSessionId: op.providerSessionId, reason: "client-requested",
    }];
  }
  throw new Error("malformed op");
}

function failureTag(exit) {
  const tag = exit?.cause?.error?._tag ?? exit?.cause?._tag;
  return typeof tag === "string" && /^[A-Za-z0-9]{1,80}$/.test(tag) ? tag : "Failure";
}

function answer(op, exit) {
  if (exit?._tag !== "Success") return { ok: false, error: failureTag(exit) };
  if (op.op === "detach") {
    const sequence = exit.value?.sequence;
    return Number.isInteger(sequence) ? { ok: true, sequence } : { ok: false, error: "UnexpectedAnswer" };
  }
  const sessions = exit.value?.providerSessions;
  if (!Array.isArray(sessions)) return { ok: false, error: "UnexpectedAnswer" };
  return {
    ok: true,
    sessions: sessions.filter((s) => typeof s?.id === "string").map((s) => ({
      id: s.id,
      providerInstanceId: typeof s.providerInstanceId === "string" ? s.providerInstanceId : null,
      status: typeof s.status === "string" ? s.status : null,
    })),
  };
}

function within(ms, promise) {
  let timer;
  return Promise.race([
    promise,
    new Promise((_, reject) => { timer = setTimeout(() => reject(new Error("timeout")), Math.max(0, ms)); }),
  ]).finally(() => clearTimeout(timer));
}

async function main() {
  const { bearer, ops, budgetMs } = JSON.parse(readFileSync(0, "utf8"));
  if (typeof bearer !== "string" || !Array.isArray(ops)) throw new Error("malformed input");
  if (budgetMs !== undefined && !(Number.isFinite(budgetMs) && budgetMs >= 0)) throw new Error("malformed input");
  const deadline = performance.now() + (budgetMs ?? Infinity);
  const left = () => Math.min(TIMEOUT_MS, deadline - performance.now());
  const requests = ops.map(command); // Every op is checked before anything is sent.
  if (left() <= 0) throw new Error("no time left");
  const response = await fetch(origin + "/api/auth/websocket-ticket/rpc", {
    method: "POST", headers: { Authorization: "Bearer " + bearer }, redirect: "error",
    signal: AbortSignal.timeout(Math.floor(left())),
  });
  if (!response.ok) throw new Error("session rejected");
  const { ticket } = await within(left(), response.json());
  const url = new URL("/ws", origin);
  url.protocol = "ws:";
  url.searchParams.set("wsTicket", ticket);
  url.searchParams.set("orchestrationProtocol", "2");
  const socket = new WebSocket(url);
  const pending = new Map();
  const closed = new Promise((_, reject) => {
    socket.onerror = socket.onclose = () => reject(new Error("socket closed"));
  });
  closed.catch(() => {});
  socket.onmessage = ({ data }) => {
    let reply;
    try {
      reply = JSON.parse(data);
    } catch {
      return;
    }
    if (reply?._tag === "Exit" && pending.has(reply.requestId)) pending.get(reply.requestId)(reply.exit);
  };
  try {
    await within(left(), Promise.race([new Promise((resolve) => { socket.onopen = resolve; }), closed]));
    const answers = [];
    for (const [index, [tag, payload]] of requests.entries()) {
      if (left() <= 0) break; // No time left: this op and the ones after it are not sent.
      const id = String(index + 1);
      const replied = new Promise((resolve) => pending.set(id, resolve));
      let exit;
      try {
        socket.send(JSON.stringify({ _tag: "Request", id, tag, payload, headers: [] }));
        exit = await within(left(), Promise.race([replied, closed]));
      } catch {
        answers.push({ ok: false, error: "NoAnswer" });
        break;
      } finally {
        pending.delete(id);
      }
      answers.push(answer(ops[index], exit));
    }
    while (answers.length < ops.length) answers.push({ ok: false, error: "NotSent" });
    return answers;
  } finally {
    socket.close();
  }
}

main().then(
  (answers) => {
    process.stdout.write(JSON.stringify(answers) + "\n", (error) => process.exit(error ? 1 : 0));
  },
  () => process.exit(1),
);
