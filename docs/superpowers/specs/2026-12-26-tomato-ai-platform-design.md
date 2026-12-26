# Tomato AI Platform: design

Status: reviewed, waiting for approval. Date: 26 Dec 2026. **Submission deadline: 27 Dec 2026, 11:59 PM IST.**

## 1. Intent

Tomato is a fictional food-delivery company. Its 40 product teams call LLM providers directly. The bill is unpredictable, one provider outage took support down for 3 hours, nobody knows which prompt is live, and phone numbers leak into logs.

We build one OpenAI-compatible gateway that every team calls, the control plane around it, and a refund agent that proves it works.

**The claim a visitor can test:** kill a provider in the middle of a refund. The customer still gets an answer, and the ledger shows one refund for the right amount.

**Success means**
- Every mandatory item (M1 to M8) works on the live link without anyone watching it, until 31 Jan 2027.
- All three bonuses work live: MCP server, Hindi PII detection, A/B routing.
- G1 (admin UI) and G2 (load test numbers) are done. G3 (shadow traffic) is done if time allows.
- The author can explain every module in a 20-minute walkthrough.

**Mandatory items from the brief**

| Item | Requirement | Section |
|---|---|---|
| M1 | Streaming and tool calls across two providers; per-team keys | 5, 6 |
| M2 | Cheapest, fastest and best-quality policies; fallback, retries, breaker; chaos requests succeed | 6 |
| M3 | Token and ₹ budgets, RPM per key, clear 429s, usage matching the provider | 7 |
| M4 | Semantic cache per team with threshold, TTL and hit rate | 8 |
| M5 | PII redaction, blocked topics, JSON-schema check with one repair | 9 |
| M6 | Versioned prompts, eval runs of v1 and v2 on two models, promotion without a deploy | 10 |
| M7 | A trace per request; dashboard with p50, p95, errors and spend by team | 11 |
| M8 | Refund agent running through the gateway with visible traces | 13 |

**Non-goals:** image or audio input, real payments, public sign-up, multi-region, `/v1/embeddings`, the Responses API.

**Anti-goals:** a number on the dashboard that no request produced, a feature listed in the README that does not work live, code the author cannot explain.

## 2. Fixed contract (from the brief)

| Item | Exact behaviour |
|---|---|
| `POST /v1/chat/completions` | OpenAI-compatible, `stream: true` and `tools` supported, key in `Authorization: Bearer` |
| `X-Tomato-Chaos: fail-provider=<name>` | That provider is treated as failing for that request. The request must still succeed. |
| `POST /api/eval/team` | Optional `{"rpm", "budget_inr", "blocked_topics"}`. Creates a team with one key. Returns `{"api_key"}` and nothing else. |
| `GET /api/eval/providers` | Returns `{"providers": ["groq", "gemini"]}` |
| Unknown model name, e.g. `auto` | Routed by the team's policy |

The chaos header and both `/api/eval/*` endpoints work only when `EVAL_HOOKS=true`. It is on for the live deployment.

## 3. Approaches considered

| | Approach | Trade-off |
|---|---|---|
| **A (picked)** | Small services from one Python codebase | Matches the brief's architecture. An eval or dashboard failure cannot stop customer traffic. Slightly more deployment work. |
| B | One application with background tasks | Fastest to build. Misses "multiple services", and heavy eval work shares a process with live requests. |
| C | Build on LiteLLM or similar | Routing comes free. The author would be explaining other people's code, and its budget and breaker gaps are the areas we want to do well. |

## 4. Services

```
                         Caddy (HTTPS, one hostname)
        /v1/*                |  /admin /lab /api/* /mcp        | /agent
          v                  v                                 v
      GATEWAY            CONTROL                          REFUND AGENT
   (2 processes)   (admin UI, API, MCP, lab)          (chat, orders, ledger)
      |    |    \            |                                 |
      |    |     \           |            uses the gateway like any other team
   Groq  Gemini   \          |
                 REDIS  (limits, budgets, breaker, config cache, streams)
                   |
        WORKER (traces, shadow)      EVAL RUNNER (prompt comparisons)
                   \                    /
                 POSTGRES + pgvector
```

