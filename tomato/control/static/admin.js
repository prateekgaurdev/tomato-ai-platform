import { $, $$, api as raw, esc, inr, ms, n, pct, prov, when } from "./ui.js";
import { bars, lines } from "./charts.js";

const main = $("#main"), tabs = $("#tabs"), toastBox = $("#toast");
const TABS = [["overview", "Overview"], ["requests", "Requests"], ["teams", "Teams"], ["prompts", "Prompts"], ["tests", "Tests"], ["refunds", "Refunds"], ["ask", "Ask"], ["log", "Change log"]];
const POLICY = { cheapest: "Cheapest", fastest: "Fastest", best_quality: "Best quality" };
const PERIODS = [["today", "Today"], ["yesterday", "Yesterday"], ["24h", "24 hours"], ["7d", "7 days"], ["30d", "30 days"]];
let me = null, period = "today", turn = 0;

const api = (path, method = "GET", body) => raw("/api/admin" + path, { method, body, headers: me ? { "X-CSRF": me.csrf } : {} });
let toastTimer;
const toast = (text, bad) => { toastBox.textContent = text; toastBox.className = bad ? "bad" : ""; toastBox.hidden = false; clearTimeout(toastTimer); toastTimer = setTimeout(() => { toastBox.hidden = true; }, bad ? 7000 : 3500); };
const options = (list, now) => list.map(([v, t]) => `<option value="${esc(v)}"${String(v) === String(now ?? "") ? " selected" : ""}>${esc(t)}</option>`).join("");
const status = x => x.status < 400 ? `<span class="chip ok">Answered</span>` : x.status < 500 ? `<span class="chip warn">Refused ${x.status}</span>` : `<span class="chip bad">Failed ${x.status}</span>`;
const short = m => (m || "–").replace("openai/", "");
const plural = (c, w) => `${n(c)} ${w}${c === 1 ? "" : "s"}`;

// Run a change, show what happened, then redraw.
async function act(fn, done, redraw = true) { try { const r = await fn(); if (done) toast(done); if (redraw) await go(); return r; } catch (e) { if (e.status === 401) return login(); toast(e.message, true); } }

function login() {
  me = null; tabs.hidden = true;
  main.innerHTML = `<div class="login"><form class="panel"><h1>Dashboard</h1><p>Judges can look at everything, and create three teams of their own with ₹20 each.</p>
    <label>Role<select name="role"><option value="judge">Judge</option><option value="admin">Admin</option></select></label>
    <label>Password<input name="password" type="password" autocomplete="current-password" required></label><p class="error" hidden></p><button>Log in</button></form></div>`;
  $("form").onsubmit = async e => {
    e.preventDefault();
    const f = new FormData(e.target), err = $(".error", e.target);
    try { await raw("/api/admin/login", { method: "POST", body: { role: f.get("role"), password: f.get("password") } }); await boot(); } catch (x) { err.hidden = false; err.textContent = x.message; }
  };
}

// Overview ------------------------------------------------------------------------------------
const BREAKER = { closed: ["ok", "Healthy"], open: ["bad", "Breaker open"], half_open: ["warn", "Testing again"] };
const provider = p => `<div class="provider"><div class="spread"><b style="font-size:19px">${prov(p.name)}</b><span class="chip ${BREAKER[p.breaker][0]}">${BREAKER[p.breaker][1]}${p.breaker === "open" ? `, tries in ${Math.ceil(p.retry_in_s)} s` : ""}</span></div>
  <p class="small soft">Last hour: ${plural(p.calls_1h, "call")}, ${n(p.failures_1h)} failed${p.p50_ms ? `, usually ${ms(p.p50_ms)}` : ""}</p>
  <div><div class="meter ${p.calls_today / p.daily_cap > 0.85 ? "hot" : ""}"><i style="width:${Math.min(100, p.calls_today / p.daily_cap * 100)}%"></i></div><p class="small soft" style="margin-top:5px">${n(p.calls_today)} of ${n(p.daily_cap)} calls used today</p></div>
  ${p.events.length ? `<p class="small">Last change: ${esc((p.events[0].event || "").replaceAll("_", " "))}, ${esc(when(p.events[0].ts * 1000))}</p>` : ""}</div>`;

// Every visitor gets a test key of their own, so the bill shows those as one line.
const fold = rows => { const keys = rows.filter(r => r.kind === "eval"), rest = rows.filter(r => r.kind !== "eval"); return [...rest, ...(keys.length ? [{ team: `Visitors' test keys (${keys.length})`, spend_micro: keys.reduce((a, r) => a + r.spend_micro, 0) }] : [])].sort((a, b) => b.spend_micro - a.spend_micro); };

