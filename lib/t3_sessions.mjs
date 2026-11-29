// T3 0.1.11's WebSocket RPC, for the two operations lib/t3_sessions.py needs when a run retires.
//   node t3_sessions.mjs PORT    < {"bearer": T3 session token, "ops": [OP, ...]}
// OP is {"op": "sessions", threadId} (orchestration.getThreadProjection) or {"op": "detach", threadId,
// providerSessionId, commandId} (orchestration.dispatchCommand with provider-session.detach, reason
// client-requested). Prints one JSON array, one answer per op, in order: {ok: true, sessions: [{id,
// providerInstanceId, status}]}, {ok: true, sequence}, or {ok: false, error: TAG}. Nothing else of T3's answers is
// printed: a projection holds the thread's messages, and answers and URLs can hold private account information.
// Exits 1, printing nothing, when an op is malformed or T3 cannot be reached; then no op after it is sent.
import { readFileSync } from "node:fs";

const [port] = process.argv.slice(2);
const origin = "http://127.0.0.1:" + port;
const TIMEOUT_MS = 20000;
const ID = /^[\x21-\x7e]{1,512}$/; // One word of printable ASCII, as T3 IDs are.

function command(op) {
  if (op?.op === "sessions" && ID.test(op.threadId ?? "")) {
    return ["orchestration.getThreadProjection", { threadId: op.threadId }];
  }
  if (op?.op === "detach" && [op.threadId, op.providerSessionId, op.commandId].every((v) => ID.test(v ?? ""))) {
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

async function main() {
  const { bearer, ops } = JSON.parse(readFileSync(0, "utf8"));
  if (typeof bearer !== "string" || !Array.isArray(ops)) throw new Error("malformed input");
  const requests = ops.map(command); // Every op is checked before anything is sent.
  const response = await fetch(origin + "/api/auth/websocket-ticket/rpc", {
    method: "POST", headers: { Authorization: "Bearer " + bearer }, redirect: "error",
  });
  if (!response.ok) throw new Error("session rejected");
  const { ticket } = await response.json();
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
  await Promise.race([new Promise((resolve) => { socket.onopen = resolve; }), closed]);
  try {
    const answers = [];
    for (const [index, [tag, payload]] of requests.entries()) {
      const id = String(index + 1);
      const replied = new Promise((resolve) => pending.set(id, resolve));
      socket.send(JSON.stringify({ _tag: "Request", id, tag, payload, headers: [] }));
      let timer;
      const exit = await Promise.race([
        replied,
        closed,
        new Promise((_, reject) => { timer = setTimeout(() => reject(new Error("timeout")), TIMEOUT_MS); }),
      ]).finally(() => clearTimeout(timer));
      pending.delete(id);
      answers.push(answer(ops[index], exit));
    }
    return answers;
  } finally {
    socket.close();
  }
}

main().then(
  (answers) => {
    console.log(JSON.stringify(answers));
    process.exit(0);
  },
  () => process.exit(1),
);
