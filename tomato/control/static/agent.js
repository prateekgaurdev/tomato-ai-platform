import { $, $$, api, esc, ms, paise, prov, stream } from "./ui.js";

const TOOL = { get_order: "Looked up the order", check_refund: "Checked the refund rules", issue_refund: "Refund", escalate: "Passed to a person" };
const STATUS = { paid: ["ok", "Paid"], pending_review: ["warn", "A person will review"], rejected: ["bad", "Not approved"] };
const SAY = { cold: "The {item} from {place} was cold.", late: "{place} ka order bahut late aaya, refund milega?", big: "The {item} was missing from my order.", old: "{place} ka {item} kharab tha." };
const chat = $("#chat"), box = $("#text"), send = $("#send");
let session = null;

const bubble = (who, text, extra = "") => { chat.insertAdjacentHTML("beforeend", `<div class="msg ${who}">${esc(text)}${extra}</div>`); chat.scrollTop = chat.scrollHeight; };
const trace = id => id ? `<span class="meta"><a href="/admin#trace/${esc(id)}">See the trace</a></span>` : "";

function ledger(refunds) {
  $("#ledger").innerHTML = refunds.length ? `<dl>${refunds.map(r => `<div><div class="line"><dt>${esc(r.items.join(", ") || "Late delivery")}</dt><dd>${paise(r.amount_paise)}</dd></div>
      <div class="row small" style="margin-top:4px"><span class="soft">${esc(r.order_id)}, ${esc(r.reason)}</span><span class="chip ${STATUS[r.status]?.[0] || ""}">${esc(STATUS[r.status]?.[1] || r.status)}</span></div></div>`).join("")}</dl>
      <div class="sum"><div class="line"><dt>Paid back</dt><dd>${paise(refunds.filter(r => r.status === "paid").reduce((a, r) => a + r.amount_paise, 0))}</dd></div></div>` : `<p class="soft" style="text-align:center;padding:22px 0">No refunds yet</p>`;
}

function show(s) {
  session = s.session_id;
  localStorage.setItem("tomato-agent", session);
  $("#hello").textContent = `${s.name}'s recent orders`;
  $("#orders").innerHTML = s.orders.map((o, i) => {
    const hours = Math.round((Date.now() - new Date(o.delivered_at)) / 36e5);
    return `<article class="order"><div class="spread"><h3>${esc(o.restaurant)}</h3><b class="num">${esc(o.paid)}</b></div><p>${o.items.map(x => esc(x.name)).join(", ")}</p>
      <p class="soft small"><code>${esc(o.id)}</code>, delivered ${hours < 24 ? `${hours} h` : `${Math.round(hours / 24)} days`} ago${o.minutes_late > 30 ? `, ${o.minutes_late} minutes late` : ""}</p><button class="ghost sm" data-o="${i}">Report a problem</button></article>`;
  }).join("");
  $$("[data-o]").forEach(b => { b.onclick = () => { const o = s.orders[b.dataset.o]; box.value = (SAY[o.story] || SAY.cold).replace("{item}", o.items[0].name).replace("{place}", o.restaurant); box.focus(); }; });
  chat.innerHTML = "";
  bubble("it", `Namaste ${s.name}! What went wrong with your order?`);
  s.messages.forEach(m => bubble(m.role === "user" ? "me" : "it", m.content, m.role === "assistant" ? trace(m.trace_id) : ""));
  ledger(s.refunds);
}

async function start(fresh) {
  const id = new URLSearchParams(location.search).get("session") || localStorage.getItem("tomato-agent");
  try {
    if (id && !fresh) { try { return show(await api("/agent/api/session?session_id=" + encodeURIComponent(id))); } catch (e) { if (e.status !== 404) throw e; } }
    if (fresh) history.replaceState(null, "", "/agent");
    show(await api("/agent/api/start", { method: "POST" }));
  } catch (e) { chat.innerHTML = `<p class="error">${esc(e.message)}</p>`; }
}

$("#form").onsubmit = async ev => {
  ev.preventDefault();
  const text = box.value.trim();
  if (!text || !session || send.disabled) return;
  send.disabled = true; box.value = "";
  bubble("me", text);
  chat.insertAdjacentHTML("beforeend", `<div class="what"></div><div class="msg it typing" role="status" aria-label="Working"><i></i><i></i><i></i></div>`);
  chat.scrollTop = chat.scrollHeight;
  const what = $$(".what", chat).at(-1), line = (t, cls = "") => { what.insertAdjacentHTML("beforeend", `<span class="${cls}">${esc(t)}</span>`); chat.scrollTop = chat.scrollHeight; };
  let done = false;
  try {
    await stream("/agent/api/chat", { session_id: session, message: text, ...($("#kill").checked && { chaos_after_refund: "current" }) }, e => {
      if (e.type === "model") line(e.ok ? `${prov(e.provider)} replied in ${ms(e.ms)}${e.attempts > 1 ? `, after ${e.attempts - 1} failed ${e.attempts === 2 ? "try" : "tries"}` : ""}` : "No provider could answer", e.ok ? "" : "x");
      if (e.type === "tool") line(`${TOOL[e.name] || e.name}${e.name === "issue_refund" ? `: ${{ paid: `${e.result.amount} ${e.result.already_done_earlier ? "was already paid" : "paid"}`, pending_review: `${e.result.amount} waits for a person` }[e.result.status] || "not allowed"}` : ""}`);
      if (e.type === "chaos") line(`${prov(e.provider)} switched off`, "x");
      if (e.type === "reply") { done = true; $(".typing", chat)?.remove(); bubble("it", e.reply, trace(e.trace_ids.at(-1))); ledger(e.refunds); }
    });
    if (!done) throw new Error("The connection ended early. Your message is saved; send it again to continue.");
  } catch (e) { $(".typing", chat)?.remove(); chat.insertAdjacentHTML("beforeend", `<p class="error">${esc(e.message)}</p>`); chat.scrollTop = chat.scrollHeight; }
  send.disabled = false; box.focus();
};
$("#fresh").onclick = () => start(true);
start(false);