async function overview() {
  const d = await api("/overview?period=" + period), t = d.totals, spend = fold(d.spend_by_team), name = PERIODS.find(p => p[0] === period)[1];
  return { html: `<div class="spread"><h1>${t.requests ? `${plural(t.requests, "request")}, ${t.errors ? `${n(t.errors)} failed` : "none failed"}` : "No requests yet"}</h1><div class="seg" role="group" aria-label="Period">${PERIODS.map(([v, l]) => `<button data-p="${v}" aria-pressed="${v === period}">${l}</button>`).join("")}</div></div>
    <div class="over"><div>
      <div class="bill"><h3>Spend by team, ${esc(name.toLowerCase())}</h3>${spend.length ? `<dl>${spend.map(s => `<div class="line"><dt>${esc(s.team)}</dt><dd>${inr(s.spend_micro)}</dd></div>`).join("")}</dl>` : `<p class="soft" style="text-align:center">Nothing spent</p>`}
        <div class="sum"><div class="line"><dt>Total</dt><dd>${inr(t.spend_micro)}</dd></div></div><p class="note">Includes helper calls and evals. Simulated calls are left out.</p></div>
      <div class="panel"><h3>Providers now</h3>${d.providers.map(provider).join("")}</div></div>
     <div><div class="panel"><div class="stats"><div><b class="num">${ms(t.p50_ms)}</b><span>half of requests are faster</span></div><div><b class="num">${ms(t.p95_ms)}</b><span>95% are faster</span></div><div><b class="num">${t.overhead_p50_ms.toFixed(0)} ms</b><span>added by the gateway</span></div>
        <div><b class="num">${pct(d.cache.hit_rate)}</b><span>of cache lookups reused</span></div><div><b class="num">${n(t.fallbacks)}</b><span>saved by a fallback</span></div><div><b class="num">${n(t.redacted)}</b><span>had personal data hidden</span></div></div></div>
      <div class="pair"><div class="panel" id="c1"></div><div class="panel" id="c2"></div></div>
      <div class="panel"><h3>Models</h3><div class="scroll"><table><thead><tr><th>Model</th><th class="r">Requests</th><th class="r">First token</th><th class="r">Half under</th><th class="r">95% under</th><th class="r">Spend</th></tr></thead><tbody>${d.models.map(m => `<tr><td>${esc(short(m.model))}</td><td class="r num">${n(m.requests)}</td><td class="r num">${ms(m.ttft_ms)}</td><td class="r num">${ms(m.p50_ms)}</td><td class="r num">${ms(m.p95_ms)}</td><td class="r num">${inr(m.spend_micro)}</td></tr>`).join("") || `<tr><td colspan="6" class="soft">No answers in this period</td></tr>`}</tbody></table></div></div>
      <div class="pair"><div class="panel"><h3>Why the cache said yes or no</h3><table><tbody>${d.cache.reasons.slice(0, 7).map(r => `<tr><td>${esc(r.reason || r.status)}</td><td class="r num">${n(r.n)}</td></tr>`).join("") || `<tr><td class="soft">No lookups yet</td></tr>`}</tbody></table></div>
       <div class="panel"><h3>Recent problems</h3>${d.errors.map(e => `<p class="small"><a href="#trace/${esc(e.trace_id)}">${esc(e.error_code || e.status)}</a><br><span class="soft">${esc(e.team)}, ${esc(when(e.ts))}</span></p>`).join("") || `<p class="soft">None in this period</p>`}
        <p class="small soft">Trace pipeline: ${n(d.pipeline.waiting_traces)} waiting, ${n(d.pipeline.dropped_traces)} dropped, ${n(d.pipeline.dead_letters)} could not be saved</p></div></div></div></div>`,
    after() {
      $$("[data-p]").forEach(b => { b.onclick = () => { period = b.dataset.p; go(); }; });
      const s = d.series, busiest = s.points.reduce((a, b) => b.requests > (a?.requests ?? -1) ? b : a, null);
      bars($("#c1"), { points: s.points, unit: s.unit, fmt: v => n(Math.round(v * 10) / 10), title: "Requests", note: busiest?.requests ? `Busiest ${s.unit}: ${n(busiest.requests)}` : "", series: [{ key: "requests", name: "All requests", legend: "Answered or refused", color: "#257de0" }, { key: "errors", name: "Failed", color: "#d2311a" }] });
      lines($("#c2"), { points: s.points, unit: s.unit, fmt: ms, title: "Time to answer", note: "Refused requests are left out", series: [{ key: "p95_ms", name: "95% under", color: "#174f91" }, { key: "p50_ms", name: "Half under", color: "#5c9fe8" }] });
    } };
}

// Requests ------------------------------------------------------------------------------------
const filter = { period: "24h", team: "", status: "", provider: "", cache: "", purpose: "answer", simulated: "" };
async function requests() {
  const [{ traces }, { teams }] = await Promise.all([api("/traces?" + new URLSearchParams(Object.entries(filter).filter(([, v]) => v))), api("/teams")]);
  const pick = (k, label, list) => `<label>${label}<select data-f="${k}">${options(list, filter[k])}</select></label>`;
  return { html: `<h1>Requests</h1><div class="filters">${pick("period", "Period", [["1h", "Last hour"], ...PERIODS])}${pick("team", "Team", [["", "All teams"], ...teams.map(t => [t.id, t.name])])}${pick("status", "Result", [["", "All"], ["ok", "Answered"], ["refused", "Refused"], ["failed", "Failed"]])}
      ${pick("provider", "Provider", [["", "All"], ["groq", "Groq"], ["gemini", "Gemini"]])}${pick("cache", "Cache", [["", "All"], ["hit", "Reused"], ["miss", "Looked up"], ["bypass", "Skipped"]])}${pick("purpose", "Kind", [["answer", "From teams"], ["all", "With helper calls"]])}${pick("simulated", "Simulated", [["", "Hide"], ["true", "Show"]])}</div>
    <div class="panel scroll"><table><thead><tr><th>Time</th><th>Team</th><th>Result</th><th>Model</th><th>Cache</th><th class="r">Tokens</th><th class="r">Cost</th><th class="r">Gateway</th><th class="r">Total</th></tr></thead><tbody>${traces.map(t => `<tr class="go" data-t="${esc(t.trace_id)}"><td><a href="#trace/${esc(t.trace_id)}">${esc(when(t.ts))}</a></td><td>${esc(t.team)}</td><td>${status(t)}</td><td>${esc(short(t.model))}${t.fallback ? `<br><span class="small soft">after a fallback</span>` : ""}${t.arm ? `<br><span class="small soft">test arm ${esc(t.arm)}</span>` : ""}</td><td>${esc({ hit: "Reused", miss: "Miss", bypass: "Skipped" }[t.cache_status] || "–")}</td><td class="r num">${n(t.tokens)}</td><td class="r num">${inr(t.cost_micro)}</td><td class="r num">${ms(t.overhead_ms)}</td><td class="r num">${ms(t.latency_ms)}</td></tr>`).join("") || `<tr><td colspan="9" class="soft">No requests match these filters</td></tr>`}</tbody></table></div>`,
    after() { $$("[data-f]").forEach(s => { s.onchange = () => { filter[s.dataset.f] = s.value; go(); }; }); $$("[data-t]").forEach(r => { r.onclick = e => { if (!e.target.closest("a")) location.hash = "trace/" + r.dataset.t; }; }); } };
}

