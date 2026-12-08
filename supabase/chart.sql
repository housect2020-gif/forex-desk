-- Chart data for the "What the agents see" chart. Run once in SQL Editor (paper-desk).
-- The live agents save recent candles, zones and trends here on every run.
create table if not exists public.forex_chart (
  pair text primary key,
  payload jsonb not null,
  updated_at timestamptz not null default now()
);
alter table public.forex_chart enable row level security;
drop policy if exists "members read charts" on public.forex_chart;
create policy "members read charts" on public.forex_chart
  for select to authenticated using (forex_is_member());
grant select on public.forex_chart to authenticated;
grant all on public.forex_chart to service_role;
notify pgrst, 'reload schema';
