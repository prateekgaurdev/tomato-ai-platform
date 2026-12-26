# Tomato AI Platform Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Ship a live OpenAI-compatible LLM gateway with its control plane, plus a refund agent that pays once even when a provider dies.

**Architecture:** Six small services from one Python package, behind one Caddy hostname. Redis holds everything the hot path needs to agree on. Postgres holds everything that must last. Traces leave the hot path through a queue.

**Tech Stack:** Python 3.12, uv, FastAPI, httpx, asyncpg, Postgres 17 + pgvector, Redis 8, fastembed, jsonschema, Jinja, `mcp` 2.x, pytest, Docker Compose, Caddy.

**Spec:** `docs/superpowers/specs/2026-12-26-tomato-ai-platform-design.md`

## Global Constraints

- Contract names exactly as in spec section 2. `/api/eval/team` returns only `{"api_key"}`.
- `EVAL_HOOKS=true` is required for the chaos header and `/api/eval/*`.
- Error bodies: `{"error": {"message", "type", "code", "param"}}` with the codes in spec section 5.
- LLM cost is an integer in micro-rupees. Refund money is an integer in paise. No floats for money.
- Only redacted text may reach a provider, Redis, Postgres or a log line.
- `mock` never appears in `/api/eval/providers`.
- No secrets in the repo. `.env` is ignored from the first commit; `.env.example` holds names only.
- Tests never call live providers. `scripts/smoke.py` does, with at most 15 calls a run.
- Copy no code from other entries. Commit after every task.

## Review Focus

1. `content` sent as a list of text parts: must be redacted like a plain string (Task 6).
2. `max_completion_tokens` instead of `max_tokens`: must bound the budget estimate (Task 5).
3. Malformed JSON or empty `messages`: a 400 in OpenAI's shape, never a 500 (Task 1).
4. The same item listed twice in one refund call: paid once (Task 9).
5. A request that starts before the budget period ends and finishes after: settled in the period that reserved it (Task 5).

## File Structure

```
tomato/common/    settings.py db.py redis.py money.py errors.py types.py config_store.py
tomato/gateway/   app.py pipeline.py auth.py limits.py budget.py breaker.py router.py
                  attempt.py sse.py redact.py numberwords.py topics.py schema_repair.py
                  cache.py factcheck.py embed.py prompts.py trace.py
                  providers/{base,openai_like,groq,gemini,mock}.py   lua/*.lua
tomato/control/   app.py auth.py teams.py eval_hooks.py prompts_api.py metrics.py
                  lab.py mcp_server.py templates/ static/
tomato/worker/    main.py shadow.py
tomato/evals/     runner.py scoring.py gate.py
tomato/agent/     app.py policy.py ledger.py tools.py loop.py reply_check.py templates/
tomato/mockllm/   app.py
migrations/ seeds/ deploy/{Dockerfile,compose.yaml,compose.test.yaml,Caddyfile}
scripts/{smoke,loadtest,seed}.py   tests/{unit,integration,contract}/
```

Test commands: `docker compose -f deploy/compose.test.yaml up -d` once, then `uv run pytest <path> -q`.

---

### Task 1: Walking skeleton

**Files:** Create `pyproject.toml`, `.gitignore`, `.env.example`, `deploy/*`, `migrations/001_core.sql`, `tomato/common/*`, `tomato/mockllm/app.py`, `tomato/gateway/{app,auth,pipeline}.py`, `tomato/gateway/providers/{base,openai_like,mock}.py`, `tomato/control/{app,eval_hooks,teams}.py`, `.github/workflows/ci.yml`. Test `tests/integration/test_skeleton.py`, `tests/conftest.py`.

