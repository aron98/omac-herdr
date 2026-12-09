// Simulates OpenCode v1 and v2 plugin hosts around skill/omac-herdr/hooks/opencode-herdr-bridge.js.
// Run: node --test tests/opencode_hook.test.mjs  (also run by tests/test_opencode_hook.py)
import { test } from "node:test";
import assert from "node:assert/strict";
import { fileURLToPath, pathToFileURL } from "node:url";
import path from "node:path";
import fs from "node:fs";
import os from "node:os";

const HOOK = path.join(path.dirname(fileURLToPath(import.meta.url)), "..", "skill", "omac-herdr", "hooks",
  "opencode-herdr-bridge.js");
let n = 0;
async function load(env) {
  for (const k of ["OMAC_HERDR_BRIDGE_BASE", "OMAC_G_HERDR_BRIDGE_BASE", "OMAC_FACADE_TOKEN"]) delete process.env[k];
  Object.assign(process.env, env);
  const sent = [];
  globalThis.fetch = async (url, init) => {
    if (url.endsWith("/launch")) return { ok: true, json: async () => ({ model: null, effort: null }) };
    sent.push({ url, init, body: JSON.parse(init.body) });
    return { ok: true };
  };
  // Load a .mjs copy: older Node (e.g. 18 in Ubuntu 24.04) treats a bare .js file as CommonJS.
  // OpenCode uses its own loader, so this only concerns the test.
  const copy = path.join(fs.mkdtempSync(path.join(os.tmpdir(), "omac-hook-")), `hook-${n++}.mjs`);
  fs.copyFileSync(HOOK, copy);
  const mod = await import(pathToFileURL(copy).href);                // fresh module: BASE is read at load
  return { mod, sent };
}

test("only a default export (v1 would run named exports as plugins)", async () => {
  const { mod } = await load({ OMAC_G_HERDR_BRIDGE_BASE: "http://127.0.0.1:1/herdr-bridge" });
  assert.deepEqual(Object.keys(mod), ["default"]);
});

test("v1: reports root sessions once, skips subagents, uses the global-skill address", async () => {
  const { mod, sent } = await load({ OMAC_G_HERDR_BRIDGE_BASE: "http://127.0.0.1:1/herdr-bridge", OMAC_FACADE_TOKEN: "tok" });
  const hooks = await mod.default.server({});
  await hooks.event({ event: { type: "session.created", properties: { info: { id: "ses_root" } } } });
  await hooks.event({ event: { type: "session.updated", properties: { info: { id: "ses_root" } } } });
  await hooks.event({ event: { type: "session.created", properties: { info: { id: "ses_child", parentID: "ses_root" } } } });
  await hooks.event({ event: { type: "message.updated", properties: {} } });
  assert.equal(sent.length, 1);
  assert.equal(sent[0].url, "http://127.0.0.1:1/herdr-bridge/session");
  assert.deepEqual(sent[0].body, { session_id: "ses_root", harness: "opencode" });
  assert.equal(sent[0].init.headers["X-Omac-Facade-Token"], "tok");
});

test("v2: subscribes to events, both event shapes, checks parents via ctx.session.get", async () => {
  const { mod, sent } = await load({ OMAC_HERDR_BRIDGE_BASE: "http://127.0.0.1:2/herdr-bridge" });
  const events = [
    { type: "session.created", data: { sessionID: "ses_child2" } },                 // runtime shape, a subagent
    { type: "session.created", data: { sessionID: "ses_v2root" } },                 // runtime shape, root
    { type: "session.updated", properties: { sessionID: "ses_other", info: { id: "ses_other", parentID: "x" } } },
  ];
  const ctx = {
    event: { subscribe: () => (async function* () { for (const e of events) yield e; })() },
    session: { get: async ({ sessionID }) => (sessionID === "ses_child2" ? { parentID: "ses_v2root" } : {}) },
  };
  const dispose = await mod.default.setup(ctx);
  await dispose();
  assert.deepEqual(sent.map((s) => s.body.session_id), ["ses_v2root"]);
});

test("outside omac-herdr: no address, no hooks, no requests", async () => {
  const { mod, sent } = await load({});
  assert.deepEqual(await mod.default.server({}), {});
  assert.equal(await mod.default.setup({ event: { subscribe: () => { throw new Error("must not subscribe"); } } }), undefined);
  assert.equal(sent.length, 0);
});