const text = c => typeof c === "string" ? c : c == null ? "" : JSON.stringify(c, null, 1);
async function trace(id) {
  const { trace: t, charges, children } = await api("/traces/" + encodeURIComponent(id)), total = Math.max(t.latency_ms, 1);
  let at = Math.max(0, total - t.attempts.reduce((a, x) => a + (x.ms || 0), 0));
  const flow = [["Gateway checks", 0, at, ""], ...t.attempts.map(a => { const r = [prov(a.provider), at, a.ms || 0, a.ok ? "" : "no", a.ok ? "answered" : a.kind || "failed"]; at += a.ms || 0; return r; })];
  return { html: `<div class="spread"><div><a href="#requests">All requests</a><h1 style="margin-top:6px">${t.status < 400 ? `Answered in ${ms(t.latency_ms)}` : t.status < 500 ? `Refused: ${esc((t.error_code || "").replaceAll("_", " "))}` : `Failed: ${esc((t.error_code || "").replaceAll("_", " "))}`}</h1></div>${status(t)}</div>
    <p class="soft">${esc(t.team)}, ${esc(when(t.ts))}, <code>${esc(t.trace_id)}</code>${t.simulated ? ` <span class="chip plain">Simulated</span>` : ""}</p>
    <div class="over"><div><div class="bill"><h3>What it cost</h3><dl>${charges.map(c => `<div class="line"><dt>${esc(c.purpose === "answer" ? short(c.model) : `${c.purpose.replaceAll("_", " ")}, ${short(c.model)}`)}</dt><dd>${inr(c.cost_micro)}</dd></div><p class="note" style="margin:-4px 0 4px">${n(c.prompt_tokens)} tokens in, ${n(c.completion_tokens)} out${c.source === "provider" ? "" : `, ${esc(c.source)}`}</p>`).join("") || `<p class="soft" style="text-align:center">No model was paid</p>`}</dl><div class="sum"><div class="line"><dt>Total</dt><dd>${inr(charges.reduce((a, c) => a + c.cost_micro, 0))}</dd></div></div></div>
      <div class="panel"><h3>Decisions</h3><dl class="kv">${[["Route", t.route], ["Policy", POLICY[t.policy] || t.policy], ["Model", short(t.model)], ["Cache", [t.cache_status, t.cache_reason].filter(Boolean).join(": ")], ["Prompt", t.prompt_name && `${t.prompt_name}, version ${t.prompt_version}`], ["Test arm", t.arm], ["Hidden data", Object.entries(t.redactions || {}).map(([k, v]) => `${v} ${k.toLowerCase()}`).join(", ")], ["Chaos", t.chaos], ["First token", ms(t.ttft_ms)], ["Gateway time", ms(t.overhead_ms)], ["JSON repaired", t.schema_repaired ? "Yes" : ""]].filter(([, v]) => v && v !== "–").map(([k, v]) => `<dt>${k}</dt><dd>${esc(v)}</dd>`).join("")}</dl></div></div>
     <div><div class="panel"><h3>Where the time went</h3><ol class="flow">${flow.map(([l, a, d, c, r]) => `<li><span>${esc(l)}</span><span class="bar"><i class="${c}" style="left:${Math.min(98, a / total * 100)}%;width:${Math.min(100 - Math.min(98, a / total * 100), d / total * 100)}%"></i></span><span class="num">${ms(d)}</span></li>${r && c ? `<li><span></span><span class="small" style="color:var(--tomato-deep)">${esc(r.replaceAll("_", " "))}</span></li>` : ""}`).join("")}</ol></div>
      ${children.length ? `<div class="panel"><h3>Helper calls</h3><table><tbody>${children.map(c => `<tr><td><a href="#trace/${esc(c.trace_id)}">${esc(c.purpose.replaceAll("_", " "))}</a></td><td>${esc(short(c.model))}</td><td class="r num">${inr(c.cost_micro)}</td><td class="r num">${ms(c.latency_ms)}</td></tr>`).join("")}</tbody></table></div>` : ""}
      <div class="panel"><h3>Conversation</h3>${t.text_hidden ? `<p class="soft">Only the team that sent this request can read its text.</p>` : `<div class="talkbox">${(t.input || []).map(m => `<b>${esc(m.role)}</b>${esc(text(m.content) || (m.tool_calls ? text(m.tool_calls.map(c => c.function)) : ""))}`).join("")}</div><h3>Answer</h3><div class="talkbox">${esc(t.output || "No answer")}</div>`}</div></div></div>` };
}