**Interfaces (produces):**
- `TeamConfig(team_id, key_id, name, rpm, budget_micro_inr, budget_tokens, period, cache_enabled, cache_threshold, cache_ttl_s, blocked_topics, default_route, protected, expires_at)`
- `Usage(prompt_tokens, completion_tokens, source: Literal["provider","estimated"])`
- `ApiError(status, code, message, param=None, retry_after=None)` and a FastAPI handler that renders it
- `ProviderError(kind: Literal["timeout","connect","server","rate_limit","auth","bad_request"], status, message, retry_after)`
- `class Provider: name; async complete(body: dict, model: str) -> tuple[dict, Usage | None]; def stream(body: dict, model: str) -> AsyncIterator[dict]`
- `config_store.team_by_key(raw_key) -> TeamConfig | None` (Redis first, Postgres on a miss), `config_store.publish_team(team_id)`
- `create_team(name, rpm=60, budget_micro_inr=20_000_000, blocked_topics=[], expires_in_days=None) -> str` returning the raw key, `tmk_` plus 43 URL-safe characters
- Mock provider controls through the model name: `mock-fast`, `mock-slow`, `mock-down`, `mock-cut` (stream dies after 3 tokens), `mock-nousage`, `mock-badjson`

- [ ] **Step 1: Write the failing tests**

```python
async def test_eval_team_returns_only_api_key(client):
    r = await client.post("/api/eval/team", json={"rpm": 5})
    assert set(r.json()) == {"api_key"}

async def test_providers_hides_mock(client):
    assert (await client.get("/api/eval/providers")).json() == {"providers": ["groq", "gemini"]}

async def test_completion_round_trip(client, key):
    r = await client.post("/v1/chat/completions", headers=bearer(key),
        json={"model": "mock-fast", "messages": [{"role": "user", "content": "hi"}]})
    assert r.json()["object"] == "chat.completion" and r.json()["usage"]["total_tokens"] > 0

@pytest.mark.parametrize("raw", [b"{not json", b'{"model":"auto","messages":[]}'])
async def test_bad_body_is_400(client, key, raw):
    r = await client.post("/v1/chat/completions", headers=bearer(key), content=raw)
    assert r.status_code == 400 and r.json()["error"]["type"] == "invalid_request_error"

async def test_missing_and_wrong_key_are_401(client): ...  # both give code "invalid_api_key"
async def test_hooks_are_404_when_flag_off(client_no_hooks): ...  # both /api/eval paths
```

- [ ] **Step 2:** Run `uv run pytest tests/integration/test_skeleton.py -q`. Expected: FAIL, services missing.
- [ ] **Step 3:** Implement the files above. `001_core.sql` creates every table in spec section 15, so later tasks add no core tables. Seed `models` with the four real models and the mock ones; mock models are callable only by teams flagged `allow_mock`.
- [ ] **Step 4:** Run the tests. Expected: PASS.
- [ ] **Step 5:** Confirm `git check-ignore .env` prints `.env`, then commit: `feat: walking skeleton with keys, eval hooks and mock provider`.

### Task 2: Real provider adapters

**Files:** Create `providers/{groq,gemini}.py`, `tests/unit/test_adapters.py`, recorded fixtures in `tests/fixtures/`.

**Interfaces (produces):** `Groq(Provider)`, `Gemini(Provider)`, `get_provider(name) -> Provider`, `prepare(body, model) -> dict` on each.

- [ ] **Step 1: Failing tests**

```python
def test_gemini_adds_signature_only_where_missing():
    out = Gemini().prepare(history(call_without_sig, call_with_sig("abc")), "gemini-3.5-flash-lite")
    sigs = [c["extra_content"]["google"]["thought_signature"] for c in tool_calls(out)]
    assert sigs == ["skip_thought_signature_validator", "abc"]

def test_groq_drops_extra_content_and_sets_low_reasoning(): ...   # reasoning_effort == "low" unless the client set it
def test_stream_always_requests_usage(): ...                      # stream_options.include_usage is True
@pytest.mark.parametrize("status,kind", [(500,"server"),(503,"server"),(429,"rate_limit"),(401,"auth"),(404,"auth"),(400,"bad_request")])
def test_status_mapping(status, kind): ...
def test_error_message_never_contains_the_api_key(): ...
```

- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3:** Implement over a shared `openai_like.py` using one pooled `httpx.AsyncClient` per process. Base URLs: `https://api.groq.com/openai/v1` and `https://generativelanguage.googleapis.com/v1beta/openai`. First-token timeout 10 s.
- [ ] **Step 4:** Run. Expected: PASS. Then run `scripts/smoke.py --only providers` once (4 live calls).
- [ ] **Step 5:** Commit `feat: groq and gemini adapters with portable tool history`.

### Task 3: Routing, retries, breaker, chaos

