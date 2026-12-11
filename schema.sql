drop table if exists finishes, outbox, uploads;

create table uploads (
  id uuid primary key,
  tenant_id int not null,
  state text not null,
  attempt int not null default 0,
  lease_until timestamptz,
  version_id text,
  size bigint,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);
create index uploads_active on uploads (state, lease_until) where state in ('UPLOADED', 'SCANNING');

create table outbox (
  id bigserial primary key,
  topic text not null,
  key text not null,
  payload jsonb not null,
  traceparent text,
  created_at timestamptz not null default now(),
  sent_at timestamptz
);
create index outbox_unsent on outbox (id) where sent_at is null;

create table finishes (
  upload_id uuid not null,
  attempt int not null,
  at timestamptz not null default now()
);