| Service | One job | If it dies |
|---|---|---|
| gateway | Serve LLM requests | Docker restarts it; two processes share the port |
| control | Teams, keys, budgets, routes, prompts, dashboard, MCP, lab | Live traffic continues on cached config |
| worker | Move traces from the queue to Postgres; run shadow calls | Traces wait in Redis, then catch up |
| evals | Run prompt and model comparisons | The job resumes from its last finished item |
| agent | Refund conversations | Refunds already recorded stay recorded |
| mockllm | A fake provider for load tests and the lab | Not used by real traffic, never listed in `/api/eval/providers` |

**Stack:** Python 3.12, FastAPI, httpx, asyncpg, Postgres 17 with pgvector, Redis 8 (append-only file on), fastembed for local embeddings, Jinja templates with plain JavaScript, Caddy, Docker Compose on one EC2 instance. No frontend framework: fewer lines to explain.

## 5. The hot path

Each step runs in this order. The hot path ends when the last byte is sent and the trace is placed on an in-process queue. Nothing after that can slow a request.

1. **Authenticate.** SHA-256 the key and read the team config from Redis, or Postgres on a miss.
2. **Rate limit.** Sliding 60-second window per key, in one atomic Redis script.
3. **Budget gate.** A team with no budget left gets a 429, even for a cached answer.
4. **Prompt.** If `prompt_ref` is present, render the live version with its variables.
5. **Redact.** Replace PII in every text field. Only the redacted copy exists from here on.
6. **Blocked topics.** Stop the request if it matches the team's list.
7. **Cache.** Look for a safe earlier answer (section 8).
8. **Route.** Build the ordered candidate list (section 6).
9. **Attempt.** Reserve budget, call, retry or fall back, then settle with real usage.
10. **Validate.** If a JSON schema was given, check the output and repair it once.
11. **Respond**, then queue the trace.

Responses carry `X-Tomato-Trace-Id`, `X-Tomato-Provider`, `X-Tomato-Model`, `X-Tomato-Cache` (`hit`, `miss` or `bypass`) and `X-Tomato-Attempts`.

**Errors** use OpenAI's shape: `{"error": {"message", "type", "code", "param"}}`.

| Status | Code | When |
|---|---|---|
| 401 | `invalid_api_key` | Missing, wrong or revoked key |
| 429 | `rate_limit_exceeded` | RPM reached; has `Retry-After` |
| 429 | `budget_exceeded` | ₹ or token budget reached; message names which one and when it resets |
| 400 | `blocked_topic` | Policy match; message names the topic |
| 400 | `unsupported_content` | Image or audio input, which we cannot redact |
| 422 | `schema_validation_failed` | Output still invalid after one repair |
| 503 | `all_providers_failed` | Every candidate failed or is open; has `Retry-After` |
| 503 | `platform_unavailable` | Redis is down, so limits cannot be enforced |

**Choice to defend:** when Redis is down we refuse rather than serve without limits, because an uncontrolled bill is one of Tomato's stated problems.

## 6. Routing and resilience

**Catalogue.** Four models to start: `openai/gpt-oss-20b` and `openai/gpt-oss-120b` on Groq, `gemini-3.5-flash-lite` and `gemini-3.1-flash-lite` on Gemini. Each row holds price, quality score, capabilities and a seed latency. Prices are configuration, with the source URL and date beside them.

**Which policy applies**
- A known model name: use that model first, then fall back by the team's policy.
- A route name such as `support`: use that route's policy.
- Anything else: use the team's default route.