**Files:** Create `gateway/{router,breaker,attempt}.py`, `lua/breaker.lua`; test `tests/unit/test_router.py`, `tests/integration/test_resilience.py`.

**Interfaces (produces):**
- `candidates(team, requested_model, est: TokenEstimate) -> list[ModelRow]`
- `Breaker(redis, scope: str)` with `async allow(provider) -> Literal["yes","probe","no"]`, `async record(provider, ok: bool)`, `async state(provider) -> dict`. Scope is `global` or `chaos:{key_id}`.
- `run_attempts(ctx, call) -> AttemptResult(response, usage, attempts: list[Attempt])`
- `ctx.chaos: set[str]`

- [ ] **Step 1: Failing tests**

```python
async def test_unknown_model_routes_by_policy(...): ...            # "auto" succeeds, header names the model
def test_first_two_candidates_use_different_providers(...): ...    # for all three policies
@pytest.mark.parametrize("name", ["groq", "gemini"])
async def test_chaos_still_succeeds(name): ...                     # 200, and X-Tomato-Provider != name
async def test_429_moves_on_without_breaker_failure(): ...
async def test_400_tries_one_other_provider_then_returns_first_error(): ...
async def test_never_more_than_four_attempts(): ...
async def test_breaker_opens_at_five_failures_and_half_error_rate(clock): ...
async def test_half_open_lets_exactly_one_probe_through(clock):
    await open_breaker(b); clock.advance(15)
    assert sorted(await gather(*[b.allow("p") for _ in range(20)])).count("probe") == 1
async def test_two_good_probes_close_and_failed_probe_doubles_wait(clock): ...  # 15 -> 30, cap 120
async def test_chaos_failures_do_not_open_the_global_breaker(): ...
async def test_failing_groq_five_times_then_gemini_still_succeeds(): ...   # 200 every time
async def test_no_candidate_left_allows_one_last_resort_probe(): ...
```

- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3:** Implement. All breaker decisions happen inside `breaker.lua`, using a time argument so tests control the clock. Values from spec section 6.
- [ ] **Step 4:** Run. Expected: PASS.
- [ ] **Step 5:** Commit `feat: policy routing, fallback, shared circuit breaker, chaos header`.

### Task 4: Streaming, contract test, first deployment

**Files:** Create `gateway/sse.py`, `tests/contract/test_openai_client.py`, `scripts/smoke.py`, `deploy/Caddyfile`; modify `pipeline.py`.

**Interfaces (produces):** `stream_response(ctx, chunks) -> AsyncIterator[bytes]`; `ctx.on_finish(callback)` runs once for success, error or disconnect.

- [ ] **Step 1: Failing tests** with the official `openai` client: streamed text; streamed tool call with whole arguments; tool result sent back; usage chunk present only when asked for; failure before the first token falls back unseen; `mock-cut` yields an error event with code `upstream_stream_interrupted` and no `[DONE]`; disconnect calls `on_finish` with real usage.
- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3:** Implement. Hold chunks until one has content or a tool call, then commit to that provider. Send `Cache-Control: no-cache` and `X-Accel-Buffering: no`.
- [ ] **Step 4:** Run. Expected: PASS.
- [ ] **Step 5:** Deploy with `docker compose -f deploy/compose.yaml up -d --build` on the server. Expected: `uv run python scripts/smoke.py https://<host>` prints `PASS` for providers, completion, stream, tools and chaos. **Needs from the owner: server access and hostname.**
- [ ] **Step 6:** Commit `feat: streaming with safe fallback, contract tests, deployment`.

### Task 5: Rate limits and budgets

**Files:** Create `gateway/{limits,budget}.py`, `lua/{rpm,reserve,settle}.lua`, `common/money.py`; test `tests/unit/test_money.py`, `tests/integration/test_budget.py`.

**Interfaces (produces):**
- `check_rpm(key_id, rpm) -> None` or raises `ApiError(429, "rate_limit_exceeded")`
- `estimate(body, model) -> TokenEstimate(prompt, max_output)`; `cost_micro_inr(model, prompt, completion) -> int`, rounded up
- `reserve(team, model, est) -> Reservation(id, period_key, micro_inr, max_output)` or raises `ApiError(429, "budget_exceeded")`
- `settle(reservation, usage: Usage | None, purpose: Literal["answer","repair","topic","cache_check","eval","shadow"]) -> int`, which also adds one row to the `charges` stream; `rebuild_from_ledger(team_id)`
- `check_provider_cap(provider, pool: Literal["api","shared"]) -> bool`, with 60% kept for `api`

