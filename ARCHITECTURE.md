# Architecture

```mermaid
flowchart TB
    client([Any OpenAI client]) --> caddy
    visitor([Browser or MCP client]) --> caddy
    caddy[Caddy: HTTPS, one hostname]
    caddy -->|/v1| gw[Gateway, two copies]
    caddy -->|/agent| agent[Refund agent]
    caddy -->|everything else| control[Control: dashboard, API, lab, MCP]
    agent -->|an ordinary team key| gw
    control -->|lab, Ask| gw
    evals[Eval runner] -->|model pinned, no fallback| gw
    gw --> groq[(Groq)]
    gw --> gemini[(Gemini)]
    gw <--> redis[(Redis: limits, budgets, breaker, queues)]
    gw --> pg[(Postgres with pgvector)]
    redis --> worker[Worker]
    worker --> pg
    agent --> pg
    control --> pg
```

| Service | One job | If it stops |
|---|---|---|
| gateway | Answer LLM requests | The other copy takes over |
| control | Teams, prompts, dashboard, lab, MCP | Live traffic continues |
| worker | Move traces and charges from Redis to Postgres | They wait in Redis, then catch up |
| evals | Compare prompt versions and models | The run continues from its last finished item |
| agent | Refund conversations | Paid refunds stay recorded, and the conversation resumes |

It is one Python codebase and one Docker image. We did not build on LiteLLM: budgets under parallel load and breaker behaviour are the parts we wanted to get right and be able to explain.

## The hot path

The whole path is in [`pipeline.py`](tomato/gateway/pipeline.py), from `chat` to `reply`.

1. **Authenticate.** Hash the key and read the team's settings from Redis.
2. **Rate limit.** A sliding 60-second window per key, in one Redis script.
3. **Money left?** A team with no budget gets a 429, even for a cached answer.
4. **Prompt.** Fill in the live version of a stored prompt, or the version of the A/B arm.
5. **Redact.** From here on, only the redacted text exists.
6. **Blocked topics.**
7. **Cache.**
8. **Route.** Order the models by the team's policy.
9. **Attempt.** Reserve money, call, retry or move on, settle with real usage.
10. **Check the JSON schema**, and repair once.
11. **Answer, and queue the trace.**

**Where it ends:** the hot path ends when the last byte is sent and the trace is on a queue in memory. Writing traces, copying shadow traffic and running evals all happen after that, in other processes. If the queue is full, a trace is dropped and counted. A customer never waits for our bookkeeping.

`X-Tomato-Overhead-Ms` is the time to the first byte minus every wait for a provider.

## Routing

| Policy | Order |
|---|---|
| `cheapest` | Estimated ₹ for this request |
| `fastest` | Recent time to first token. An old reading fades over 10 minutes, so a slow model gets another chance |
| `best_quality` | A quality score that an admin sets |

The first two choices are from different providers, unless one is resting after a 429.

| What went wrong | What we do | Counts against the breaker |
|---|---|---|
| Connection error or 5xx | Try once more after a short random pause, then the next model | Yes |
| Timeout | The next model at once: the caller has waited long enough | Yes |
| 429 | The next model at once. This one is not called again until the time the provider named, by any request | No |
| 401, 403, 404 | The next model | Yes |
| 400 | One other provider, because some 400s are one provider's own rule | No |

**When everyone says 429:** free limits are per minute, so "try again in 6 seconds" is common. If a provider will be ready within 25 seconds, the request waits and tries again. Otherwise the caller gets a 503 with an honest `Retry-After`. One request makes at most 12 calls in total, and a model whose provider just broke goes to the end of the list.

**Our own daily limit.** Each provider has a daily number of calls that we allow ourselves, and it is shared out: one team can use 30% of it, all outside callers together 75%, evals 20%, and our demo pages 40%. So one busy key cannot use up the platform for the others, and the demo pages always have at least a quarter left. A 429 from the provider does not count.

**Tool calls across providers.** Gemini rejects a history of tool calls made by Groq, because it expects its own signature on each one. The Gemini adapter adds the documented placeholder. Without it, no agent could move from Groq to Gemini in the middle of a conversation.

**Streams.** We hold the stream until the first real token. A failure before that is invisible to the caller. After it we send an error event and leave out `[DONE]`.

## The circuit breaker

```mermaid
stateDiagram-v2
    [*] --> closed
    closed --> open: 5 failures, and at least half of all calls, within 30 s
    open --> half_open: after 15 s
    half_open --> closed: 2 tests in a row succeed
    half_open --> open: a test fails, and the wait doubles (up to 120 s)
```

- Its state is in Redis and changes inside one Lua script, so both gateway copies always agree.
- In half-open, exactly one request holds the test slot. The others keep skipping the provider, so a provider that is just coming back is not flooded.
- If every provider is behind an open breaker, one request may test early. Refusing everyone would be worse.
- Failures caused by the chaos header count in a separate breaker for that key. One tester cannot take a provider away from anybody else.

## Budgets

The hard case is many requests at the same moment. Reading the balance and then spending it is two steps, and between them another request can spend the same rupee.

