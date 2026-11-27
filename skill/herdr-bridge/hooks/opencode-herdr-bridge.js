// omac-herdr: report the OpenCode root session of this pane to the herdr-bridge sidecar.
// Installed into ~/.config/opencode/plugins by the omac-herdr "install skill" action.
// Runs inside the omac sandbox; it can only reach the sidecar through omac's facade,
// and the sidecar validates everything (it is untrusted by design, SPEC S7).
// Outside omac-herdr (no OMAC_HERDR_BRIDGE_BASE) it does nothing.

const BASE = process.env.OMAC_HERDR_BRIDGE_BASE;
const TOKEN = process.env.OMAC_FACADE_TOKEN;

let reported;

async function report(sessionID) {
  if (!BASE || !sessionID || sessionID === reported) return;
  reported = sessionID;
  try {
    await fetch(`${BASE}/session`, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Omac-Facade-Token": TOKEN ?? "" },
      body: JSON.stringify({ session_id: sessionID, harness: "opencode" }),
      signal: AbortSignal.timeout(3000),
    });
  } catch {
    reported = undefined; // retry on the next event
  }
}

export const OmacHerdrBridge = async () => {
  if (!BASE) return {};
  return {
    event: async ({ event }) => {
      const info = event?.properties?.info;
      // Root sessions only: subagent sessions have a parentID.
      if ((event?.type === "session.created" || event?.type === "session.updated") && info?.id && !info.parentID) {
        await report(info.id);
      }
    },
    "chat.message": async ({ sessionID }) => report(sessionID),
  };
};

export default { id: "omac-herdr.bridge", server: OmacHerdrBridge, setup() {} };