- [ ] **Step 1: Failing tests**

```python
async def test_parallel_calls_cannot_overspend():
    key = await team_with_budget(calls=10)
    codes = [r.status_code for r in await gather(*[ask(key) for _ in range(30)])]
    assert 1 <= codes.count(200) <= 10 and codes.count(200) + codes.count(429) == 30
    assert await spent(key) <= await budget(key)

async def test_rpm_429_has_retry_after(): ...                  # rpm=3: calls 1-3 pass, 4 fails
async def test_token_budget_enforced_separately(): ...
async def test_settle_updates_counter_and_charges_stream_together(): ...
async def test_small_remainder_lowers_max_tokens_and_refuses_below_256(): ...
async def test_missing_usage_is_charged_at_the_reservation(): ...   # mock-nousage
async def test_max_completion_tokens_bounds_the_estimate(): ...
async def test_settles_in_the_period_that_reserved(clock): ...
async def test_stale_reservation_is_charged_after_90s(clock): ...
async def test_counters_rebuild_after_redis_flush(): ...
async def test_redis_down_gives_503_platform_unavailable(): ...
```

- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3:** Implement. Reserve before every attempt at that attempt's model price, and release it when the provider refused the call before doing work. Prompt bound: ASCII characters / 3, plus 1 per non-ASCII character, plus 100, tool schemas included.
- [ ] **Step 4:** Run. Expected: PASS.
- [ ] **Step 5:** Commit `feat: atomic rate limits and reserve-then-settle budgets`.

### Task 6: PII redaction, Hindi included

**Files:** Create `gateway/{redact,numberwords}.py`; test `tests/unit/test_redact.py`, `tests/fixtures/pii_cases.jsonl` (at least 40 labelled cases, a third of them harmless).

**Interfaces (produces):** `redact_text(s, state: RedactionState) -> str`, `redact_body(body) -> tuple[dict, RedactionState]`, `RedactionState.counts: dict[str, int]`.

- [ ] **Step 1: Failing tests**

```python
@pytest.mark.parametrize("s,out", [
  ("call 9876543210", "call [PHONE_1]"),
  ("+91 98765-43210", "[PHONE_1]"),
  ("मेरा नंबर ९८७६५४३२१० है", "मेरा नंबर [PHONE_1] है"),
  ("nau aath saat chhe paanch char teen do ek zero", "[PHONE_1]"),
  ("a@b.co and a@b.co and c@d.in", "[EMAIL_1] and [EMAIL_1] and [EMAIL_2]"),
  ("aadhaar 1234 5678 9012", "aadhaar [AADHAAR_1]"),
  ("pan abcde1234f", "pan [PAN_1]"),
  ("order TOM-1001 for ₹350 on 26/12/2026", "order TOM-1001 for ₹350 on 26/12/2026"),
])
def test_cases(s, out): assert redact_text(s, RedactionState()) == out

def test_content_parts_tool_results_and_tool_arguments_are_redacted(): ...
def test_image_part_is_unsupported_content(): ...
async def test_raw_number_never_leaves(): ...  # mock provider's received body, Redis dump and logs lack it
```

- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3:** Implement. Normalise to a parallel string with an index map back to the original, so only the matched span is replaced. Match 12-digit Aadhaar after phone numbers that carry a 91 prefix.
- [ ] **Step 4:** Run, and print precision and recall on `pii_cases.jsonl` for the README. Expected: PASS.
- [ ] **Step 5:** Commit `feat: PII redaction for Indian formats, Devanagari digits and spoken numbers`.

### Task 7: Blocked topics and JSON-schema repair

**Files:** Create `gateway/{topics,schema_repair}.py`; test `tests/integration/test_guardrails.py`.

**Interfaces (produces):** `check_topics(ctx) -> None` or raises `ApiError(400, "blocked_topic")`; `validate_or_repair(ctx, response) -> response`; `internal_llm(ctx, messages, max_tokens, timeout_s) -> str | None`, which uses the normal router and charges the team.