// Teams ---------------------------------------------------------------------------------------
let shownKey = null;
const keyBox = () => shownKey ? `<div class="newkey"><b>New key for ${esc(shownKey.name)}. Copy it now, it is shown once.</b><code>${esc(shownKey.key)}</code></div>` : "";
async function teams() {
  const [{ teams: list }, { models }] = await Promise.all([api("/teams"), api("/models")]), open = new Set($$("details[open]").map(d => d.dataset.id));
  const card = t => {
    const used = t.used.spent ?? 0, share = t.budget_micro ? used / t.budget_micro : 0, dis = t.can_edit ? "" : "disabled";
    return `<details class="team" data-id="${t.id}" ${open.has(t.id) ? "open" : ""}><summary><b style="font-size:18.5px">${esc(t.name)}</b><div>${t.budget_micro == null ? `<span class="small soft">${inr(used)} spent, no money limit</span>` : `<div class="meter ${share > 0.85 ? "hot" : ""}"><i style="width:${Math.min(100, share * 100)}%"></i></div><span class="small soft">${inr(used)} of ${inr(t.budget_micro)} this ${t.period}</span>`}</div><span class="small">${n(t.rpm)} a minute</span><span class="chip plain">${esc({ demo: "Demo", judge: "Yours", eval: "Test key" }[t.kind] || "Team")}</span></summary>
      <div class="in"><section><h3>Limits</h3><form data-edit="${t.id}"><div class="fields"><label>Budget, ₹<input name="budget_inr" type="number" min="0" step="any" value="${t.budget_micro == null ? "" : t.budget_micro / 1e6}" ${dis}></label><label>Token limit<input name="budget_tokens" type="number" min="0" value="${t.budget_tokens ?? ""}" placeholder="None" ${dis}></label><label>Every<select name="period" ${dis}>${options([["day", "Day"], ["month", "Month"]], t.period)}</select></label><label>Requests a minute<input name="rpm" type="number" min="1" value="${t.rpm}" ${dis}></label></div>
         <label>Blocked topics, one per line<textarea name="blocked_topics" rows="2" ${dis}>${esc(t.blocked_topics.join("\n"))}</textarea></label><div class="fields"><label class="check"><input type="checkbox" name="cache_enabled" ${t.cache_enabled ? "checked" : ""} ${dis}><span>Reuse answers from the cache</span></label><label>Similarity needed<input name="cache_threshold" type="number" min="0.5" max="1" step="0.01" value="${t.cache_threshold}" ${dis}></label></div>${t.can_edit ? `<div class="row"><button class="sm">Save limits</button></div>` : ""}</form></section>
       <section><h3>Routes</h3>${t.routes.map(r => `<form data-route="${t.id}/${esc(r.name)}"><div class="fields"><label>${r.name === "default" ? "Policy" : `Policy for ${esc(r.name)}`}<select name="policy" ${dis}>${options(Object.entries(POLICY), r.policy)}</select></label><label>Try a copy on<select name="shadow_model" ${dis}>${options([["", "No model"], ...models.map(m => [m.name, short(m.name)])], r.shadow_model)}</select></label><label>Share copied, %<input name="shadow_pct" type="number" min="0" max="100" value="${r.shadow_pct}" ${dis}></label></div>${t.can_edit ? `<div class="row"><button class="sm">Save route</button></div>` : ""}</form>`).join("")}
         <h3>Keys</h3><table><tbody>${t.keys.map(k => `<tr><td>${esc(k.label)}</td><td><code>${esc(k.prefix)}…</code></td><td class="r">${t.can_edit ? `<button class="ghost sm" data-revoke="${k.id}">Revoke</button>` : ""}</td></tr>`).join("") || `<tr><td class="soft">No active keys</td></tr>`}</tbody></table>${t.can_edit ? `<div class="row"><button class="ghost sm" data-key="${t.id}">Add a key</button></div>` : `<p class="small soft">You can change only the teams you created.</p>`}</section></div></details>`;
  };
  return { html: `<div class="spread"><h1>Teams</h1></div>${keyBox()}
    <form class="panel" id="new"><h3>New team</h3><div class="fields"><label>Name<input name="name" required maxlength="60"></label><label>Budget, ₹<input name="budget_inr" type="number" min="0" step="any" value="20"></label><label>Requests a minute<input name="rpm" type="number" min="1" value="60"></label><label class="check"><input type="checkbox" name="with_sample" checked><span>Add the sample prompt and test set</span></label><button>Create team</button></div></form>
    <div style="display:grid;gap:12px">${list.map(card).join("")}</div>
    <div class="panel"><h2>Models and prices</h2><div class="scroll"><table><thead><tr><th>Model</th><th>Provider</th><th class="r">Input, ₹ per million</th><th class="r">Output, ₹ per million</th><th class="r">Quality score</th><th>Price from</th></tr></thead><tbody>${models.map(m => `<tr><td>${esc(short(m.name))}</td><td>${prov(m.provider)}</td><td class="r num">${(m.in_usd * me.usd_inr).toFixed(1)}</td><td class="r num">${(m.out_usd * me.usd_inr).toFixed(1)}</td><td class="r num">${m.quality}</td><td><a href="${esc(m.price_source)}">${esc(m.price_date)}</a></td></tr>`).join("")}</tbody></table></div><p class="small soft">Converted at ₹${me.usd_inr} to a dollar.</p></div>`,
    after() {
      $("#new").onsubmit = e => { e.preventDefault(); const f = new FormData(e.target); act(async () => { const r = await api("/teams", "POST", { name: f.get("name"), budget_inr: Number(f.get("budget_inr")), rpm: Number(f.get("rpm")), with_sample: f.has("with_sample") }); shownKey = { name: f.get("name"), key: r.api_key }; }, "Team created"); };
      $$("[data-edit]").forEach(x => { x.onsubmit = e => { e.preventDefault(); const f = new FormData(x), num = k => f.get(k) === "" ? null : Number(f.get(k)); act(() => api("/teams/" + x.dataset.edit, "PATCH", { budget_inr: num("budget_inr"), budget_tokens: num("budget_tokens"), period: f.get("period"), rpm: Number(f.get("rpm")), blocked_topics: f.get("blocked_topics").split("\n"), cache_enabled: f.has("cache_enabled"), cache_threshold: Number(f.get("cache_threshold")) }), "Limits saved. The gateway uses them from the next request."); }; });
      $$("[data-route]").forEach(x => { x.onsubmit = e => { e.preventDefault(); const f = new FormData(x), [id, name] = x.dataset.route.split("/"); act(() => api(`/teams/${id}/routes/${encodeURIComponent(name)}`, "PATCH", { policy: f.get("policy"), shadow_model: f.get("shadow_model") || null, shadow_pct: Number(f.get("shadow_pct")) }), "Route saved"); }; });
      $$("[data-key]").forEach(b => { b.onclick = () => act(async () => { const r = await api(`/teams/${b.dataset.key}/keys`, "POST", { label: "extra" }); shownKey = { name: list.find(t => t.id === b.dataset.key).name, key: r.api_key }; scrollTo(0, 0); }, "Key added"); });
      $$("[data-revoke]").forEach(b => { b.onclick = () => { if (b.dataset.sure) return act(() => api("/keys/" + b.dataset.revoke, "DELETE"), "Key revoked. It stops working now."); b.dataset.sure = 1; b.textContent = "Revoke for good?"; b.className = "danger sm"; }; });
    } };
}