test("a failed request is retried on the next event", async () => {
  const { mod, sent } = await load({ OMAC_HERDR_BRIDGE_BASE: "http://127.0.0.1:3/herdr-bridge" });
  let fail = true;
  globalThis.fetch = async (url, init) => { if (fail) { fail = false; throw new Error("down"); } sent.push(JSON.parse(init.body)); };
  const hooks = await mod.default.server({});
  const e = { event: { type: "session.created", properties: { info: { id: "ses_r" } } } };
  await hooks.event(e);
  await hooks.event(e);
  assert.deepEqual(sent.map((b) => b.session_id), ["ses_r"]);
});

// ---- the model chosen with `omac-herdr start opencode --model/--effort` (GET /launch, spike S7)

const AGENTS = [
  { id: "build", mode: "primary", hidden: false },
  { id: "plan", mode: "primary", hidden: false, model: { providerID: "x", id: "own" } },
  { id: "general", mode: "subagent", hidden: false },
  { id: "explore", mode: "subagent", hidden: false, model: { providerID: "x", id: "sub" } },
  { id: "title", mode: "primary", hidden: true },
  { id: "compaction", mode: "primary", hidden: true },
];

// A v2 ctx whose agent.transform applies the callback to a copy of AGENTS, like OpenCode does.
function v2ctx({ transform } = {}) {
  const agents = structuredClone(AGENTS);
  const disposed = [];
  const ctx = {
    event: { subscribe: () => (async function* () {})() },
    session: { get: async () => ({}) },
    agent: {
      transform: transform ?? (async (cb) => {
        cb({
          list: () => agents,
          update: (id, fn) => fn(agents.find((a) => a.id === id)),
        });
        return { dispose: async () => disposed.push(true) };
      }),
    },
  };
  return { ctx, agents, disposed };
}

function launchFetch(response, calls = []) {
  return async (url, init) => {
    calls.push({ url, init });
    if (!url.endsWith("/launch")) return { ok: true };
    return typeof response === "function" ? response(init) : response;
  };
}

const BASE_ENV = { OMAC_HERDR_BRIDGE_BASE: "http://127.0.0.1:4/herdr-bridge", OMAC_FACADE_TOKEN: "tok" };
const models = (agents) => Object.fromEntries(agents.map((a) => [a.id, a.model ?? null]));

test("v2: sets the chosen model and effort on the visible primary agents only", async () => {
  const { mod } = await load(BASE_ENV);
  const calls = [];
  globalThis.fetch = launchFetch({ ok: true, json: async () => ({ model: "prov/org/m-1", effort: "high" }) }, calls);
  const { ctx, agents, disposed } = v2ctx();
  const dispose = await mod.default.setup(ctx);
  const ref = { providerID: "prov", id: "org/m-1", variant: "high" };
  assert.deepEqual(models(agents), {
    build: ref, plan: ref, general: null, explore: { providerID: "x", id: "sub" }, title: null, compaction: null,
  });
  assert.equal(calls[0].url, "http://127.0.0.1:4/herdr-bridge/launch");
  assert.equal(calls[0].init.headers["X-Omac-Facade-Token"], "tok");
  assert.ok(calls[0].init.signal, "the request has a timeout");
  await dispose();
  assert.deepEqual(disposed, [true]);
});

test("v2: a #variant in the model is used; no variant without effort", async () => {
  for (const [launch, ref] of [
    [{ model: "p/m#max", effort: null }, { providerID: "p", id: "m", variant: "max" }],
    [{ model: "p/m#max", effort: "low" }, { providerID: "p", id: "m", variant: "max" }],
    [{ model: "p/m", effort: null }, { providerID: "p", id: "m" }],
    [{ model: "p/m", effort: "ultra" }, { providerID: "p", id: "m" }],
  ]) {
    const { mod } = await load(BASE_ENV);
    globalThis.fetch = launchFetch({ ok: true, json: async () => launch });
    const { ctx, agents } = v2ctx();
    await mod.default.setup(ctx);
    assert.deepEqual(agents.find((a) => a.id === "build").model, ref, JSON.stringify(launch));
  }
});

