// The main demo: a refund conversation, the two providers, and the ledger, all driven by live events.
import { $, esc, ms, n, paise, prov, stream } from "./ui.js";

const TOOL = { get_order: "looked up the order", check_refund: "checked the refund policy", issue_refund: "issued the refund", escalate: "passed it to a person" };

export function mount(root, { before = "My biryani was cold. Please refund it." } = {}) {
  root.className = "stage";
  root.innerHTML = `
    <div class="panel chat" aria-live="polite"></div>
    <div class="panel"><div class="grid-net">
        <div class="gw">Tomato gateway</div>
        <svg class="wires" viewBox="0 0 100 100" preserveAspectRatio="none" aria-hidden="true">
          <path data-w="gemini" d="M0 50 C50 50 50 23 100 23"/><path data-w="groq" d="M0 50 C50 50 50 77 100 77"/></svg>
        <div class="provs">${["gemini", "groq"].map(p => `<div class="prov" data-p="${p}"><b>${prov(p)}</b><span class="chip ok">Ready</span></div>`).join("")}</div>
      </div><ol class="steps" aria-live="polite"></ol></div>
    <div class="bill"><h3>Refund ledger</h3><div class="body"></div></div>`;
  const chat = $(".chat", root), steps = $(".steps", root), bill = $(".bill .body", root);
  const wire = p => $(`[data-w=${p}]`, root), box = p => $(`[data-p=${p}]`, root);
  const chip = (p, cls, text) => { const c = $(".chip", box(p)); c.className = "chip " + cls; c.textContent = text; };
  const say = (who, text, meta) => { $(".typing", chat)?.remove(); chat.insertAdjacentHTML("beforeend", `<div class="msg ${who}">${esc(text)}${meta ? `<span class="meta">${esc(meta)}</span>` : ""}</div>`); };
  const think = () => { if (!$(".typing", chat)) chat.insertAdjacentHTML("beforeend", `<div class="msg it typing" role="status" aria-label="Working"><i></i><i></i><i></i></div>`); };
  const step = (cls, text, right = "") => steps.insertAdjacentHTML("beforeend", `<li class="${cls}"><span>${esc(text)}</span><span class="num">${esc(right)}</span></li>`);
  const empty = () => { bill.innerHTML = `<p class="soft" style="text-align:center;padding:26px 0">No refunds yet</p>`; };

  function reset() {
    chat.innerHTML = steps.innerHTML = "";
    for (const p of ["gemini", "groq"]) { box(p).className = "prov"; wire(p).setAttribute("class", ""); chip(p, "ok", "Ready"); }
    empty();
  }
  reset();
  say("me", before);

  let dead = null;
  async function run() {
    reset();
    dead = null;
    let result = null, order = "";
    for (const p of ["gemini", "groq"]) wire(p).setAttribute("class", "on");
    await stream("/api/lab/refund-failover", {}, e => {
      if (e.type === "customer") { say("me", e.text, e.name); think(); }
      if (e.type === "model") {
        for (const p of ["gemini", "groq"]) if (p !== dead) wire(p).setAttribute("class", "");
        if (!e.ok) return step("kill", "No provider answered", ms(e.ms));
        wire(e.provider).setAttribute("class", "used"); box(e.provider).classList.add("on"); chip(e.provider, "ok", "Answering");
        step("", `${prov(e.provider)} replied`, ms(e.ms));
      }
      if (e.type === "tool") {
        order = e.result?.order_id || order;
        step("code", `Our code ${TOOL[e.name] || e.name}`, e.name === "issue_refund" ? e.result?.amount : "");
        if (e.name === "issue_refund" && e.result?.status === "paid") bill.innerHTML = `
          <dl><div class="line"><dt>${esc(order)}</dt><dd></dd></div><div class="line"><dt>Cold item, 50% back</dt><dd>${esc(e.result.amount)}</dd></div></dl>`;
      }
      if (e.type === "chaos") {
        dead = e.provider;
        box(dead).className = "prov off"; wire(dead).setAttribute("class", "cut"); chip(dead, "bad", "Switched off");
        const other = dead === "groq" ? "gemini" : "groq";
        wire(other).setAttribute("class", "on");
        step("kill", `${prov(dead)} switched off, mid-conversation`);
      }
      if (e.type === "error") { $(".typing", chat)?.remove(); throw new Error(e.message); }
      if (e.type === "done") {
        result = e;
        say("it", e.reply || "No reply arrived.");
        bill.insertAdjacentHTML("beforeend", `<div class="sum"><div class="line"><dt>${n(e.numbers.refunds)} refund${e.numbers.refunds === 1 ? "" : "s"}</dt><dd>${paise(e.numbers.amount_paise)}</dd></div></div>
          <p style="text-align:center;padding:18px 0 4px"><span class="stamp ${e.passed ? "ok" : "bad"}">${e.passed ? "Paid once" : "Check failed"}</span></p>
          <p class="note" style="text-align:center">Counted from the database after the run</p>`);
      }
    });
    if (!result) throw new Error("The run ended early. Please try again.");
    return result;
  }
  return { run, reset };
}
