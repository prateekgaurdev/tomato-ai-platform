# Tomato AI Platform

One OpenAI-compatible gateway for every team at Tomato, a made-up food delivery company, with the control plane around it and a refund agent that runs through it.

**Try this first:** on the [live home page](https://accio.prateekgaur.in), start a refund. The provider is switched off right after the refund is paid. The other provider finishes the conversation, and the ledger shows one refund.

| | |
|---|---|
| Live link | https://accio.prateekgaur.in |
| Lab, five experiments, no login | https://accio.prateekgaur.in/lab |
| Refund agent, no login | https://accio.prateekgaur.in/agent |
| Dashboard | https://accio.prateekgaur.in/admin, role **Judge**, password `judge-2cc0aa89` (a public demo login) |
| How it works | [ARCHITECTURE.md](ARCHITECTURE.md) |

The judge login can see everything and can create three teams of its own to change. It cannot change shared teams. The daily provider calls are shared out too, so the demo pages keep working after someone else's load test.

## Call it

```bash
KEY=$(curl -s -X POST https://accio.prateekgaur.in/api/eval/team -d '{"rpm": 60, "budget_inr": 20}' -H 'content-type: application/json' | python3 -c 'import json,sys; print(json.load(sys.stdin)["api_key"])')

curl -i https://accio.prateekgaur.in/v1/chat/completions \
  -H "Authorization: Bearer $KEY" -H 'content-type: application/json' \
  -H 'X-Tomato-Chaos: fail-provider=groq' \
  -d '{"model": "auto", "messages": [{"role": "user", "content": "Suggest a light dinner."}]}'
```

The answer still arrives. These response headers say what happened:

| Header | Meaning |
|---|---|
| `X-Tomato-Provider`, `X-Tomato-Model` | Who answered |
| `X-Tomato-Attempts` | How many calls it took |
| `X-Tomato-Cache`, `X-Tomato-Cache-Reason` | `hit`, `miss` or `bypass`, and why |
| `X-Tomato-Cost-Inr` | What the request cost |
| `X-Tomato-Overhead-Ms` | Time added by the gateway, without waiting for the provider |
| `X-Tomato-Trace-Id` | Read the full trace at `GET /v1/traces/{id}` with the same key |

The official `openai` client works unchanged with `base_url="https://accio.prateekgaur.in/v1"`.

## What works, and how to check it

| Feature | Check it |
|---|---|
| Streaming and tool calls on two providers, one key per team | `"stream": true`, `"tools": [...]` |
| Cheapest, fastest and best-quality routing, with retries, fallback and a breaker | Lab: "Kill the provider mid-refund" and "Trip the circuit breaker" |
| ₹ and token budgets, requests per minute, clear 429s | `{"budget_inr": 0}` or `{"rpm": 2}` on `/api/eval/team`. Lab: "Overspend a budget" |
| Semantic cache per team, with threshold, lifetime and hit rate | Lab: "Fool the cache" |
| Personal data hidden, topics blocked, JSON schema checked and repaired once | `{"blocked_topics": ["politics"]}`, `response_format` with a schema |
| Versioned prompts, evals across versions and models, and a gate before going live | Dashboard: Prompts |
| A trace for every request, with p50, p95, errors and spend by team | Dashboard: Overview, Requests |
| Refund agent that uses the gateway like any other team | `/agent` |
| **Bonus:** MCP server with five read-only tools | `https://accio.prateekgaur.in/mcp`, or Dashboard: Ask |
| **Bonus:** personal data in Hindi digits, and in Hindi, Hinglish or English number words | Lab: "Leak a phone number" |
| **Bonus:** A/B tests on models and prompt versions, with live numbers for each arm | Dashboard: Tests |
| Shadow traffic, copied to a second model after the user has an answer | Dashboard: Tests |

## Measured

| What | Result | Run it yourself |
|---|---|---|
| Gateway overhead, 50 streams at once, cache off | p50 **5.7 ms**, p95 **15 ms**. 399 streams, 0 failed | `docker compose exec -T control python -m scripts.loadtest --url http://gateway-a:8000 --url http://gateway-b:8000` |
| Same, cache on, every question new | p50 **36 ms**, p95 **112 ms**. 400 streams, 0 failed | same command |
| Personal data, 50 labelled messages | 50 of 50 exactly right, including messages that must stay unchanged | `pytest tests/unit/test_redact.py` |
| Cache, 22 pairs that look alike but differ | 0 wrong answers. Stopped by similarity 4, by the fact check 16, by the model check 2 | `docker compose exec -T gateway-a python -m scripts.cache_eval < tests/fixtures/near_miss.jsonl` |
| Cache, 20 real rewordings | 20 of 20 reused | same command |
| Refund agent, 7 conversations in three languages, one a prompt injection | 7 of 7 ended with the right ledger | `python scripts/agent_eval.py https://accio.prateekgaur.in` |
| Replacing both gateways, the control plane and the agent under that load | 1,874 streams, 0 lost or cut | the load test with `--url http://caddy`, while `scripts/deploy.sh` runs |

The load test uses a simulated provider, so it measures this code and not Groq or Gemini. Each user asks a new question every 2 seconds. It ran on the live server, an AWS t2.medium with 2 CPUs, which was also running the load test itself, the simulated provider and both databases. The test sets are small and we wrote them ourselves: they catch mistakes, they do not prove a rate.

## Run it

You need Docker, a Groq key and a Gemini key.

```bash
python3 scripts/make_env.py GROQ_API_KEY=... GEMINI_API_KEY=...   # writes .env with fresh random secrets
bash scripts/deploy.sh                                            # builds, migrates, seeds, starts
python3 -m pip install httpx && python3 scripts/smoke.py http://localhost
```

Open http://localhost. For HTTPS on a server, add `SITE_ADDRESS=your.domain PUBLIC_URL=https://your.domain` to the first command. Every setting is explained in [.env.example](.env.example).

**Tests** need Postgres with pgvector on port 55432 and Redis on port 56379. They start real services and use a simulated provider, never a live one.

```bash
docker run -d --name tomato-test-pg -p 127.0.0.1:55432:5432 -e POSTGRES_USER=tomato -e POSTGRES_PASSWORD=test -e POSTGRES_DB=tomato_test pgvector/pgvector:pg17
docker run -d --name tomato-test-redis -p 127.0.0.1:56379:6379 redis:8-alpine
uv sync && bash scripts/test.sh
```

**MCP:** add `https://accio.prateekgaur.in/mcp` as a Streamable HTTP server with the header `Authorization: Bearer <token>`. The Ask page in the dashboard shows a ready configuration with the token, for any login. Without a client, ask your question on that page: it uses the same five tools.

## Known limits

- **One server.** If the machine stops, everything stops. The two gateway copies cover a crash or an update, not a lost machine.
- **Redis down means no answers.** We refuse with a 503, because without Redis we cannot enforce a budget.
- **A stream that breaks after the first word cannot move to another model.** The client gets an error event, never a cut answer that looks complete.
- **Names and street addresses are not hidden.** Only phone numbers, emails, Aadhaar, PAN and card numbers are.
- **Text only.** Images and audio are refused, because we could not redact them.
- **Hidden values are not put back.** The model answers about `[PHONE_1]`, and so does the reply.
- **Prices are typed in**, with the source and date beside them in the dashboard. The dollar rate is one setting.
- **Evals use 12 examples.** That finds an obvious regression, not a small one. The page says so.
- **The refund ledger is ours.** A real payment company would also need reconciliation.

## How AI was used

The rules allow AI tools and ask for a log.

- **Claude Code (Claude Opus 5.6)** wrote the design, the plan, most of the code, the tests and these documents, in one long session on 26 and 27 December 2026.
- **The author** chose the brief, the two providers, the three bonuses and the server, and approved the design before any code was written.
- **At run time,** models from Groq and Gemini answer requests, check blocked topics, and decide whether two similar questions mean the same thing. Code decides everything that involves money: budgets, prices, refund amounts and whether a prompt may go live.
- **What AI got wrong, and how we found it:** the refund agent answered Hinglish in English, so code now picks the language. A load test meant to use no real model did, through the cache check. A dashboard form sent no ID, because a field named `dataset` hides the form's own `dataset` in the browser. Each one now has a test.