So a request **reserves** first. One Redis script checks `spent + reserved + this estimate` against the limit and records the hold in the same step. After the answer, another script swaps the hold for the real cost and writes the charge, also in one step. The lab sends 30 calls at once against a budget for 10, and shows how many got through.

- Money is whole micro-rupees. There are no floats.
- If the caller disconnects, we keep reading for up to 20 seconds to learn the real usage.
- If usage is unknown, we charge the hold, never zero, and mark it `estimated`.
- If a process dies, the worker charges its holds after 90 seconds.
- If Redis loses its memory, counters are rebuilt from the Postgres ledger before that team is served.

## How the cache avoids wrong answers

Similarity alone is not safe: "refund ₹500" and "refund ₹5,000" look almost identical to an embedding. An answer is reused only if it passes every gate.

1. **May this be cached at all?** Not if it has tools, earlier turns, personal data, an order number, "my order", or words such as "today".
2. **Same scope.** Same team, system prompt, model, settings, blocked topics and A/B arm. The team ID is part of the key and of the query.
3. **Similar enough.** Local multilingual embeddings, with a threshold per team (0.78 by default).
4. **Same facts, checked by code.** Numbers and their order, negation, and opposites such as on and off, in English, Hindi and Hinglish.
5. **Same meaning, checked by a small model.** Anything but a clear yes within 1.5 seconds is a miss.

The threshold can be low because gates 4 and 5 follow it. The [README](README.md#measured) has the score on labelled pairs. Every miss records its reason.

## Guardrails

- **Personal data** is found by code, not by a model. Digits from any script become 0 to 9 first, invisible characters are removed, and number words are joined, including "double nau". Keys inside JSON are checked as well as values, and message fields we do not know are dropped, so nothing can travel in them. The redacted copy is the only one that reaches a provider, Redis, Postgres or a log.
- **Blocked topics:** a word match blocks at once. Otherwise a small model decides. If it cannot answer, we refuse.
- **JSON schema:** checked here, whatever the provider claims. The errors go back to the model once.

## Prompts and evals

Versions never change after they are saved. "Live" is a pointer, so going live or back needs no deploy.

A version may go live only if a finished eval on the same examples shows average accuracy at least equal to the live version, with no single model more than one example worse. An admin can override this with a written reason, which is logged. Going back to an earlier live version is always allowed.

## The refund agent

**The model talks. The code pays.** No tool accepts an amount, and the customer comes from the session, not from the chat. Code decides whether a claim is valid, how much it is worth, and whether a person must approve it (above ₹500 on one order, or a fourth claim in 30 days).

**One refund, even when a provider dies halfway:**
- Postgres has a unique constraint on each order item. A second attempt gets the first refund back.
- Every step is saved before the next one starts, so the next model continues from the ledger's result and does not start again.
- Before a reply is sent, code compares its amounts and claims with the ledger. "Refunded" must be true for the order it is said about. If they do not match, the customer gets a message built from the ledger.

## Data

| Tables | Notes |
|---|---|
| `teams`, `api_keys`, `routes`, `models` | Keys are stored as SHA-256 hashes only |
| `prompts`, `prompt_versions`, `datasets`, `dataset_items` | Versions are never edited |
| `eval_runs`, `eval_results` | Unique on run, version, model and item, so a run can resume |
| `experiments`, `feedback`, `shadow_results` | A/B arms, thumbs up or down, comparisons |
| `traces` | Unique by trace ID, so writing twice does no harm |
| `usage_ledger` | The bill. Rows are only added, one per provider call |
| `cache_entries` | `vector(384)`, always read with the team ID |
| `audit_log` | Who changed what |
| `shop.*` | Made-up customers, orders, refunds and saved agent steps |

The worker deletes visitor chats and test teams after 7 days, traces after 45 days, and traces of 429s after 2 days. The bill is never deleted.

The dashboard's metrics and the MCP tools use a database role that can only read.

## Choices we would defend

| Choice | Instead of | Why |
|---|---|---|
| Refuse when Redis is down | Serve without limits | An uncontrolled bill is one of the problems we were asked to solve |
| Reserve a high estimate of the cost | Check the balance, then spend | The hold assumes 2 letters per token, about twice what normal text needs, so parallel requests cannot spend the same rupee. Near the limit, a request that would have fit may be refused |
| Three checks on a cache hit | A high similarity threshold | A high threshold still confuses ₹500 with ₹5,000, and misses real rewordings |
| Embeddings on our own CPU | An embeddings API | No customer text leaves for this, at the price of about 25 ms and 600 MB per gateway |
| Postgres for traces | ClickHouse | One less system at this size |
| Plain JavaScript | A framework | Fewer things to build and to explain |

## At 10 times the traffic

What would break, in order:

1. **Provider limits.** This is already the first limit today. Buy quota, add keys and a third provider.
2. **CPU for embeddings.** They are most of the cost of a cache miss. Move them to their own service. Today a request waits at most 150 ms for its embedding. After that it skips the similarity search and asks a model.
3. **Traces in Postgres.** Percentiles over millions of rows get slow. Move traces to ClickHouse and keep the ledger in Postgres.
4. **One Redis.** Move the queues to a second one, then replicate the first.
5. **One server.** The gateways keep no state of their own, so they can move behind a load balancer. Redis and Postgres become managed services.