test("v2: no model, a bad model, or no sidecar: OpenCode's default, and setup still succeeds", async () => {
  const cases = [
    { ok: true, json: async () => ({ model: null, effort: "high" }) },
    { ok: true, json: async () => ({ model: "opus", effort: null }) },            // no provider
    { ok: true, json: async () => ({ model: "-p/m", effort: null }) },
    { ok: true, json: async () => ({ model: "p//m", effort: null }) },
    { ok: true, json: async () => ({ model: "p/m#bad variant", effort: null }) },
    { ok: true, json: async () => ({ model: ["p/m"], effort: null }) },
    { ok: true, json: async () => null },
    { ok: true, json: async () => { throw new SyntaxError("not JSON"); } },
    { ok: false, status: 404, json: async () => ({ model: "p/m" }) },             // an older sidecar
    () => { throw new TypeError("fetch failed"); },                               // sidecar unreachable
  ];
  for (const [i, response] of cases.entries()) {
    const { mod } = await load(BASE_ENV);
    globalThis.fetch = launchFetch(response);
    const { ctx, agents } = v2ctx({ transform: async () => assert.fail(`case ${i}: must not transform`) });
    const dispose = await mod.default.setup(ctx);
    assert.equal(typeof dispose, "function", `case ${i}`);
    assert.deepEqual(models(agents), models(AGENTS), `case ${i}`);
    await dispose();
  }
});

test("v2: a slow sidecar times out quickly and setup goes on", async () => {
  const { mod } = await load(BASE_ENV);
  // A real request keeps the event loop alive; AbortSignal.timeout's timer doesn't (Node 22 would
  // end the test run while we wait), so the fake request holds a timer until it is aborted.
  globalThis.fetch = launchFetch((init) => new Promise((_, reject) => {
    const alive = setTimeout(() => {}, 10_000);
    init.signal.addEventListener("abort", () => { clearTimeout(alive); reject(init.signal.reason); });
  }));
  const { ctx, agents } = v2ctx();
  const t0 = Date.now();
  const dispose = await mod.default.setup(ctx);
  const took = Date.now() - t0;
  assert.ok(took >= 1000 && took < 2500, `took ${took} ms`);
  assert.deepEqual(models(agents), models(AGENTS));
  await dispose();
});

test("v2: errors from OpenCode's agent API never break the plugin", async () => {
  const launch = { ok: true, json: async () => ({ model: "p/m", effort: null }) };
  const variants = [
    { transform: async () => { throw new Error("transform rejected"); } },
    { transform: () => { throw new Error("transform threw"); } },
    { transform: async (cb) => { cb({ list: () => { throw new Error("list"); }, update: () => {} }); return {}; } },
    { transform: async (cb) => { cb({ list: () => AGENTS, update: () => { throw new Error("update"); } }); } },
    { transform: async () => ({ dispose: async () => { throw new Error("dispose"); } }) },
  ];
  for (const [i, opts] of variants.entries()) {
    const { mod, sent } = await load(BASE_ENV);
    globalThis.fetch = launchFetch(launch);
    const { ctx } = v2ctx(opts);
    const dispose = await mod.default.setup(ctx);
    await dispose();
    assert.equal(sent.length, 0, `case ${i}`);
  }
  const { mod } = await load(BASE_ENV);                 // a ctx without the agent domain at all
  globalThis.fetch = launchFetch(launch);
  const { ctx } = v2ctx();
  delete ctx.agent;
  await (await mod.default.setup(ctx))();
});

test("v2: sessions are still reported when a model is set", async () => {
  const { mod, sent } = await load(BASE_ENV);
  const reported = [];
  globalThis.fetch = async (url, init) => {
    if (url.endsWith("/launch")) return { ok: true, json: async () => ({ model: "p/m", effort: null }) };
    reported.push(JSON.parse(init.body).session_id);
    return { ok: true };
  };
  const { ctx } = v2ctx();
  ctx.event.subscribe = () => (async function* () { yield { type: "session.created", data: { sessionID: "ses_m1" } }; })();
  const dispose = await mod.default.setup(ctx);
  await dispose();
  assert.deepEqual(reported, ["ses_m1"]);
  assert.equal(sent.length, 0);
});