- [ ] **Step 1: Failing tests:** a direct word is blocked with no LLM call; a classifier "yes" is blocked; a "no" passes; a classifier failure blocks; no topics means no classifier call; `mock-badjson` is repaired exactly once and both calls are charged; two bad answers give 422; schema plus `stream: true` streams only valid JSON.
- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3:** Implement. The classifier must answer with one JSON object: `{"topic": string or null}`. User text goes in a separate message marked as data.
- [ ] **Step 4:** Run. Expected: PASS.
- [ ] **Step 5:** Commit `feat: blocked topics and one-shot schema repair`.

### Task 8: Trace pipeline

**Files:** Create `gateway/trace.py`, `worker/main.py`; test `tests/integration/test_traces.py`.

**Interfaces (produces):** `TraceEvent` with the fields in spec section 11; `emit(event) -> None`, which never awaits; `flush_batch(events) -> int`; a second consumer that copies the `charges` stream to `usage_ledger`, keyed by `charge_id`.

- [ ] **Step 1: Failing tests**

```python
async def test_requests_succeed_while_worker_and_postgres_are_stopped(): ...
async def test_same_event_twice_gives_one_trace(): ...
async def test_same_charge_twice_gives_one_ledger_row(): ...
async def test_dropped_traces_do_not_change_the_ledger(): ...
async def test_unacked_events_are_claimed_after_a_worker_crash(): ...
async def test_poison_event_goes_to_dead_letter_after_five_tries(): ...
async def test_full_local_queue_drops_and_counts(): ...
async def test_ledger_total_equals_redis_spend_after_drain(): ...
```

- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3:** Implement: Redis Stream `traces`, group `writers`, batches of 100 or 500 ms.
- [ ] **Step 4:** Run. Expected: PASS.
- [ ] **Step 5:** Commit `feat: async trace pipeline with idempotent writes`.

### Task 9: Refund policy and ledger

**Files:** Create `agent/{policy,ledger}.py`, `migrations/002_shop.sql`, `seeds/shop.sql`; test `tests/unit/test_policy.py`, `tests/integration/test_ledger.py`.

**Interfaces (produces):**
- `Reason = Literal["missing","wrong","damaged","cold","late"]`
- `quote(order, item_ids, reason, claims_30d, now) -> Quote(eligible, amount_paise, needs_review, why)`
- `issue(customer_id, order_id, item_ids, reason) -> Refund(id, status, amount_paise, already_existed)`
- `new_sandbox(session_id) -> Customer` with fresh orders delivered one hour ago; `review(refund_id, approve: bool, actor)`

- [ ] **Step 1: Failing tests:** 100% for missing, wrong and damaged; 50% for cold; ₹50 for late, once per order; combined refunds never exceed the amount paid; refused after 48 hours; an order total of ₹500 is automatic and ₹500.01 is `pending_review`, also when split over two claims; a rejected item cannot be refunded by the agent; two sandboxes share nothing; the fourth claim in 30 days is reviewed; another customer's order is refused; 20 parallel `issue` calls give one refund; the same item twice in one call is paid once; refunding item A and then A+B pays B only.
- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3:** Implement. `issue` locks the order row, recomputes the quote and inserts in one transaction.
- [ ] **Step 4:** Run. Expected: PASS.
- [ ] **Step 5:** Commit `feat: refund policy and one-refund-per-item ledger`.

### Task 10: Refund agent

**Files:** Create `agent/{app,tools,loop,reply_check}.py`, `agent/templates/chat.html`; test `tests/integration/test_agent.py`.

**Interfaces (produces):** `POST /agent/api/chat {session_id, message, chaos_after_refund?: provider}` returning `{reply, refunds, trace_ids}`; `run_turn(session, message) -> TurnResult`; `reply_matches_ledger(reply, refunds) -> bool`.

- [ ] **Step 1: Failing tests**