| Policy | Order |
|---|---|
| `cheapest` | Lowest estimated ₹ for this request |
| `fastest` | Lowest moving average of time to first token, drifting back to the seed value over 10 minutes so a slow model gets another chance |
| `best_quality` | Highest quality score. An admin can apply eval results to it; a run never changes routing by itself. |

The first two candidates always come from different providers.

**Retries**

| Failure | Action | Counts against breaker |
|---|---|---|
| Timeout, connection error, 5xx | Retry once after a jittered backoff (100 ms base, 1 s cap), then next candidate | Yes |
| 429 | Next candidate at once; cool that model for `retry-after` | No |
| 401, 403, 404 | Next candidate; raise an alert on the dashboard | Yes |
| 400, 422 | Try one other provider, since some 400s are provider-specific; if that also fails, return the first error | No |

A request makes at most 4 attempts within 60 seconds. The first token must arrive within 10 seconds per attempt.

**Circuit breaker.** One per provider, stored in Redis so both gateway processes agree.
- **Closed to open:** at least 5 failures and at least 50% failures in the last 30 seconds.
- **Open:** the provider is skipped for 15 seconds.
- **Half-open:** exactly one request gets a lease to test it. Everyone else keeps skipping.
- **Half-open to closed:** two test requests in a row succeed.
- **Half-open to open:** a test fails. The wait doubles, up to 120 seconds.
- **Last resort:** if the breaker leaves no candidate, one request may still test a skipped provider. The rest get a 503.

**Chaos isolation.** Failures forced by the chaos header count in a separate breaker that belongs to the calling key. A tester sees the breaker open and close, and no other team is affected. This separate breaker only changes the order of candidates. It can never remove the last working provider, so failing `groq` and then `gemini` still succeeds. Chaos requests skip the cache, so they always exercise the providers.

**Streaming.** We hold the stream until the first real token. A failure before that point falls back invisibly. After it, we cannot swap models without corrupting the text, so we send an error event with code `upstream_stream_interrupted` and close without `[DONE]`. We never present a cut answer as complete.

**Tool calls across providers.** Tested on 26 Dec 2026: Gemini rejects Groq's tool-call history with a 400 because it has no `thought_signature`. The Gemini adapter adds the placeholder `skip_thought_signature_validator` to tool calls that lack one, and the same test then passes. Signatures that Gemini creates are passed back to the client untouched.

**JSON schema with streaming.** The gateway fetches the whole answer, validates it, repairs it if needed, then streams the valid result.

## 7. Budgets and accounting

- **Reserve, then settle.** Before each attempt, one atomic Redis script checks `spent + reserved + estimate <= budget` for both the ₹ budget and the token budget, and records the reservation. Either budget may be unset. Parallel requests therefore cannot all pass on the same remaining balance.
- **Estimate.** An upper bound on prompt tokens plus `max_tokens`, at that model's price. Default `max_tokens` is 1,024.
- **Small remaining budget.** If the full estimate does not fit, `max_tokens` is lowered to what does. Below 256 we refuse, because reasoning models return empty answers.
- **Settle** with the provider's own token counts. Upstream streams always request usage. The usage chunk is removed if the client did not ask for it.
- **Client disconnects.** Keep reading the upstream for up to 20 seconds to get real usage. If it never arrives, charge the reservation.
- **Missing usage** is charged at the reservation, never at zero, and marked `estimated`.
- **Crash.** A reservation older than 90 seconds is charged and marked `estimated`.
- **Money** is stored as whole micro-rupees. The USD to INR rate is one setting, shown in the UI.
- **Period** is the calendar month in IST, or a day if the team chooses it.
- **One charge per provider call.** Retries, schema repairs, topic checks and cache checks each get their own ledger row, linked to the request's trace.
- **Charges are never dropped.** The settle script updates the counters and adds the charge to a separate `charges` stream in one step. The worker copies it to the permanent ledger in Postgres. This path does not depend on traces.
- **Recovery.** If Redis is empty, counters are rebuilt from the ledger before traffic is accepted.

