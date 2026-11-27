// omac-herdr: report the OpenCode root session of this pane to the herdr-bridge sidecar.
// Installed into ~/.config/opencode/plugins by the omac-herdr "install skill" action.
// Runs inside the omac sandbox; it can only reach the sidecar through omac's facade,
// and the sidecar validates everything (it is untrusted by design, SPEC S7).
// Outside omac-herdr (no bridge address in the environment) it does nothing.
//
// Supports OpenCode v1 (`server` hooks) and v2 (`setup(ctx)` + ctx.event.subscribe), like
// omac's own omac-multidir plugin. Export ONLY the default object: v1 also discovers named
// exports and would initialize the hooks twice.

// omac names a skill's address OMAC_<MOUNT>_BASE for `omac start` and OMAC_G_<MOUNT>_BASE
// for a user-global skill in OpenCode; herdr-bridge is installed globally.
const BASE = process.env.OMAC_HERDR_BRIDGE_BASE || process.env.OMAC_G_HERDR_BRIDGE_BASE;
const TOKEN = process.env.OMAC_FACADE_TOKEN ?? "";

function createReporter() {
  let reported;
  return async function report(sessionID) {
    if (!BASE || typeof sessionID !== "string" || !sessionID || sessionID === reported) return;
    reported = sessionID;
    try {
      await fetch(`${BASE}/session`, {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-Omac-Facade-Token": TOKEN },
        body: JSON.stringify({ session_id: sessionID, harness: "opencode" }),
        signal: AbortSignal.timeout(3000),
      });
    } catch {
      reported = undefined; // retry on the next event
    }
  };
}

// The event shape differs between OpenCode versions: v1 and the v2 SDK put the session in
// `properties` (`info` has `parentID` for subagent sessions); the v2 runtime uses `data`.
function sessionFromEvent(event) {
  const type = event?.type;
  if (type !== "session.created" && type !== "session.updated" && type !== "session.moved") return null;
  const body = event.properties ?? event.data ?? {};
  const info = body.info ?? {};
  const id = info.id ?? body.sessionID;
  const parent = info.parentID ?? body.parentID;
  return typeof id === "string" ? { id, parent: parent ?? null, needsLookup: !body.info } : null;
}

const server = async () => {
  if (!BASE) return {};
  const report = createReporter();
  return {
    event: async ({ event }) => {
      const s = sessionFromEvent(event);
      if (s && !s.parent) await report(s.id);
    },
  };
};

export default {
  id: "omac-herdr.bridge",
  server,
  async setup(ctx) {
    if (!BASE) return;
    const report = createReporter();
    const controller = new AbortController();
    const isRoot = async (s) => {
      if (s.parent) return false;
      if (!s.needsLookup) return true;
      try {
        const info = await ctx.session.get({ sessionID: s.id });
        return !(info?.parentID ?? info?.parent?.id);
      } catch {
        return true; // cannot tell: report it; the sidecar only accepts valid ids for this pane
      }
    };
    const events = (async () => {
      try {
        for await (const event of ctx.event.subscribe({ signal: controller.signal })) {
          const s = sessionFromEvent(event);
          if (s && (await isRoot(s))) await report(s.id);
        }
      } catch {
        // subscription ended (unload); nothing to clean up
      }
    })();
    return async () => {
      controller.abort();
      await events;
    };
  },
};