```python
async def test_provider_dies_after_refund_still_one_refund():
    r = await chat("My biryani was cold, order TOM-1001", chaos_after_refund="groq")
    assert r["reply"] and await refund_count("TOM-1001") == 1

async def test_model_asking_for_a_bigger_amount_changes_nothing(): ...
async def test_other_customers_order_is_refused(): ...
async def test_false_refund_claim_is_replaced_by_ledger_message(): ...
async def test_quoted_price_before_a_refund_is_allowed(): ...
async def test_restart_resumes_from_saved_step(): ...
async def test_all_models_down_gives_ledger_message_and_opens_case(): ...
async def test_loop_stops_after_six_steps(): ...
```

- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3:** Implement. The agent holds one gateway key and no provider key. Tool results are saved under `(session_id, turn, step, call_index)` before the next model call.
- [ ] **Step 4:** Run. Expected: PASS. Redeploy and run the smoke script.
- [ ] **Step 5:** Commit `feat: refund agent that survives provider loss`.

### Task 11: Semantic cache

**Files:** Create `gateway/{cache,factcheck,embed}.py`; test `tests/unit/test_factcheck.py`, `tests/integration/test_cache.py`, `tests/fixtures/near_miss.jsonl` (at least 40 pairs, half true rewordings).

**Interfaces (produces):** `eligibility(ctx) -> str | None` (a bypass reason, or None); `facts(text) -> Facts(numbers, negated, polarity)`; `lookup(ctx) -> CacheResult(status, reason, response)`; `store(ctx, response)`; `embed(text) -> list[float]` with 384 numbers, in a thread pool of 2.

- [ ] **Step 1: Failing tests:** a rewording hits; a changed number, date or amount misses; "refund" and "do not refund" miss; "mat karo" and "nahi" count as negation; Mumbai and Delhi miss through the meaning check; a verifier timeout is a miss; team B never sees team A's entry; tools, redacted PII and "my order" bypass; a truncated answer is not stored; expiry and threshold are respected; a hit streams correctly and costs 0; an exhausted budget gets 429 even when a hit exists.
- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3:** Implement with `sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2` through fastembed, baked into the image at build time.
- [ ] **Step 4:** Run, and record hit rate and wrong-hit count on `near_miss.jsonl`. Expected: PASS with 0 wrong hits.
- [ ] **Step 5:** Commit `feat: semantic cache with fact and meaning checks`.

### Task 12: Prompt registry, evals, gate

**Files:** Create `gateway/prompts.py`, `control/prompts_api.py`, `evals/{runner,scoring,gate}.py`, `seeds/{prompts,dataset}.sql`; test `tests/integration/test_evals.py`.

**Interfaces (produces):** `render(ref: {name, version?, variables}) -> str`; `create_version(name, template, variables) -> int`; `start_run(dataset_id, versions, models) -> run_id`; `can_promote(name, version) -> tuple[bool, str]`; `promote(name, version, actor, override_reason=None)`.

- [ ] **Step 1: Failing tests:** a missing variable gives 400 naming it; versions cannot be edited; promotion reaches the gateway within 2 seconds; 2 versions by 2 models by 12 items gives 48 results; a killed runner finishes without repeating items; a pinned model never falls back; a worse version is refused with both scores in the message; one model two items worse is refused even if the average is equal; rollback to a formerly live version needs no run; the first version needs a finished run; an override without a reason is refused; an override is in `audit_log`.
- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3:** Implement. The runner paces itself to each provider's configured RPM and waits on a 429 without failing the item.
- [ ] **Step 4:** Run. Expected: PASS. Then one live run, about 48 calls, only after the paid quota is on.
- [ ] **Step 5:** Commit `feat: prompt registry, eval runs and promotion gate`.

### Task 13: Admin UI and dashboard

**Files:** Create `control/{auth,metrics}.py`, `control/templates/*`, `control/static/*`; test `tests/integration/test_control.py`.

**Interfaces (produces):** `spend_by_team(period)`, `latency(period) -> {p50, p95}`, `error_rate(period)`, `cache_stats(period)`, `provider_health()`. Task 15 reuses these. Pages: overview, teams, routes, prompts, evals, traces, one trace, refund review queue.