## 8. Semantic cache

**Not eligible (bypass):** tools or tool messages, more than one user turn, any redacted PII, any order-like ID, words about the caller's own account ("my order", "mera refund"), a chaos header, or `cache: false`.

**Scope.** Every entry belongs to one team and one hash of: system prompt or prompt version, requested model, output schema, sampling settings, blocked-topic list and experiment arm. A lookup cannot cross teams because `team_id` is in the query and in the key.

**Lookup**
1. Exact match on the normalised request. No embedding needed.
2. Vector search with a local multilingual model. Nothing leaves the server. Similarity must reach the team's threshold (default 0.85).
3. **Fact check in code:** numbers, dates, amounts, negation (English, Hindi, Hinglish) and opposites such as enable/disable must match.
4. **Meaning check by a small LLM:** "Would the same answer be correct for both questions?" Anything except a clear yes within 1.5 seconds is a miss.

Step 3 exists because similarity cannot see these differences. Step 4 exists because code cannot know that Mumbai and Delhi differ. A low threshold is safe only because both checks follow it.

**Stored:** complete answers only. Default TTL is 1 hour. Threshold and TTL are set per team. Each refusal records its reason, so the dashboard shows hit rate and why near-misses were rejected. A hit costs ₹0 and reports zero provider tokens; a meaning check is charged to the team.

## 9. Guardrails

**PII.** All in code, no model.
- Normalise first: Unicode form, zero-width characters, and digits from any script to 0-9.
- Detect Indian mobile numbers, email, 12-digit Aadhaar patterns and PAN, with or without separators.
- Detect numbers spoken as words in Hindi, Hinglish and English, including "double" and "triple", when 10 or more digits are joined.
- Replace with numbered placeholders such as `[PHONE_1]`, so the model can still tell two numbers apart.
- Aadhaar is matched on pattern, not checksum. We prefer to hide a harmless number over leaking a real one.
- Placeholders are **not** turned back into real values in the reply. The provider, cache, traces and logs only ever hold the redacted text.
- Order IDs use the form `TOM-1001`, so they cannot look like a phone number.

**Blocked topics.** Direct word matches are blocked at once. Otherwise a small LLM classifies the message against the team's list. This cost applies only to teams that set topics. If the classifier cannot answer, we block and say so.

**JSON schema.** Validate locally. On failure, send the errors back once for repair, then return `schema_validation_failed`.

## 10. Prompt registry, evals and A/B

- **Prompts belong to a team. Versions** are immutable. A prompt has a template, typed variables and a pointer to its live version.
- **Promotion** moves the pointer. The gateway picks it up within 2 seconds, with no deploy.
- **Eval run:** prompt v1 and v2 across two models on one dataset. Calls go through the gateway with the model pinned and fallback off, so each score belongs to the model named.
- **Scoring** is by code against labelled answers: accuracy, p50 and p95 latency, ₹ per 100 calls.
- **The gate:** a version can go live only if a finished run on the same dataset shows average accuracy at least equal to the live version, and no single model gets more than one item worse. Otherwise the button is refused with the reason. An admin can override with a written reason, which is logged.
- **Exceptions:** the first version needs a finished run but has nothing to beat. Rolling back to a version that was live before is always allowed. An A/B arm may only use a version that passed the gate.
- **Small sample:** 12 items can show an obvious regression, not a small one. The UI says so.
- **Seed data:** a refund-reason dataset of 12 labelled messages in English, Hindi and Hinglish, and a deliberately worse v3 to show the gate refusing it.
- **A/B routing:** split a route between two arms (model, prompt version or both) by percentage. The same user stays in the same arm. Live metrics per arm: requests, errors, p95, ₹ per request and thumbs-up rate from `POST /v1/feedback`.
- **Shadow (G3):** a percentage of redacted requests is copied to a candidate model by the worker, after the user has their answer. Tools are never run. The report compares latency, cost and agreement.

## 11. Observability