// Prompts and evals ---------------------------------------------------------------------------
async function prompts() {
  const [{ prompts: list, datasets }, { runs }, { models }] = await Promise.all([api("/prompts"), api("/evals"), api("/models")]);
  return { html: `<div><h1>Prompts</h1><p style="max-width:70ch;margin-top:8px">A new version can go live only after an eval shows it is at least as good as the live one. Going back to an old live version is always allowed.</p></div>
    ${list.map(p => { const ds = datasets.filter(d => d.team_id === p.team_id); return `<section class="panel"><div class="spread"><h2>${esc(p.name)}</h2><span class="soft">${esc(p.team)}</span></div>
      <div class="vers">${p.versions.map(v => `<div class="ver ${v.version === p.live_version ? "live" : ""}"><div class="spread"><b>Version ${v.version}</b>${v.version === p.live_version ? `<span class="chip ok">Live</span>` : ""}</div>${v.note ? `<p class="small">${esc(v.note)}</p>` : ""}<pre>${esc(v.template)}</pre>${v.version === p.live_version ? "" : `<p class="small ${v.allowed ? "" : "soft"}">${esc(v.why)}</p>${p.can_edit ? `<button class="sm ${v.allowed ? "" : "ghost"}" data-promote="${p.id}" data-v="${v.version}">Make it live</button>` : ""}`}</div>`).join("")}</div>
      ${p.can_edit ? `<div class="pair"><form data-version="${p.id}"><h3>New version</h3><label>Template. Write variables as {{message}}<textarea name="template" rows="5" required>${esc(p.versions.at(-1)?.template || "")}</textarea></label><label>What changed<input name="note" maxlength="200"></label><div class="row"><button class="sm">Save version</button></div></form>
      ${ds.length ? `<form data-eval="${p.id}"><h3>Run an eval</h3><label>Test set<select name="testset">${options(ds.map(d => [d.id, d.name]))}</select></label><fieldset style="border:0;padding:0;margin:0;display:grid;gap:8px"><legend class="small" style="font-weight:600">Versions</legend><div class="row">${p.versions.map(v => `<label class="check"><input type="checkbox" name="v" value="${v.version}" ${v.version === p.live_version || v.version === p.versions.at(-1).version ? "checked" : ""}>${v.version}</label>`).join("")}</div></fieldset>
        <fieldset style="border:0;padding:0;margin:0;display:grid;gap:8px"><legend class="small" style="font-weight:600">Models</legend>${models.map((m, i) => `<label class="check"><input type="checkbox" name="m" value="${esc(m.name)}" ${["openai/gpt-oss-20b", "gemini-3.1-flash-lite"].includes(m.name) ? "checked" : ""}>${esc(short(m.name))}</label>`).join("")}</fieldset><div class="row"><button class="sm">Run it</button></div></form>` : ""}</div>` : `<p class="small soft">Create a team with the sample prompt to edit and test your own copy.</p>`}</section>`; }).join("") || `<p>No prompts yet. Create a team with the sample prompt.</p>`}
    <section class="panel"><h2>Eval runs</h2><div class="scroll"><table><thead><tr><th>Started</th><th>Prompt</th><th>Team</th><th>Versions</th><th>Models</th><th class="r">Progress</th></tr></thead><tbody>${runs.map(r => `<tr><td><a href="#eval/${r.id}">${esc(when(r.created_at))}</a></td><td>${esc(r.prompt)}</td><td>${esc(r.team)}</td><td>${r.versions.join(", ")}</td><td>${r.models.map(short).map(esc).join(", ")}</td><td class="r num">${r.status === "done" ? "Done" : `${n(r.done)} of ${n(r.total)}`}</td></tr>`).join("") || `<tr><td colspan="6" class="soft">No runs yet</td></tr>`}</tbody></table></div></section>`,
    after() {
      $$("[data-promote]").forEach(b => { b.onclick = async () => { try { const r = await api(`/prompts/${b.dataset.promote}/promote`, "POST", { version: Number(b.dataset.v) }); toast(r.message); go(); } catch (e) { toast(e.message, true); } }; });
      $$("[data-version]").forEach(x => { x.onsubmit = e => { e.preventDefault(); const f = new FormData(x), p = list.find(q => q.id === x.dataset.version); act(() => api("/prompts", "POST", { team_id: p.team_id, name: p.name, template: f.get("template"), note: f.get("note") }), "Version saved. It is not live yet."); }; });
      $$("[data-eval]").forEach(x => { x.onsubmit = e => { e.preventDefault(); const f = new FormData(x); act(async () => { const r = await api("/evals", "POST", { prompt_id: x.dataset.eval, dataset_id: f.get("testset"), versions: f.getAll("v").map(Number), models: f.getAll("m") }); location.hash = "eval/" + r.run_id; }, "Eval started", false); }; });
    } };
}

