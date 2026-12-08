-- Phase 2: live paper trading. Run once in Supabase > SQL Editor (paper-desk project),
-- after schema.sql. Running it again is safe.

-- Proposals now go: open (voting) -> active (in the trade) -> closed
alter table public.forex_proposals drop constraint if exists forex_proposals_status_check;
alter table public.forex_proposals add constraint forex_proposals_status_check
  check (status in ('open', 'active', 'closed', 'cancelled'));
alter table public.forex_proposals add column if not exists entry_time timestamptz;
alter table public.forex_proposals add column if not exists signal text;
alter table public.forex_proposals add column if not exists breakeven boolean not null default false;
alter table public.forex_proposals add column if not exists exit_time timestamptz;
alter table public.forex_proposals add column if not exists exit_price numeric;
alter table public.forex_proposals add column if not exists exit_reason text;
create unique index if not exists forex_proposals_unique_signal
  on public.forex_proposals (version, pair, entry_time);

-- Each member has one paper account per version, plus an "agents alone" shadow balance
create table if not exists public.forex_accounts (
  user_id uuid references public.forex_members on delete cascade,
  version text not null check (version in ('strict', 'balanced', 'aggressive')),
  start_balance numeric not null,
  balance numeric not null,          -- follows your Take / Skip votes
  shadow_balance numeric not null,   -- what the agents alone would have done
  started_at timestamptz not null default now(),
  primary key (user_id, version)
);

-- One row per member per proposal: how much of their money it would move
create table if not exists public.forex_positions (
  proposal_id bigint references public.forex_proposals on delete cascade,
  user_id uuid references public.forex_members on delete cascade,
  version text not null,
  units numeric not null,
  risk_usd numeric not null,
  taken boolean,                    -- null until the vote window closes
  pnl numeric,                      -- filled in when the trade finishes
  primary key (proposal_id, user_id)
);

-- Small notes the runner keeps between runs (e.g. when it last checked)
create table if not exists public.forex_runner_state (
  key text primary key,
  value jsonb not null,
  updated_at timestamptz not null default now()
);

-- Restart my paper accounts using my current split
create or replace function public.forex_reset_accounts() returns void
language plpgsql security definer set search_path = public as $$
begin
  if not forex_is_member() then raise exception 'members only'; end if;
  delete from forex_accounts where user_id = auth.uid();
  insert into forex_accounts (user_id, version, start_balance, balance, shadow_balance)
  select a.user_id, a.version, m.paper_balance * a.pct / 100, m.paper_balance * a.pct / 100, m.paper_balance * a.pct / 100
    from forex_allocations a join forex_members m on m.user_id = a.user_id
   where a.user_id = auth.uid();
end $$;
grant execute on function public.forex_reset_accounts() to authenticated;

-- Row rules: everyone sees only their own accounts and positions
alter table public.forex_accounts     enable row level security;
alter table public.forex_positions    enable row level security;
alter table public.forex_runner_state enable row level security;

drop policy if exists "own accounts" on public.forex_accounts;
create policy "own accounts" on public.forex_accounts
  for select to authenticated using (user_id = auth.uid() and forex_is_member());

drop policy if exists "own positions" on public.forex_positions;
create policy "own positions" on public.forex_positions
  for select to authenticated using (user_id = auth.uid() and forex_is_member());

drop policy if exists "members read runner state" on public.forex_runner_state;
create policy "members read runner state" on public.forex_runner_state
  for select to authenticated using (forex_is_member());

-- Website (signed-in users) can read; the agents (service role) can do everything
grant select on public.forex_accounts, public.forex_positions, public.forex_runner_state to authenticated;
grant usage on schema public to service_role;
grant all on public.forex_settings, public.forex_members, public.forex_allocations, public.forex_proposals,
  public.forex_votes, public.forex_accounts, public.forex_positions, public.forex_runner_state to service_role;
grant usage, select on sequence public.forex_proposals_id_seq to service_role;

notify pgrst, 'reload schema';
