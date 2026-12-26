// Two small charts in plain SVG: bars over time and lines over time. Each has a hover layer and a table view.
import { $, $$, esc } from "./ui.js";

let W = 640;                                              // set to the real width before drawing, so text keeps its size
const H = 210, L = 58, R = 12, T = 14, B = 28;
const nice = max => { if (!max) return 1; const p = 10 ** Math.floor(Math.log10(max)); return [1, 2, 2.5, 5, 10].map(m => m * p).find(v => v >= max); };
const label = (t, unit) => new Date(t).toLocaleString("en-IN", unit === "hour" ? { hour: "2-digit", minute: "2-digit", hour12: false, timeZone: "Asia/Kolkata" } : { day: "numeric", month: "short", timeZone: "Asia/Kolkata" });

function frame(points, unit, max, fmt, marks) {
  const x = i => L + (W - L - R) * (i + 0.5) / points.length, every = Math.ceil(points.length / Math.max(3, Math.floor(W / 95)));
  const grid = [0, 0.5, 1].map(f => { const y = H - B - (H - T - B) * f; return `<line x1="${L}" x2="${W - R}" y1="${y}" y2="${y}" stroke="${f ? "#ebe5e4" : "#b9adab"}"/><text x="${L - 8}" y="${y + 4}" text-anchor="end">${esc(fmt(max * f))}</text>`; }).join("");
  const ticks = points.map((p, i) => i % every ? "" : `<text x="${x(i)}" y="${H - 8}" text-anchor="middle">${esc(label(p.t, unit))}</text>`).join("");
  return `<svg viewBox="0 0 ${W} ${H}" class="chart" role="img">${grid}${ticks}${marks(x, v => H - B - (H - T - B) * (v / max))}<line class="cross" y1="${T}" y2="${H - B}" stroke="#8d7f7d" visibility="hidden"/></svg>`;
}

function render(el, { points, unit, title, note = "", series, max, fmt, marks, legend }) {
  if (!points.length) { el.innerHTML = `<h3>${esc(title)}</h3><p class="soft">Nothing to draw yet</p>`; return; }
  el.innerHTML = `<div class="spread"><h3>${esc(title)}</h3><button class="ghost sm" data-table aria-pressed="false">Table</button></div>${note ? `<p class="small soft">${esc(note)}</p>` : ""}
    ${legend ? `<div class="legend">${series.map(s => `<span><i style="background:${s.color}"></i>${esc(s.legend || s.name)}</span>`).join("")}</div>` : ""}
    <div class="plot">${frame(points, unit, max, fmt, marks)}<div class="tip" hidden></div></div>
    <div class="scroll" hidden><table><thead><tr><th>Time</th>${series.map(s => `<th class="r">${esc(s.name)}</th>`).join("")}</tr></thead><tbody>${points.map(p => `<tr><td>${esc(label(p.t, unit))}</td>${series.map(s => `<td class="r num">${p[s.key] == null ? "–" : esc((s.fmt || fmt)(p[s.key]))}</td>`).join("")}</tr>`).join("")}</tbody></table></div>`;
  if (!el.dataset.sized) { el.dataset.sized = 1; let w = el.clientWidth; new ResizeObserver(() => { if (el.isConnected && el.clientWidth && Math.abs(el.clientWidth - w) > 20 && !$(".plot", el)?.hidden) { w = el.clientWidth; el.redraw(); } }).observe(el); }
  const plot = $(".plot", el), svg = $("svg", el), tip = $(".tip", el), cross = $(".cross", el), btn = $("[data-table]", el);
  svg.setAttribute("aria-label", title);
  btn.onclick = () => { const t = plot.hidden; plot.hidden = !t; $(".scroll", el).hidden = t; btn.setAttribute("aria-pressed", String(!t)); btn.textContent = t ? "Table" : "Chart"; };
  plot.onpointermove = e => {
    const b = svg.getBoundingClientRect(), at = (e.clientX - b.left) / b.width * W, i = Math.max(0, Math.min(points.length - 1, Math.floor((at - L) / (W - L - R) * points.length)));
    const cx = L + (W - L - R) * (i + 0.5) / points.length, p = points[i];
    cross.setAttribute("x1", cx); cross.setAttribute("x2", cx); cross.setAttribute("visibility", "visible");
    tip.hidden = false;
    tip.innerHTML = `<b>${esc(label(p.t, unit))}</b>${series.map(s => `<span><i style="background:${s.color}"></i>${esc(s.name)} <b class="num">${p[s.key] == null ? "–" : esc((s.fmt || fmt)(p[s.key]))}</b></span>`).join("")}`;
    const px = cx / W * b.width;
    tip.style.left = Math.min(Math.max(px + 12, 0), b.width - tip.offsetWidth - 2) + "px";
    if (px + 12 + tip.offsetWidth > b.width) tip.style.left = Math.max(0, px - tip.offsetWidth - 12) + "px";
  };
  plot.onpointerleave = () => { tip.hidden = true; cross.setAttribute("visibility", "hidden"); };
}

const fit = el => { const c = getComputedStyle(el); W = Math.max(260, el.clientWidth - parseFloat(c.paddingLeft) - parseFloat(c.paddingRight)); };
const top4 = (x, y, w, h) => { const r = Math.min(4, w / 2, h); return h <= 0 ? "" : `M${x} ${y + h}V${y + r}Q${x} ${y} ${x + r} ${y}H${x + w - r}Q${x + w} ${y} ${x + w} ${y + r}V${y + h}Z`; };

// Bars, with an optional second part stacked on top (failed requests).
export function bars(el, o) {
  el.redraw = () => bars(el, o); fit(el);
  const [a, b] = o.series, max = nice(Math.max(...o.points.map(p => p[a.key])));
  render(el, { ...o, max, legend: Boolean(b), marks: (x, y) => o.points.map((p, i) => {
    const w = Math.min(24, (W - L - R) / o.points.length - 2), bad = b ? p[b.key] : 0, base = p[a.key] - bad, x0 = x(i) - w / 2;
    return `<path d="${top4(x0, y(base), w, y(0) - y(base))}" fill="${a.color}"/>` + (bad ? `<path d="${top4(x0, y(p[a.key]) - 2, w, Math.max(4, y(0) - y(bad)))}" fill="${b.color}"/>` : "");
  }).join("") });
}

export function lines(el, o) {
  el.redraw = () => lines(el, o); fit(el);
  const max = nice(Math.max(0, ...o.points.flatMap(p => o.series.map(s => p[s.key] ?? 0))));
  render(el, { ...o, max, legend: true, marks: (x, y) => o.series.map(s => {
    let d = "", dots = "", on = false;
    o.points.forEach((p, i) => { const v = p[s.key]; if (v == null) { on = false; return; }
      d += `${on ? "L" : "M"}${x(i)} ${y(v)}`; on = true;
      if (o.points[i - 1]?.[s.key] == null && o.points[i + 1]?.[s.key] == null) dots += `<circle cx="${x(i)}" cy="${y(v)}" r="4" fill="${s.color}"/>`; });
    return `<path d="${d}" fill="none" stroke="${s.color}" stroke-width="2" stroke-linejoin="round"/>${dots}`;
  }).join("") });
}