async function evalRun(id) {
  const { run, summary, results } = await api("/evals/" + encodeURIComponent(id)), cols = summary.map(s => [s.version, s.model]), items = [...new Set(results.map(r => r.position))];
  const best = summary.reduce((a, s) => s.accuracy > (a?.accuracy ?? -1) ? s : a, null);
  return { html: `<div><a href="#prompts">Prompts</a><h1 style="margin-top:6px">${run.status === "done" && best ? `Version ${best.version} on ${esc(short(best.model))} got ${best.correct} of ${best.items} right` : `Running: ${n(run.done)} of ${n(run.total)}`}</h1></div>${run.error ? `<p class="error">${esc(run.error)}</p>` : ""}
    <div class="panel scroll"><table><thead><tr><th>Version</th><th>Model</th><th class="r">Right</th><th class="r">Half under</th><th class="r">Cost for 100</th></tr></thead><tbody>${summary.map(s => `<tr><td>${s.version}${s.version === run.live_version ? ` <span class="chip ok">Live</span>` : ""}</td><td>${esc(short(s.model))}</td><td class="r score num">${s.correct}/${s.items}</td><td class="r num">${ms(s.p50_ms)}</td><td class="r num">₹${s.inr_per_100}</td></tr>`).join("")}</tbody></table></div>
    <div class="panel scroll"><h2>Every answer</h2><table><thead><tr><th>Message</th><th>Expected</th>${cols.map(([v, m]) => `<th>v${v}, ${esc(short(m))}</th>`).join("")}</tr></thead><tbody>${items.map(i => { const rs = results.filter(r => r.position === i); return `<tr><td>${esc(Object.values(rs[0].variables).join(" "))}</td><td><b>${esc(rs[0].expected)}</b></td>${cols.map(([v, m]) => { const r = rs.find(x => x.version === v && x.model === m); return r ? `<td class="${r.correct ? "" : "bad"}"><a href="#trace/${esc(r.trace_id)}">${r.correct ? "Right" : "Wrong"}</a>${r.correct ? "" : `: ${esc((r.output || r.error || "").slice(0, 60))}`}</td>` : "<td>…</td>"; }).join("")}</tr>`; }).join("")}</tbody></table></div>`,
    after() { if (run.status !== "done" && run.status !== "failed") { const mine = turn; setTimeout(() => { if (mine === turn) go(); }, 2000); } } };
}

