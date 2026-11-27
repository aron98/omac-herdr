// SPIKE (Q9, variant B): opened by the relay with `herdr-app do mod.open --name omac-herdr-ask`.
// Reads the oldest pending request from the host state dir (never from terminal output),
// shows it, writes the answer file, closes. Local machine only.
import { View, div } from "gpui-kit";
import { v_flex, h_flex } from "gpui-base";
import { props, closeOverlay, exec, theme, checking, home, playSound } from "herdr";
import * as fs from "fs/promises";

const DIR = () => `${home()}/.local/state/omac-herdr/requests`;

export default class Ask extends View {
  init(_props, cx) {
    this.handle = cx.focus_handle();
    this.handle.focus();
    this.req = null;
    if (checking()) return;
    cx.spawn(async (cx) => {
      const names = (await fs.readdir(DIR())).filter((n) => /^[0-9a-f]{32}\.json$/.test(n));
      const pending = [];
      for (const n of names) {
        try { await fs.stat(`${DIR()}/${n}.answer`); } catch { pending.push(n); }
      }
      pending.sort();
      if (pending.length) {
        this.id = pending[0].slice(0, 32);
        this.req = JSON.parse(await fs.readFile(`${DIR()}/${pending[0]}`, "utf8"));
        playSound("blocked");
      }
      cx.notify();
    });
  }

  async answer(label) {
    closeOverlay(props().overlay);
    if (!this.id) return;
    const file = `${DIR()}/${this.id}.json.answer`;
    await exec("sh", ["-c", 'printf %s "$1" > "$2.tmp" && mv "$2.tmp" "$2"', "sh", label, file]);
  }

  render(cx) {
    const t = theme();
    const req = this.req;
    const labels = req?.labels ?? [];
    return v_flex().id("omac-ask").track_focus(this.handle)
      .on_key_down((e, cx) => {
        if (e.key === "enter") this.answer(req?.default ?? "");
        else if (e.key === "escape") this.answer("");
        else if (/^[1-9]$/.test(e.key) && labels[Number(e.key) - 1]) this.answer(labels[Number(e.key) - 1]);
        else return;
        cx.stop_propagation();
      })
      .size_full().p(16).gap(10).rounded(8).bg(t.popover).text_size(13)
      .child(div().text_size(15).font_semibold().text_color(t.foreground).child(req?.title ?? "omac: no decision waiting"))
      .child(div().text_color(t.dim).child(req ? `${req.harness ?? ""} · ${req.workdir ?? ""}` : ""))
      .child(div().text_color(t.muted).child(req?.text ?? ""))
      .child(v_flex().gap(4).children(labels.map((l, i) =>
        h_flex().id(`o${i}`).px(8).py(4).rounded(6).cursor_pointer().hover((s) => s.bg(t.hover))
          .text_color(l === req.default ? t.foreground : t.muted).on_click(() => this.answer(l))
          .child(`${i + 1}) ${l}${l === req.default ? "   (default)" : ""}`))))
      .child(div().text_size(11).text_color(t.dim).child("1-9 or click · Enter = default (deny) · Esc = cancel"));
  }
}
