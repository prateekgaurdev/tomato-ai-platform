import { $, $$, esc, inr, ms, n, prov, stream } from "./ui.js";
import { mount } from "./stage.js";

// The bill beside an experiment: lines, a total, and a stamp that comes from the server's own count.
const bill = (title, lines, stamp) => `<div class="bill"><h3>${esc(title)}</h3><dl>${lines.map(([a, b]) => `<div class="line"><dt>${esc(a)}</dt><dd>${esc(b)}</dd></div>`).join("")}</dl>
  ${stamp ? `<p style="text-align:center;padding:20px 0 4px"><span class="stamp ${stamp[0] ? "ok" : "bad"}">${esc(stamp[1])}</span></p>` : ""}</div>`;
const traceLinks = ids => ids?.length ? ` See the trace: ${ids.filter(Boolean).map((t, i) => `<a href="/admin#trace/${esc(t)}">request ${i + 1}</a>`).join(", ")}.` : "";

const LAB = {
  "refund-failover"(root) {
    const stage = mount($(".out", root));
    return { run: async say => { const r = await stage.run(); say(esc(r.facts.join(". ")) + "." + traceLinks(r.trace_ids)); }, reset: stage.reset };
  },

  "budget-race"(root) {
    const out = $(".out", root);
    const draw = () => {
      out.innerHTML = `<div class="two"><div><div class="calls">${Array.from({ length: 30 }, (_, i) => `<i data-n="${i}">${i + 1}</i>`).join("")}</div>
        <div class="key"><span><i style="background:var(--leaf)"></i>Answered</span><span><i style="border:2px solid var(--tomato)"></i>Refused, 429</span></div></div><div class="b">${bill("Team budget", [["Sent", "–"], ["Answered", "–"], ["Refused", "–"], ["Spent", "–"], ["Budget", "–"]])}</div></div>`;
    };
    draw();
    return { reset: draw, run: async say => {
      draw();
      await stream("/api/lab/budget-race", {}, e => {
        if (e.type === "error") throw new Error(e.message);
        if (e.type === "call") { const c = $(`[data-n="${e.n}"]`, out); c.className = e.status === 200 ? "a" : "r"; c.title = e.status === 200 ? "Answered" : "Refused"; }
        if (e.type === "done") {
          const x = e.numbers;
          $(".b", out).innerHTML = bill("Team budget", [["Sent", n(x.sent)], ["Answered", n(x.answered)], ["Refused", n(x.refused)], ["Spent", inr(x.spent_micro)], ["Budget", inr(x.budget_micro)]], [e.passed, e.passed ? "Never overspent" : "Check failed"]);
          say(`Each call reserves its highest possible cost first, in one atomic Redis step. The unused part is given back when the answer ends.` + traceLinks(e.trace_ids));
        }
      });
    } };
  },

  "near-miss"(root) {
    const out = $(".out", root);
    const qs = [["question", "First question", "How long does a refund take for a 500 rupee order?"], ["reworded", "Same meaning, other words", "For a 500 rupee order, how much time does the refund take?"], ["changed", "One fact changed", "How long does a refund take for a 5000 rupee order?"]];
    out.innerHTML = `<div class="qs">${qs.map(([k, label, text]) => `<div class="q"><label>${label}<textarea name="${k}" maxlength="300">${text}</textarea></label><div class="a soft">The answer appears here</div></div>`).join("")}</div>`;
    const cells = $$(".a", out);
    return { reset() { cells.forEach(c => { c.innerHTML = "The answer appears here"; }); }, run: async say => {
      cells.forEach(c => { c.innerHTML = "Waiting…"; });
      let i = 0;
      await stream("/api/lab/near-miss", Object.fromEntries($$("textarea", out).map(t => [t.name, t.value])), e => {
        if (e.type === "error") throw new Error(e.message);
        if (e.type === "step") cells[i++].innerHTML = `<div class="row"><span class="chip ${e.cache === "hit" ? "ok" : "warn"}">${e.cache === "hit" ? "Reused the answer" : "Asked the model"}</span></div>
          <p style="color:var(--ink)">${esc(e.answer)}</p><p class="small">${esc(ms(e.ms))}. ${e.cache === "hit" ? (e.cost_inr ? `The answer was free. Checking that both questions mean the same cost ${inr(e.cost_inr * 1e6)}, and only the first time.` : "This answer was free.") : `Cost ${inr(e.cost_inr * 1e6)}.`}<br>Cache: ${esc({ numbers: "a number is different", negation: "one of them says not", opposites: "opposite words", order: "the order is swapped", meaning: "the meaning is different" }[e.reason] || e.reason)}</p>`;
        if (e.type === "done") say((e.passed ? "The rewording reused the answer. The changed fact did not." : "This time it was not one reuse and one refusal. The reason is under each answer.") + traceLinks(e.trace_ids));
      });
    } };
  },

  "hindi-pii"(root) {
    const out = $(".out", root);
    const tries = [["Hindi digits", "मेरा नंबर ९८७६५४३२१० है, रिफ़ंड वहीं भेज दो"], ["Spoken Hinglish", "mera number nau aath saat chhe paanch chaar teen do ek shunya hai"], ["PAN and email", "PAN hai ABCPE1234F aur email rahul@example.com"], ["Just an order", "मेरा ऑर्डर TOM-4821 अभी तक नहीं आया, ₹560 का था"]];
    out.innerHTML = `<div class="pii"><div class="panel"><label>You write<textarea maxlength="300" lang="hi">${tries[1][1]}</textarea></label><div class="row">${tries.map((t, i) => `<button class="ghost sm" data-t="${i}">${t[0]}</button>`).join("")}</div></div>
      <div class="panel"><b>The provider and the trace received</b><div class="got soft">Send the message to see</div></div></div>`;
    const box = $("textarea", out), got = $(".got", out);
    $$("[data-t]", out).forEach(b => { b.onclick = () => { box.value = tries[b.dataset.t][1]; box.focus(); }; });
    return { reset() { got.textContent = "Send the message to see"; }, run: async say => {
      got.textContent = "Sending…";
      await stream("/api/lab/hindi-pii", { text: box.value }, e => {
        if (e.type === "error") throw new Error(e.message);
        if (e.type !== "done") return;
        const show = t => esc(t).replace(/\[[A-Z]+_\d+\]/g, m => `<mark>${m}</mark>`);
        got.innerHTML = `<p class="big" style="color:var(--ink)">${show(e.stored)}</p><p style="margin-top:14px;border-top:1px solid var(--line);padding-top:12px">${esc(prov(e.provider))} was asked what personal details it can see. It said: ${esc(e.model_said)}</p>`;
        say(esc(e.facts.join(". ")) + "." + traceLinks(e.trace_ids));
      });
    } };
  },

  breaker(root) {
    const out = $(".out", root), states = [["closed", "Closed", "Calls go through"], ["open", "Open", "Calls skip this provider"], ["half_open", "Half open", "One test call at a time"]];
    const draw = () => { out.innerHTML = `<div class="two"><div class="brk">${states.map(([s, a, b]) => `<div data-s="${s}" class="${s === "closed" ? "now" : ""}"><b>${a}</b><span>${b}</span></div>`).join("")}</div><div class="panel"><ol class="steps" style="margin:0" aria-live="polite"><li><span>Nothing has failed yet</span></li></ol></div></div>`; };
    draw();
    return { reset: draw, run: async say => {
      draw();
      const list = $(".steps", out); list.innerHTML = "";
      const set = s => $$(".brk div", out).forEach(d => d.classList.toggle("now", d.dataset.s === s));
      await stream("/api/lab/breaker", {}, e => {
        if (e.type === "error") throw new Error(e.message);
        if (e.type === "wait") {
          let w = $(".wait", list);
          if (!w) { list.insertAdjacentHTML("beforeend", `<li class="code wait"><span></span><span class="num"></span></li>`); w = $(".wait", list); }
          w.children[0].textContent = "Waiting before the test call"; w.children[1].textContent = `${Math.ceil(e.seconds)} s`;
        }
        if (e.type === "step") {
          set(e.state); $(".wait", list)?.classList.remove("wait");
          list.insertAdjacentHTML("beforeend", `<li class="${e.status === 200 ? "" : "kill"}"><span>${esc(e.label)}: ${e.status === 200 ? "answered" : "no answer"}</span><span class="num">${esc(ms(e.ms))}</span></li>`);
        }
        if (e.type === "done") say(esc(e.facts.join(". ")) + "." + (e.passed ? "" : " The breaker did not follow the expected path this time."));
      });
    } };
  },
};

for (const [id, make] of Object.entries(LAB)) {
  const root = document.getElementById(id), lab = make(root), btn = $("[data-run]", root), note = $(".after", root), label = btn.textContent;
  btn.onclick = async () => {
    btn.disabled = true; btn.textContent = "Running…"; note.className = "after"; note.textContent = "";
    try { await lab.run(html => { note.innerHTML = html; }); btn.textContent = "Run it again"; }
    catch (e) { lab.reset(); note.className = "after error"; note.textContent = e.message; btn.textContent = label; }
    btn.disabled = false;
  };
}