// A/B tests and shadow traffic ----------------------------------------------------------------
async function tests() {
  const [{ experiments }, { rows }, { teams: list }, { models }] = await Promise.all([api("/experiments"), api("/shadow"), api("/teams"), api("/models")]);
  const mine = list.filter(t => t.can_edit && t.kind !== "eval"), arm = (k, a, r) => `<div class="arm"><h3>${k}: ${esc([a.model && short(a.model), a.prompt_version && `prompt version ${a.prompt_version}`].filter(Boolean).join(", ") || "no change")}</h3><div class="stats"><div><b class="num">${n(r.requests)}</b><span>requests</span></div><div><b class="num">${r.requests ? pct(r.errors / r.requests) : "–"}</b><span>failed</span></div><div><b class="num">${r.requests ? ms(r.p95_ms) : "–"}</b><span>95% under</span></div><div><b class="num">${r.requests ? inr(r.micro_per_request) : "–"}</b><span>each</span></div><div><b class="num">${pct(r.thumbs_up_rate)}</b><span>liked, ${plural(r.votes, "vote")}</span></div></div></div>`;
  const armForm = k => `<div class="fields"><label>${k}: model<select name="m${k}">${options([["", "Let the policy choose"], ...models.map(m => [m.name, short(m.name)])])}</select></label><label>${k}: prompt version<input name="v${k}" type="number" min="1" placeholder="Live version"></label></div>`;
  return { html: `<div><h1>Tests on real traffic</h1><p style="max-width:70ch;margin-top:8px">An A/B test splits users between two choices, and the same user always gets the same one. A shadow copy sends the request to a second model after the user already has the answer.</p></div>
    ${experiments.map(e => `<section class="panel"><div class="spread"><h2>${esc(e.name)}</h2><span class="row">${e.active ? `<span class="chip ok">Running, ${e.split}% on B</span>` : `<span class="chip plain">Stopped</span>`}${e.active && e.can_edit ? `<button class="ghost sm" data-stop="${e.id}">Stop</button>` : ""}</span></div><p class="soft">${esc(e.team)}, route ${esc(e.route)}</p><div class="arms">${arm("A", e.arm_a, e.results.A)}${arm("B", e.arm_b, e.results.B)}</div>${Math.min(e.results.A.requests, e.results.B.requests) < 30 ? `<p class="small soft">Fewer than 30 requests on a side is too few to pick a winner.</p>` : ""}</section>`).join("") || "<p>No tests yet.</p>"}
    ${mine.length ? `<form class="panel" id="ab"><h2>Start an A/B test</h2><div class="fields"><label>Team<select name="team">${options(mine.map(t => [t.id, t.name]))}</select></label><label>Name<input name="name" maxlength="60" required></label><label>Share on B, %<input name="split" type="number" min="0" max="100" value="50"></label></div>${armForm("A")}${armForm("B")}<div class="row"><button>Start test</button></div></form>` : `<p class="soft">Create a team to start your own test.</p>`}
    <section class="panel scroll"><h2>Shadow copies</h2><p class="soft">Agreement is the share of words both answers use. It is a rough signal, not a quality score. Turn it on under a team's route.</p><table><thead><tr><th>Team</th><th>Live model</th><th>Shadow model</th><th class="r">Copies</th><th class="r">Live</th><th class="r">Shadow</th><th class="r">Live cost</th><th class="r">Shadow cost</th><th class="r">Agreement</th></tr></thead><tbody>${rows.map(r => `<tr><td>${esc(r.team)}</td><td>${esc(short(r.primary_model))}</td><td>${esc(short(r.shadow_model))}</td><td class="r num">${n(r.n)}${r.errors ? `, ${n(r.errors)} failed` : ""}</td><td class="r num">${ms(r.primary_ms)}</td><td class="r num">${ms(r.shadow_ms)}</td><td class="r num">${inr(r.primary_micro)}</td><td class="r num">${r.shadow_micro == null ? "–" : inr(r.shadow_micro)}</td><td class="r num">${pct(r.agreement)}</td></tr>`).join("") || `<tr><td colspan="9" class="soft">No shadow traffic yet</td></tr>`}</tbody></table></section>`,
    after() {
      $$("[data-stop]").forEach(b => { b.onclick = () => act(() => api(`/experiments/${b.dataset.stop}/stop`, "POST", {}), "Test stopped"); });
      const f = $("#ab"); if (f) f.onsubmit = e => { e.preventDefault(); const d = new FormData(f), one = k => ({ model: d.get("m" + k) || null, prompt_version: Number(d.get("v" + k)) || null }); act(() => api("/experiments", "POST", { team_id: d.get("team"), route: "default", name: d.get("name"), split: Number(d.get("split")), arm_a: one("A"), arm_b: one("B") }), "Test started"); };
    } };
}

// Refund reviews ------------------------------------------------------------------------------
async function refunds() {
  const { reviews, cases } = await api("/reviews"), open = reviews.filter(r => r.status === "pending_review"), done = reviews.filter(r => r.status !== "pending_review");
  badge(open.length);
  return { html: `<h1>${open.length ? `${plural(open.length, "refund")} waiting for a person` : "No refunds are waiting"}</h1><section class="panel"><p>These are above ₹500 on one order, or from a customer with three recent claims. The agent cannot approve them.</p>
    ${open.map(r => `<div class="wait"><div><b>${esc(r.amount)}</b> to ${esc(r.customer)} for ${esc(r.items.join(", ") || "a late delivery")}<br><span class="small soft">${esc(r.restaurant)}, ${esc(r.order_id)}, reason: ${esc(r.reason)}, ${esc(when(r.created_at))}</span></div><div class="row"><button class="sm" data-yes="${r.id}">Approve</button><button class="ghost sm" data-no="${r.id}">Reject</button></div></div>`).join("")}</section>
    ${cases.length ? `<section class="panel"><h2>Passed to a person</h2>${cases.map(c => `<p>${esc(c.reason)}<br><span class="small soft">${esc(c.customer)}${c.order_id ? ", " + esc(c.order_id) : ""}, ${esc(when(c.created_at))}</span></p>`).join("")}</section>` : ""}
    ${done.length ? `<section class="panel scroll"><h2>Decided</h2><table><tbody>${done.map(r => `<tr><td>${esc(r.amount)}</td><td>${esc(r.customer)}</td><td>${esc(r.items.join(", "))}</td><td>${r.status === "paid" ? `<span class="chip ok">Approved</span>` : `<span class="chip bad">Rejected</span>`}</td><td>by ${esc(r.reviewed_by)}</td></tr>`).join("")}</tbody></table></section>` : ""}`,
    after() { $$("[data-yes],[data-no]").forEach(b => { b.onclick = () => { const yes = "yes" in b.dataset; act(() => api("/reviews/" + (yes ? b.dataset.yes : b.dataset.no), "POST", { approve: yes }), yes ? "Refund approved" : "Refund rejected"); }; }); } };
}