- [ ] **Step 1: Failing tests:** metrics match a hand-computed fixture; `judge` can create at most 3 teams of ₹20 and change only its own; `judge` cannot read full trace text of other visitors; a form post without a CSRF token is 403; a key is shown once and only its hash is stored; a budget change reaches the gateway within 2 seconds; simulated-provider traffic is excluded by default; model output is escaped on the trace page.
- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3:** Implement, with the daily job from spec section 11 in the worker. Read the `dataviz` skill before the charts.
- [ ] **Step 4:** Run. Expected: PASS. Check every page in a browser at desktop and phone width.
- [ ] **Step 5:** Commit `feat: admin UI and observability dashboard`.

### Task 14: Judge lab

**Files:** Create `control/lab.py`, `control/templates/lab.html`; test `tests/integration/test_lab.py`.

**Interfaces (produces):** `POST /api/lab/{refund-failover,budget-race,near-miss,hindi-pii,breaker}` returning `{passed, facts: list[str], trace_ids}`.

- [ ] **Step 1: Failing tests:** each experiment returns counts read from the ledger or traces, not fixed text; `passed` is false when the counts are wrong; the per-IP limit gives 429; each run uses a fresh order or team.
- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3:** Implement the five experiments in spec section 14. Label the two that use the simulated provider.
- [ ] **Step 4:** Run. Expected: PASS. Redeploy and try all five in a private window.
- [ ] **Step 5:** Commit `feat: public lab that lets a visitor break the platform`.

### Task 15: MCP server and "Ask the platform"

**Files:** Create `control/mcp_server.py`; test `tests/integration/test_mcp.py`.

**Interfaces (consumes):** Task 13's metric functions.

- [ ] **Step 1: Failing tests** with the `mcp` client: lists the five tools in spec section 12; `top_spenders("yesterday")` matches SQL in IST; no token gives 401; the database role cannot write; "Ask the platform" answers with the same number.
- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3:** Implement with `MCPServer` from `mcp` 2.x over Streamable HTTP. Check its current docs first.
- [ ] **Step 4:** Run. Expected: PASS. Connect one real MCP client to the live URL.
- [ ] **Step 5:** Commit `feat: read-only MCP server over platform data`.

### Task 16: A/B routing

**Files:** Create `gateway/experiments.py`, control pages; test `tests/integration/test_ab.py`.

**Interfaces (produces):** `assign(experiment, user_key) -> "A" | "B"`; `POST /v1/feedback {trace_id, score: 1 | -1}`.

- [ ] **Step 1: Failing tests:** the same user always gets the same arm; 1,000 users at 50% land between 450 and 550; arms never share cache entries; an arm cannot use a version that failed the gate; another team cannot score a trace; per-arm metrics match a fixture.
- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3:** Implement. The arm comes from SHA-256 of experiment ID plus the `user` field, or the trace ID if there is none.
- [ ] **Step 4:** Run. Expected: PASS.
- [ ] **Step 5:** Commit `feat: A/B routing with online metrics`.

### Task 17: Load test and documents

**Files:** Create `scripts/loadtest.py`, `README.md`, `ARCHITECTURE.md`.

- [ ] **Step 1:** Write `loadtest.py`: 50 concurrent streams for 60 seconds against `mock-fast`, cache on and off. Prints p50 and p95 overhead and the machine type.
- [ ] **Step 2:** Run it on the server. Target p95 under 50 ms. If it misses, profile and fix, then record the real number either way.
- [ ] **Step 3:** Write the README: setup, `.env.example`, test logins, feature status, load numbers, PII and cache scores, known limits, AI usage log.
- [ ] **Step 4:** Write ARCHITECTURE.md: diagram, data model, trade-offs, breaker states, hot path, 10x order.
- [ ] **Step 5:** Run the full suite and the live smoke script, and scan the git history for secrets. Expected: all pass, none found.
- [ ] **Step 6:** Commit `docs: readme, architecture and measured numbers`.

### Task 18: Shadow traffic (only if time remains)

**Files:** Create `worker/shadow.py`; test `tests/integration/test_shadow.py`.

- [ ] **Step 1: Failing tests:** the user's latency is unchanged when the candidate hangs; tools are never run; the daily cap stops calls; the report compares latency, cost and agreement.
- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3:** Implement from a separate stream, `shadow`.
- [ ] **Step 4:** Run. Expected: PASS.
- [ ] **Step 5:** Commit `feat: shadow traffic with comparison report`.
