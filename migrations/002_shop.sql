create schema if not exists shop;
create sequence shop.order_no start 1001;

create table shop.customers (
  id uuid primary key default gen_random_uuid(),
  session_id text not null unique,
  name text not null,
  expires_at timestamptz not null default now() + interval '7 days'
);
create table shop.orders (
  id text primary key default 'TOM-' || nextval('shop.order_no'),
  customer_id uuid not null references shop.customers on delete cascade,
  restaurant text not null,
  scenario text not null default '',                 -- which demo story this order is for
  placed_at timestamptz not null, promised_at timestamptz not null, delivered_at timestamptz,
  paid_paise bigint not null
);
create index on shop.orders (customer_id);
create table shop.order_items (
  order_id text not null references shop.orders on delete cascade,
  line int not null,                                 -- 1, 2, 3: short enough for a model to copy correctly
  name text not null, price_paise bigint not null,
  primary key (order_id, line)
);

create table shop.refunds (
  id uuid primary key default gen_random_uuid(),
  order_id text not null references shop.orders on delete cascade,
  customer_id uuid not null references shop.customers on delete cascade,
  reason text not null check (reason in ('missing','wrong','damaged','cold','late')),
  amount_paise bigint not null check (amount_paise > 0),
  status text not null check (status in ('paid','pending_review','rejected')),
  why text not null default '',
  reviewed_by text, reviewed_at timestamptz,
  created_at timestamptz not null default now()
);
create index on shop.refunds (customer_id, created_at);
-- The two constraints that make a double refund impossible, whatever the model or the network does.
create table shop.refund_items (
  order_id text not null, line int not null,
  refund_id uuid not null references shop.refunds on delete cascade,
  amount_paise bigint not null,
  primary key (order_id, line),                      -- one refund per item, ever
  foreign key (order_id, line) references shop.order_items on delete cascade
);
create unique index one_late_refund_per_order on shop.refunds (order_id) where reason = 'late';

create table shop.cases (
  id uuid primary key default gen_random_uuid(),
  customer_id uuid not null references shop.customers on delete cascade,
  order_id text, reason text not null, status text not null default 'open',
  created_at timestamptz not null default now()
);
create table shop.agent_steps (                      -- every model reply and tool result, saved before the next step
  session_id text not null, seq int not null,
  message jsonb not null, trace_id text, meta jsonb not null default '{}',
  created_at timestamptz not null default now(),
  primary key (session_id, seq)
);