// Ask -----------------------------------------------------------------------------------------
const IDEAS = ["Which team spent the most today?", "Are both providers healthy right now?", "What went wrong in the last 24 hours?", "Kal sabse zyada kharcha kis team ka tha?"];
function ask() {
  return { html: `<div class="asks"><h1>Ask the platform</h1><p>The answer comes from the same five read-only tools that the MCP server at <code>${esc(location.origin)}/mcp</code> offers. The numbers it used are shown below the answer.</p><form id="ask"><div style="display:grid;grid-template-columns:minmax(0,1fr) auto;gap:10px"><input name="q" maxlength="500" required aria-label="Question" placeholder="${IDEAS[0]}"><button>Ask</button></div></form><div class="row">${IDEAS.map(i => `<button class="ghost sm" data-i="${esc(i)}">${esc(i)}</button>`).join("")}</div><div id="ans" aria-live="polite"></div><details class="panel"><summary><b>Use these tools from your own assistant</b></summary><p>Add this as a Streamable HTTP server in any MCP client. The token only reads usage, cost and health.</p><pre class="code">${esc(JSON.stringify({ mcpServers: { tomato: { type: "http", url: location.origin + "/mcp", headers: { Authorization: "Bearer " + me.mcp_token } } } }, null, 2))}</pre></details></div>`,
    after() {
      const f = $("#ask"), out = $("#ans"), b = $("button", f);
      $$("[data-i]").forEach(x => { x.onclick = () => { f.q.value = x.dataset.i; f.requestSubmit(); }; });
      const cell = v => v == null ? "–" : typeof v === "object" ? (Array.isArray(v) && v.every(x => typeof x === "string") ? v.join(", ") : JSON.stringify(v)) : String(v);
      const table = r => { const rows = Array.isArray(r) ? r : [r]; if (!rows.length) return `<p class="soft">Nothing found</p>`; const ks = Object.keys(rows[0]); return `<table><thead><tr>${ks.map(k => `<th>${esc(k.replaceAll("_", " "))}</th>`).join("")}</tr></thead><tbody>${rows.map(x => `<tr>${ks.map(k => `<td>${esc(cell(x[k]))}</td>`).join("")}</tr>`).join("")}</tbody></table>`; };
      f.onsubmit = async e => {
        e.preventDefault(); b.disabled = true; out.innerHTML = `<p class="soft">Looking it up…</p>`;
        try { const r = await api("/ask", "POST", { question: f.q.value }); out.innerHTML = `<div class="panel"><p style="font-size:21px;line-height:1.4">${esc(r.answer)}</p>${r.used.map(u => `<div class="scroll"><p class="small soft" style="margin-bottom:4px">From <code>${esc(u.tool)}</code>${u.args?.period ? `, ${esc(u.args.period)}` : ""}</p>${table(u.result)}</div>`).join("")}</div>`; }
        catch (x) { out.innerHTML = `<p class="error">${esc(x.message)}</p>`; }
        b.disabled = false;
      };
    } };
}

async function log() {
  const { entries } = await api("/audit");
  return { html: `<h1>Change log</h1><div class="panel scroll"><table><thead><tr><th>Time</th><th>Who</th><th>What</th><th>Where</th><th>Details</th></tr></thead><tbody>${entries.map(e => `<tr><td>${esc(when(e.ts))}</td><td>${esc(e.actor)}</td><td>${esc(e.action)}</td><td>${esc(e.target)}</td><td><code>${esc(Object.entries(e.detail || {}).map(([k, v]) => `${k}: ${typeof v === "object" ? JSON.stringify(v) : v}`).join(", "))}</code></td></tr>`).join("") || `<tr><td colspan="5" class="soft">No changes yet</td></tr>`}</tbody></table></div>` };
}

const VIEWS = { overview, requests, teams, prompts, tests, refunds, ask, log, trace, eval: evalRun };
const PARENT = { trace: "requests", eval: "prompts" };
const badge = c => { const a = $(`#tabs [href="#refunds"]`); if (a) a.innerHTML = "Refunds" + (c ? `<span class="badge">${c}</span>` : ""); };

async function go() {
  const [name, arg] = (location.hash.slice(1) || "overview").split("/"), view = VIEWS[name] ? name : "overview", mine = ++turn;
  $$("#tabs a").forEach(a => a.toggleAttribute("aria-current", a.hash === "#" + (PARENT[view] || view)));
  $("#tabs [aria-current]")?.scrollIntoView({ inline: "center", block: "nearest" });
  if (view !== "teams") shownKey = null;
  try {
    const r = await VIEWS[view](arg && decodeURIComponent(arg));
    if (mine !== turn) return;
    main.innerHTML = r.html; r.after?.();
  } catch (e) { if (mine !== turn) return; if (e.status === 401) return login(); main.innerHTML = `<p class="error">${esc(e.message)}</p>`; }
}

async function boot() {
  try { me = await raw("/api/admin/me"); } catch { return login(); }
  tabs.hidden = false;
  tabs.innerHTML = TABS.map(([k, t]) => `<a href="#${k}">${t}</a>`).join("") + `<span class="who">${me.role === "admin" ? "Admin" : "Judge"}<button class="ghost sm" id="out">Log out</button></span>`;
  $("#out").onclick = async () => { await api("/logout", "POST", {}).catch(() => {}); login(); };
  api("/reviews").then(r => badge(r.reviews.filter(x => x.status === "pending_review").length)).catch(() => {});
  main.innerHTML = `<p class="soft">Loading…</p>`;
  await go();
}
addEventListener("hashchange", () => { if (me) { go(); scrollTo(0, 0); } });
boot();