- **Trace fields:** team, key, route, policy, each attempt (provider, model, status, latency, breaker state), tokens, ₹, time to first token, total time, gateway overhead, cache result and reason, redaction counts by type, prompt version, experiment arm, redacted input and output.
- **Pipeline:** in-process queue of 10,000 → Redis Stream → worker → Postgres in batches. The worker acknowledges only after the commit, and inserts are keyed by trace ID, so a repeat does no harm. After 5 failures a trace goes to a dead-letter stream.
- **If the in-process queue fills**, traces are dropped and counted, and the count is on the dashboard. Requests are never held. Budget counters are separate and unaffected.
- **Dashboard:** p50 and p95 latency, error rate, spend by team, cache hit rate, fallback rate, breaker state, and a page for each trace.
- **No invented history.** Every number comes from a request that ran. A daily job sends 3 small real requests from each of 3 demo teams, so "yesterday" is never empty. It also checks that the link is healthy.
- **Simulated-provider traffic** from the lab and load tests is marked, and left out of spend and latency by default.

## 12. MCP server

`/mcp`, Streamable HTTP, bearer token, read-only database role. Tools: `top_spenders`, `team_usage`, `provider_health`, `recent_errors`, `get_trace`. Each takes a period such as `yesterday` in IST. The admin UI has an "Ask the platform" box that uses the same functions through the gateway, so a judge can try it without an MCP client.

## 13. Refund agent

**The rule: the model talks, the code pays.**

| Tool | The model supplies | Code decides |
|---|---|---|
| `get_order` | order ID | Whether this customer owns it |
| `check_refund` | order ID, item IDs, reason | Eligibility and amount |
| `issue_refund` | order ID, item IDs, reason | Amount, approval, and whether it was already refunded |
| `escalate` | order ID, reason | Creates a review case |

- No tool accepts an amount. The customer comes from the session, not from the chat.
- **Policy in code:** delivered within the last 48 hours. Missing, wrong or damaged item: 100% of the item price. Cold: 50%. Late by more than 30 minutes: ₹50, once per order. Reasons can be combined, but refunds for an order never exceed what was paid. When an order's refunds would total more than **₹500**, or on a fourth claim in 30 days, the new claim goes to a person as `pending_review`, and the customer is told it is under review. The limit adds up across the order, so splitting a claim does not avoid it.
- **Flow:** if the customer clearly asks for a refund and the check passes, the agent issues it in the same turn. Otherwise it answers or asks for the missing fact.
- **Review queue:** a page in `/admin` where a person approves or rejects. A rejected item stays closed to the agent.
- **Exactly once:** the ledger has a unique constraint per order item, and one per order for lateness. A second attempt returns the existing refund. This holds inside our own ledger; a real payment provider would also need reconciliation.
- **Saved steps:** every model reply and tool result is stored before the next step. After a crash or failover the conversation continues from there.
- **Reply check:** a ₹ amount in the reply must appear in this conversation's tool results (an item price, a quote or a refund). A statement that money was refunded must match the ledger. If not, the customer gets a fixed message built from the ledger.
- **No model available:** the customer gets that same ledger-based message, and a case is opened.

## 14. Public pages

- **`/lab`, no login.** Five experiments, each showing the counted result and a link to its trace:
  1. Kill a provider in the middle of a refund.
  2. Send 30 parallel calls against a 10-call budget.
  3. Ask a question, reword it, then change one fact.
  4. Type a phone number in Hindi digits or Hinglish words, and see what the provider, cache and trace received.
  5. Open and close the circuit breaker.
  
  Experiments 2 and 5 use the simulated provider, and the page says so.
