// omac-herdr: report the OpenCode root session of this pane to the herdr-bridge sidecar, and
// apply the model chosen with `omac-herdr start opencode --model/--effort` (SPEC §4.1 step 5a).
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

// The model chosen at start (spike S7): the launcher validates it and hands it to the sidecar
// (env_passthrough); we fetch it from GET /launch, check it again and set it on the primary
// agents. Same rules as core.validate_model / validate_effort. Any problem: OpenCode's default.
const MODEL_RE = /^[A-Za-z0-9][A-Za-z0-9._/:@-]{0,127}$/;
const VARIANT_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,31}$/;
const EFFORTS = new Set(["none", "minimal", "low", "medium", "high", "xhigh", "max"]);
const LAUNCH_TIMEOUT_MS = 1500;

// {model: "provider/model[#variant]", effort} -> {providerID, id, variant?} or null.
function modelRef(launch) {
  const model = launch?.model;
  if (typeof model !== "string") return null;
  const hash = model.indexOf("#");
  const base = hash === -1 ? model : model.slice(0, hash);
  const variant = hash === -1 ? undefined : model.slice(hash + 1);
  const slash = base.indexOf("/");
  if (!MODEL_RE.test(base) || slash <= 0 || slash === base.length - 1 || base[slash + 1] === "/") return null;
  if (variant !== undefined && !VARIANT_RE.test(variant)) return null;
  const effort = typeof launch.effort === "string" && EFFORTS.has(launch.effort) ? launch.effort : undefined;
  const chosen = variant ?? effort;
  return { providerID: base.slice(0, slash), id: base.slice(slash + 1), ...(chosen ? { variant: chosen } : {}) };
}

async function fetchLaunch() {
  try {
    const res = await fetch(`${BASE}/launch`, {
      headers: { "X-Omac-Facade-Token": TOKEN },
      signal: AbortSignal.timeout(LAUNCH_TIMEOUT_MS),
    });
    return res?.ok ? await res.json() : null;
  } catch {
    return null; // no sidecar, an older one without /launch, or too slow: OpenCode's default
  }
}

// OpenCode serves its agents before an async setup() resolves and the TUI picks up the change
// live (checked with v2.3.2), so keep this short: a prompt sent before it finishes uses the
// default model. Visible primary agents only (build, plan, ...: the ones Shift+Tab cycles
// through); hidden ones (title, summary, compaction) and subagents keep their own model.
async function pinModel(ctx) {
  const ref = modelRef(await fetchLaunch());
  if (!ref) return undefined;
  try {
    return await ctx.agent.transform((t) => {
      try {
        for (const agent of t.list()) {
          if (agent?.mode !== "primary" || agent.hidden) continue;
          t.update(agent.id, (a) => { a.model = { ...ref }; });
        }
      } catch {
        // an agent API we don't know: leave the agents as they are
      }
    });
  } catch {
    return undefined;
  }
}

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
    const pinned = await pinModel(ctx);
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
      try {
        await pinned?.dispose?.();
      } catch {
        // unloading anyway
      }
    };
  },
};
