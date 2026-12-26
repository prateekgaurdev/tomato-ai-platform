import { $, api, esc, ms, n, pct, inr } from "./ui.js";
import { mount } from "./stage.js";
const stage = mount($("#stage")), go = $("#go"), said = $("#said");
go.onclick = async () => {
  go.disabled = true; go.textContent = "Running…"; said.textContent = "Talking to the real providers. This takes a few seconds.";
  try {
    const r = await stage.run();
    said.innerHTML = `${esc(r.facts.join(". "))}. <a href="/agent?session=${encodeURIComponent(r.session_id)}">Continue this chat</a>`;
  } catch (e) { stage.reset(); said.textContent = e.message; }
  go.disabled = false; go.textContent = "Run it again";
};
const code = key => { $("#code").textContent = `from openai import OpenAI

client = OpenAI(
    base_url="${location.origin}/v1",
    api_key="${key}",
)

# "auto" lets the team's policy choose the model
stream = client.chat.completions.create(
    model="auto",
    messages=[{"role": "user", "content": "Namaste!"}],
    stream=True,
    # Pretend Groq is down. You still get an answer.
    extra_headers={"X-Tomato-Chaos": "fail-provider=groq"},
)
for chunk in stream:
    if chunk.choices:
        print(chunk.choices[0].delta.content or "", end="")`; };
code("tmk_...");
$("#key").onclick = async e => {
  e.target.disabled = true;
  try { const { api_key } = await api("/api/eval/team", { method: "POST", body: {} }); code(api_key); $("#keyout").innerHTML = `<code style="display:block">${esc(api_key)}</code><p class="small" style="margin-top:8px">Shown once. It is also in the code beside this.</p>`; }
  catch (x) { $("#keyout").innerHTML = `<p class="error">${esc(x.message)}</p>`; }
  e.target.disabled = false;
};
api("/api/status").then(({ last_24h: d }) => {
  $("#facts").innerHTML = [[n(d.requests), "requests answered or refused"], [ms(d.overhead_p50_ms), "typical time added by the gateway"], [n(d.fallbacks), "requests saved by a fallback"],
    [pct(d.cache_hit_rate), "of cache lookups reused an answer"], [n(d.redacted), "requests with personal data hidden"], [inr(d.spend_micro), "spent on LLM calls"]].map(([b, s]) => `<div><b class="num">${esc(b)}</b><span>${esc(s)}</span></div>`).join("");
}).catch(() => { $("#facts").innerHTML = `<p class="soft">The numbers are not available right now.</p>`; });
