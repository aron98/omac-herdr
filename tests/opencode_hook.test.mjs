// Simulates OpenCode v1 and v2 plugin hosts around skill/herdr-bridge/hooks/opencode-herdr-bridge.js.
// Run: node --test tests/opencode_hook.test.mjs  (also run by tests/test_opencode_hook.py)
import { test } from "node:test";
import assert from "node:assert/strict";
import { fileURLToPath, pathToFileURL } from "node:url";
import path from "node:path";
import fs from "node:fs";
import os from "node:os";

const HOOK = path.join(path.dirname(fileURLToPath(import.meta.url)), "..", "skill", "herdr-bridge", "hooks",
  "opencode-herdr-bridge.js");
let n = 0;
async function load(env) {
  for (const k of ["OMAC_HERDR_BRIDGE_BASE", "OMAC_G_HERDR_BRIDGE_BASE", "OMAC_FACADE_TOKEN"]) delete process.env[k];
  Object.assign(process.env, env);
  const sent = [];
  globalThis.fetch = async (url, init) => { sent.push({ url, init, body: JSON.parse(init.body) }); return { ok: true }; };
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
