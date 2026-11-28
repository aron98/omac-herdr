// omac-herdr: answer one omac sandbox decision (SPEC §12.4).
//
// Opened by the omac-herdr relay with `herdr-app do mod.open --name omac-herdr`.
// Shows the OLDEST unanswered request from the host state dir and writes the answer
// file the relay waits for. Requests are read only from that dir (not readable from
// the sandbox), never from terminal output, labels or anything an agent can print.
// @STATE_DIR@ is filled in by the installer (plugin/install_core.py).
import { View, div } from "gpui-kit";
import { v_flex, h_flex } from "gpui-base";
import { props, closeOverlay, exec, theme, checking, playSound } from "herdr";
import * as fs from "fs/promises";

const DIR = "@STATE_DIR@/requests";
const KEYS = "123456789abcdefghijklmnoprstuvwxyz";   // no "q": that cancels
const NAME = /^[0-9a-f]{32}\.json$/;

function valid(req) {
  return req && req.frontend === "core" && typeof req.title === "string" && Array.isArray(req.labels)
    && req.labels.length > 0 && req.labels.length <= 20 && req.labels.every((l) => typeof l === "string")
    && typeof req.created === "number";
}

async function oldestPending() {
  let names = [];
  try { names = (await fs.readdir(DIR)).filter((n) => NAME.test(n)); } catch { return null; }
  const pending = [];
  for (const n of names) {
    if (await fs.exists(`${DIR}/${n}.answer`)) continue;              // answered, relay not done yet
    try {
      const req = JSON.parse(await fs.readFile(`${DIR}/${n}`, "utf8"));
      if (valid(req)) pending.push({ id: n.slice(0, 32), req });
    } catch { /* being written or gone */ }
  }
  pending.sort((a, b) => a.req.created - b.req.created);
  return pending[0] ?? null;
}

// Two ways it shows up:
//  - as a pane in the waiting agent's own tab (props.request = one request id), split there
//    by the relay, which also closes it: nothing else in the app is blocked;
//  - as the app-wide dialog (props.overlay) for agents without a pane: oldest request first.
async function load(id) {
  try {
    const req = JSON.parse(await fs.readFile(`${DIR}/${id}.json`, "utf8"));
    return valid(req) && !(await fs.exists(`${DIR}/${id}.json.answer`)) ? { id, req } : null;
  } catch { return null; }
}

export default class Ask extends View {
  init(_props, cx) {
    this.handle = cx.focus_handle();
    this.pane = typeof props()?.request === "string" && /^[0-9a-f]{32}$/.test(props().request);
    if (!this.pane) this.handle.focus();      // the in-tab pane never takes the keyboard by itself
    this.item = null;
    this.loaded = false;
    this.answered = null;
    if (checking()) return;
    this.next(cx);
    // A request disappears when its relay finishes or omac times out (the relay/reaper delete it).
    // Never leave a stale dialog open: the relay only opens the dialog when none is showing.
    cx.timer.every(1000, (cx) => {
      if (!this.item || this.busy) return;
      cx.notify();                                      // the countdown (a clock: data, once a second)
      const id = this.item.id;
      cx.spawn(async (cx) => {
        if (!(await fs.exists(`${DIR}/${id}.json`))) this.next(cx);
      });
    });
  }

  // Pane: its one request (the relay closes the pane). Dialog: the oldest pending one,
  // or close when nothing is left.
  next(cx) {
    cx.spawn(async (cx) => {
      const previous = this.item?.id;
      this.item = this.pane ? await load(props().request) : await oldestPending();
      this.loaded = true;
      if (!this.item) {
        if (!this.pane) closeOverlay(props().overlay);
        cx.notify();
        return;
      }
      if (this.item.id !== previous) { playSound("blocked"); this.selected = null; }
      cx.notify();
    });
  }

  answer(label, cx) {
    if (!this.item || this.busy) return;
    const id = this.item.id;
    this.busy = true;
    cx.spawn(async (cx) => {
      if (await fs.exists(`${DIR}/${id}.json`)) {     // expired meanwhile: write nothing
        // Atomic: the relay must never read a half-written answer. (Mods may only write under
        // ~/.config/herdr-app, so the answer goes through `exec`.)
        const r = await exec("sh", ["-c", 'printf %s "$1" > "$2.tmp" && mv "$2.tmp" "$2"', "sh", label,
                                    `${DIR}/${id}.json.answer`]);
        if (r.code !== 0) console.log(`omac-herdr: could not write answer: ${r.stderr}`);
        else this.answered = label || "Cancelled (deny)";
      }
      this.busy = false;
      this.next(cx);
    });
  }

  countdown(t) {
    const deadline = this.item?.req?.deadline;
    if (typeof deadline !== "number") return div();
    const left = Math.max(0, Math.round(deadline - Date.now() / 1000));
    const color = left <= 10 ? t.blocked : left <= 30 ? t.working : t.dim;
    return div().text_size(12).font_semibold().text_color(color).child(`⏱ denied in ${left} s`);
  }

  render(cx) {
    const t = theme();
    const req = this.item?.req;
    const labels = req?.labels ?? [];
    const where = req ? [req.harness, req.workdir].filter(Boolean).join(" · ") : "";
    return v_flex().id("omac-ask").track_focus(this.handle)
      .on_key_down((e, cx) => {
        if (!req) return;
        // Keys select, Enter confirms (a stray key never answers); a click answers directly.
        const index = e.key.length === 1 ? KEYS.indexOf(e.key.toLowerCase()) : -1;
        if (e.key === "enter") this.answer(this.selected ?? req.default ?? "", cx);
        else if (e.key === "escape" || e.key === "q") this.answer("", cx);
        else if (index >= 0 && labels[index]) { this.selected = labels[index]; cx.notify(); }
        else return;
        cx.stop_propagation();
      })
      .size_full().min_h(0).p(16).gap(10).rounded(8).bg(t.popover).text_size(13)
      .child(h_flex().items_center()
        .child(div().flex_1().text_size(15).font_semibold().text_color(t.foreground)
          .child(req?.title ?? (this.answered ? `Answered: ${this.answered}` : this.loaded ? "omac: no decision waiting" : "omac")))
        .child(div().text_size(11).text_color(t.dim).child("omac sandbox")))
      .child(h_flex().gap(10)
        .child(div().flex_1().text_color(t.dim).child(where))
        .child(this.countdown(t)))
      .child(div().flex_1().min_h(0).overflow_y_scrollbar().text_color(t.muted).child(req?.text ?? ""))
      .child(v_flex().gap(2).children(labels.map((l, i) =>
        h_flex().id(`o${i}`).px(8).py(4).rounded(6).cursor_pointer().hover((s) => s.bg(t.hover))
          .when(l === this.selected, (s) => s.bg(t.selected))
          .text_color(l === req.default || l === this.selected ? t.foreground : t.muted)
          .on_click((_e, cx) => this.answer(l, cx))
          .child(`${KEYS[i] ?? " "}) ${l}${l === req.default ? "   (default)" : ""}`))))
      .child(div().text_size(11).text_color(t.dim).child("Click, or press its key and Enter · Enter alone = default (deny) · Esc/q = cancel (deny)"));
  }
}
