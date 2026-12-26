create extension if not exists vector;

-- Teams and keys ------------------------------------------------------------
create table teams (
  id              uuid primary key default gen_random_uuid(),
  name            text not null,
  kind            text not null default 'team',      -- team | demo | eval | judge | lab | system
  rpm             int  not null default 60,
  budget_micro    bigint,                            -- micro-rupees per period, null = no limit
  budget_tokens   bigint,                            -- tokens per period, null = no limit
  period          text not null default 'month' check (period in ('month','day')),
  cache_enabled   boolean not null default true,
  cache_threshold real not null default 0.78,
  cache_ttl_s     int  not null default 3600,
  blocked_topics  text[] not null default '{}',
  default_route   text not null default 'default',
  allow_mock      boolean not null default false,
  pool            text not null default 'api' check (pool in ('api','shared')),
  owner           text,                              -- judge session that created it
  expires_at      timestamptz,
  created_at      timestamptz not null default now()
);

create table api_keys (
  id          uuid primary key default gen_random_uuid(),
  team_id     uuid not null references teams on delete cascade,
  label       text not null default 'default',
  key_hash    text not null unique,                  -- SHA-256; the raw key is shown once and never stored
  prefix      text not null,
  revoked_at  timestamptz,
  created_at  timestamptz not null default now()
);
create index on api_keys (team_id);

-- Models and routes ---------------------------------------------------------
create table models (
  name        text primary key,
  provider    text not null,
  in_usd      numeric(10,4) not null,                -- USD per 1M input tokens
  out_usd     numeric(10,4) not null,
  quality     int  not null,                         -- 0-100, admin-editable
  seed_ms     int  not null,                         -- starting guess for time to first token
  reasoning   boolean not null default false,
  enabled     boolean not null default true,
  price_source text not null default '',
  price_date   date
);

create table routes (
  team_id      uuid not null references teams on delete cascade,
  name         text not null,
  policy       text not null check (policy in ('cheapest','fastest','best_quality')),
  models       text[],                               -- null = every enabled model
  shadow_model text,
  shadow_pct   int not null default 0 check (shadow_pct between 0 and 100),
  primary key (team_id, name)
);

-- Prompts and evals ---------------------------------------------------------
create table prompts (
  id           uuid primary key default gen_random_uuid(),
  team_id      uuid not null references teams on delete cascade,
  name         text not null,
  live_version int,
  unique (team_id, name)
);
create table prompt_versions (
  prompt_id  uuid not null references prompts on delete cascade,
  version    int  not null,
  template   text not null,
  variables  text[] not null default '{}',
  note       text not null default '',
  was_live   boolean not null default false,
  created_at timestamptz not null default now(),
  primary key (prompt_id, version)
);
create table datasets (
  id      uuid primary key default gen_random_uuid(),
  team_id uuid not null references teams on delete cascade,
  name    text not null,
  labels  text[] not null default '{}',
  unique (team_id, name)
);
create table dataset_items (
  id         uuid primary key default gen_random_uuid(),
  dataset_id uuid not null references datasets on delete cascade,
  position   int not null,
  variables  jsonb not null,
  expected   text not null
);
create table eval_runs (
  id          uuid primary key default gen_random_uuid(),
  team_id     uuid not null references teams on delete cascade,
  prompt_id   uuid not null references prompts on delete cascade,
  dataset_id  uuid not null references datasets on delete cascade,
  versions    int[] not null,
  models      text[] not null,
  status      text not null default 'queued',        -- queued | running | done | failed
  lease_until timestamptz,
  error       text,
  created_at  timestamptz not null default now(),
  finished_at timestamptz
);
create table eval_results (
  run_id   uuid not null references eval_runs on delete cascade,
  version  int not null,
  model    text not null,
  item_id  uuid not null references dataset_items on delete cascade,
  output   text,
  correct  boolean not null,
  latency_ms int,
  cost_micro bigint not null default 0,
  tokens   int not null default 0,
  trace_id text,
  error    text,
  primary key (run_id, version, model, item_id)      -- lets a killed run resume without repeats
);

-- A/B, feedback, shadow -----------------------------------------------------
create table experiments (
  id         uuid primary key default gen_random_uuid(),
  team_id    uuid not null references teams on delete cascade,
  route      text not null,
  name       text not null,
  split      int not null check (split between 0 and 100),  -- percent sent to arm B
  arm_a      jsonb not null,
  arm_b      jsonb not null,
  active     boolean not null default true,
  created_at timestamptz not null default now()
);
create table feedback (
  trace_id   text primary key,
  team_id    uuid not null,
  score      int not null check (score in (-1, 1)),
  created_at timestamptz not null default now()
);
create table shadow_results (
  trace_id text primary key,
  team_id  uuid not null,
  route    text not null,
  primary_model text not null, shadow_model text not null,
  primary_ms int, shadow_ms int,
  primary_cost bigint, shadow_cost bigint,
  primary_output text, shadow_output text,
  agreement real, error text,
  created_at timestamptz not null default now()
);

-- Traces and money ----------------------------------------------------------
create table traces (
  trace_id text primary key,
  ts timestamptz not null,
  team_id uuid not null, key_id uuid,
  route text, policy text, requested_model text, provider text, model text,
  status int not null, error_code text, stream boolean not null default false,
  attempts jsonb not null default '[]', fallback boolean not null default false,
  prompt_tokens int not null default 0, completion_tokens int not null default 0,
  cost_micro bigint not null default 0,
  ttft_ms int, latency_ms int, overhead_ms real,
  cache_status text, cache_reason text, redactions jsonb not null default '{}',
  prompt_name text, prompt_version int, experiment_id uuid, arm text,
  chaos text, schema_repaired boolean not null default false,
  simulated boolean not null default false, purpose text not null default 'answer',
  parent_id text,                                    -- set on internal calls (topic check, meaning check)
  input jsonb, output text                           -- redacted copies only
);
create index on traces (ts desc);
create index on traces (team_id, ts desc);
create index on traces (parent_id) where parent_id is not null;

create table usage_ledger (                          -- append-only; the bill
  charge_id text primary key,
  trace_id text not null, team_id uuid not null, ts timestamptz not null,
  period_key text not null, provider text not null, model text not null, purpose text not null,
  prompt_tokens int not null, completion_tokens int not null,
  cost_micro bigint not null, source text not null check (source in ('provider','estimated'))
);
create index on usage_ledger (team_id, period_key);
create index on usage_ledger (ts);

-- Semantic cache ------------------------------------------------------------
create table cache_entries (
  id uuid primary key default gen_random_uuid(),
  team_id uuid not null references teams on delete cascade,
  scope_hash text not null,
  query_hash text not null,
  query_text text not null,
  embedding vector(384) not null,
  response jsonb not null,
  created_at timestamptz not null default now(),
  expires_at timestamptz not null,
  unique (team_id, scope_hash, query_hash)
);
create index on cache_entries (team_id, scope_hash, expires_at);

create table audit_log (
  id bigserial primary key,
  ts timestamptz not null default now(),
  actor text not null, action text not null, target text not null,
  detail jsonb not null default '{}'
);
