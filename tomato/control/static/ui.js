// Small helpers shared by every page. All data goes through esc() before it becomes HTML.
export const $ = (s, el = document) => el.querySelector(s);
export const $$ = (s, el = document) => [...el.querySelectorAll(s)];
export const esc = v => String(v ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
export const n = v => Number(v ?? 0).toLocaleString("en-IN");
export const ms = v => v == null ? "–" : v >= 10000 ? (v / 1000).toFixed(1) + " s" : n(Math.round(v)) + " ms";
export const paise = p => "₹" + (p % 100 ? (p / 100).toFixed(2) : n(p / 100));
export const inr = micro => {
  const r = (micro ?? 0) / 1e6;
  return "₹" + (r === 0 ? "0" : r >= 100 ? n(Math.round(r)) : r >= 1 ? r.toFixed(2) : r >= 0.01 ? r.toFixed(3) : r.toFixed(5));
};
export const pct = v => v == null ? "–" : (v * 100).toFixed(v > 0 && v < 0.1 ? 1 : 0) + "%";
export const when = t => new Date(t).toLocaleString("en-IN", { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false });
export const PROVIDER = { groq: "Groq", gemini: "Gemini", mock: "Simulated" };
export const prov = p => PROVIDER[p] || p || "none";

export async function api(path, { method = "GET", body, headers = {} } = {}) {
  const r = await fetch(path, { method, headers: { ...(body !== undefined && { "Content-Type": "application/json" }), ...headers }, body: body === undefined ? undefined : JSON.stringify(body) });
  const d = await r.json().catch(() => ({}));
  if (!r.ok) throw Object.assign(new Error(d.error?.message || `The server answered ${r.status}.`), { status: r.status, code: d.error?.code });
  return d;
}

// POST and read server-sent events as they arrive.
export async function stream(path, body, onEvent) {
  const r = await fetch(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ ...body, stream: true }) });
  if (!r.ok) throw new Error((await r.json().catch(() => ({}))).error?.message || `The server answered ${r.status}.`);
  const reader = r.body.pipeThrough(new TextDecoderStream()).getReader();
  for (let buf = ""; ;) {
    const { value, done } = await reader.read();
    if (done) return;
    buf += value;
    const parts = buf.split("\n\n");
    buf = parts.pop();
    for (const p of parts) if (p.startsWith("data: ")) onEvent(JSON.parse(p.slice(6)));
  }
}

export const TOMATO = `<svg viewBox="0 0 32 32" aria-hidden="true"><path d="M16 9c7 0 13 3.600 13 10.500S23.500 30 16 30 3 26.400 3 19.500 9 9 16 9Z" fill="var(--fruit,#fff)"/><path d="M16 11c-3.500 1.200-6.400.900-9-1 2.700-1.500 4.900-2 7-1.500C13.600 6.300 14.300 4 16.500 2l1.700 1.200c-1.100 1.500-1.400 3.200-1.100 5.200 2.400-.600 5-.100 7.900 1.600-2.700 1.800-5.700 2.200-9 1Z" fill="var(--stalk,#1d1416)"/></svg>`;
for (const b of $$(".brand")) b.insertAdjacentHTML("afterbegin", TOMATO);
