// The provider registry rows of the native runs' instances (`boat-…`), as T3 last refreshed them: read with
// server.getConfig, which starts no provider and no refresh (test harness only). Prints only redacted fields per
// row: instanceId, enabled, status, auth status and the number of models; never a message, path, account or URL.
import { readFileSync } from "node:fs";

const [port] = process.argv.slice(2);
const origin = "http://127.0.0.1:" + port;

async function config() {
  const bearer = readFileSync(0, "utf8").trim();
  const response = await fetch(origin + "/api/auth/websocket-ticket/rpc", {
    method: "POST",
    headers: { Authorization: "Bearer " + bearer },
    redirect: "error",
  });
  if (!response.ok) throw new Error("session rejected");
  const { ticket } = await response.json();
  const url = new URL("/ws", origin);
  url.protocol = "ws:";
  url.searchParams.set("wsTicket", ticket);
  url.searchParams.set("orchestrationProtocol", "2");
  const socket = new WebSocket(url);
  try {
    return await new Promise((resolve, reject) => {
      const timer = setTimeout(() => reject(new Error("timed out")), 20000);
      socket.onopen = () => socket.send(JSON.stringify({
        _tag: "Request", id: "1", tag: "server.getConfig", headers: [], payload: {},
      }));
      socket.onerror = socket.onclose = () => reject(new Error("socket closed"));
      socket.onmessage = ({ data }) => {
        try {
          const reply = JSON.parse(data);
          if (reply._tag !== "Exit" || reply.requestId !== "1") return;
          clearTimeout(timer);
          if (reply.exit._tag !== "Success") throw new Error("getConfig failed");
          resolve(reply.exit.value);
        } catch (error) {
          reject(error);
        }
      };
    });
  } finally {
    socket.close();
  }
}

try {
  const value = await config();
  const rows = (Array.isArray(value?.providers) ? value.providers : [])
    .filter((row) => typeof row?.instanceId === "string" && row.instanceId.startsWith("boat-"))
    .map((row) => ({
      instanceId: row.instanceId,
      enabled: row.enabled === true,
      status: typeof row.status === "string" ? row.status : null,
      auth: typeof row.auth?.status === "string" ? row.auth.status : null,
      models: Array.isArray(row.models) ? row.models.length : null,
    }));
  console.log(JSON.stringify({ providersListed: Array.isArray(value?.providers), rows }));
} catch {
  // Server responses and connection URLs can include private account information.
  process.exitCode = 1;
}