- **`/agent`, no login.** Chat as a sample customer, with the ledger beside it. Each visitor gets a private customer with fresh orders delivered an hour ago, so one visitor cannot use up another's demo. These are deleted after 7 days. The lab does the same.
- **`/admin`.** Two roles. `admin` can do everything. `judge` is published in the README, so it is limited: it can create up to 3 teams of ₹20 each and change only those teams, with their keys, routes, prompts, evals and experiments. It sees platform-wide metrics, but full trace text only for demo teams and its own. Prices, the exchange rate, quality scores and shared teams are read-only to it. Routes belong to a team, so no change can reach the refund agent.

**Protecting quota on a public link**
- Eval teams default to 60 RPM and ₹20, expire after 7 days, and share a daily spend cap.
- `/api/eval/team` allows 30 creations a minute per IP. The lab and the agent have per-IP limits.
- A per-provider daily call cap below the real quota triggers fallback before the provider refuses.
- **Reserved capacity:** 60% of each provider's daily cap is kept for API keys. The lab, agent page, evals and shadow traffic share the other 40%. When the shared part runs out, those pages say so. A tester's API key is not affected.
- **Quota needed:** Groq's free plan allows 100 requests a day per model (measured on our key, 26 Dec). Paid quota on at least one provider must be on before submission.

## 15. Data model

| Table | Key points |
|---|---|
| `teams`, `api_keys` | ₹ budget, token budget, RPM, threshold, TTL, topics, `protected`, `expires_at`. Keys stored as SHA-256 only. |
| `models`, `routes` | Price, quality, capabilities; policy per route |
| `prompts`, `prompt_versions` | Immutable versions, `live_version` pointer |
| `datasets`, `dataset_items`, `eval_runs`, `eval_results` | Unique on run, version, model and item, so a run can resume |
| `experiments`, `feedback`, `shadow_results` | A/B arms, scores, comparisons |
| `traces`, `usage_ledger` | Traces keyed by `trace_id`. Ledger keyed by `charge_id`, append-only, with `trace_id` and purpose. |
| `cache_entries` | `team_id`, `scope_hash`, `embedding vector(384)`, `expires_at` |
| `audit_log` | Who changed what, including gate overrides |
| `shop.customers`, `shop.orders`, `shop.order_items` | Mock orders, created per visitor session, with `expires_at` |
| `shop.refunds`, `shop.refund_items`, `shop.cases`, `shop.agent_steps` | `refund_items.order_item_id` is unique; one lateness refund per order |

## 16. Testing and proof

- **Unit:** redaction, fact check, refund policy, cost, adapters.
- **Integration, with real Postgres and Redis and the mock provider:** parallel budget, breaker with two processes, fallback, disconnects, tenant isolation, one refund under parallel attempts, gateway unaffected when the worker is stopped.
- **Contract:** the official OpenAI Python client against the running stack, streaming and tools included.
- **Live smoke script:** checks every mandatory item on the public link in one command, with few real provider calls.
- **Load test (G2):** 50 concurrent streams against the mock provider. Overhead is total time minus the mock's own delay. Reported with the cache on and off, with the machine type. The numbers go in the README whatever they are.
- **CI** runs everything except live provider calls.

## 17. At 10x traffic

The expected order of failure, to be checked with the load test:
1. Provider quotas.
2. CPU for local embeddings. Move them to their own service, and skip semantic lookup when its queue is full.
3. Trace writes and percentile queries in Postgres. Move traces to ClickHouse.
4. The single Redis. Split limits from streams, then replicate.

## 18. Build order

1. Gateway with both providers, deployed to the live link on the first pass.
2. Budgets, breaker, guardrails, traces.
3. Refund agent and lab experiment 1.
4. Cache, prompt registry, evals, dashboard.
5. MCP, Hindi number words, A/B routing.
6. Load test, documents, shadow traffic.

If time runs short, cut in this order: shadow traffic, UI polish, the "Ask the platform" box, lab experiment 5. Mandatory items and the three bonuses stay.

**Server:** one EC2 instance with at least 4 GB of RAM, ports 80 and 443 open, a fixed IP and a hostname. If memory is tight, run one gateway process and say so in the README.
