-- Forex desk tables for your existing Supabase project ("paper-desk").
-- Everything is prefixed forex_ so it sits safely next to your stock desk tables.
--
-- BEFORE RUNNING: replace you@example.com below (one place) with the Google email
-- you sign in with. Then paste this whole file into Supabase > SQL Editor > Run.
-- Running it again later is safe.

-- ---------------------------------------------------------------- settings
create table if not exists public.forex_settings (
  id int primary key default 1 check (id = 1),
  admin_email text not null,
  allow_new_members boolean not null default false,   -- off = only you can get in
  vote_window_minutes int not null default 5
);
insert into public.forex_settings (admin_email)
values (lower('you@example.com'))
on conflict (id) do nothing;

-- ---------------------------------------------------------------- members
create table if not exists public.forex_members (
  user_id uuid primary key references auth.users on delete cascade,
  email text not null,
  role text not null default 'member' check (role in ('admin', 'member')),
  status text not null default 'pending' check (status in ('pending', 'approved', 'blocked')),
  paper_balance numeric not null default 100000,
  default_vote text not null default 'follow' check (default_vote in ('follow', 'skip')),
  created_at timestamptz not null default now()
);

-- ---------------------------------------------------------------- money split across versions
create table if not exists public.forex_allocations (
  user_id uuid references public.forex_members on delete cascade,
  version text not null check (version in ('strict', 'balanced', 'aggressive')),
  pct numeric not null check (pct between 0 and 100),
  updated_at timestamptz not null default now(),
  primary key (user_id, version)
);

-- ---------------------------------------------------------------- trades the agents propose (live, phase 2)
create table if not exists public.forex_proposals (
  id bigint generated always as identity primary key,
  created_at timestamptz not null default now(),
  expires_at timestamptz not null,
  version text not null,
  pair text not null,
  side text not null check (side in ('buy', 'sell')),
  entry numeric not null,
  stop numeric not null,
  target numeric not null,
  stop_pips numeric,
  lots_per_100k numeric,
  votes jsonb not null default '[]',      -- each agent's vote and reason
  status text not null default 'open' check (status in ('open', 'closed', 'cancelled')),
  result_r numeric                        -- filled in when the trade finishes
);

-- ---------------------------------------------------------------- your Take / Skip votes
create table if not exists public.forex_votes (
  proposal_id bigint references public.forex_proposals on delete cascade,
  user_id uuid references public.forex_members on delete cascade,
  choice text not null check (choice in ('take', 'skip')),
  created_at timestamptz not null default now(),
  primary key (proposal_id, user_id)
);

-- ---------------------------------------------------------------- helper checks
create or replace function public.forex_is_member() returns boolean
language sql stable security definer set search_path = public as $$
  select exists (select 1 from forex_members where user_id = auth.uid() and status = 'approved');
$$;

create or replace function public.forex_is_admin() returns boolean
language sql stable security definer set search_path = public as $$
  select exists (select 1 from forex_members where user_id = auth.uid() and role = 'admin' and status = 'approved');
$$;

-- Called by the website right after Google sign-in.
create or replace function public.forex_join() returns json
language plpgsql security definer set search_path = public as $$
declare
  me forex_members;
  s forex_settings;
  em text := lower(coalesce(auth.jwt() ->> 'email', ''));
begin
  if auth.uid() is null then
    return json_build_object('status', 'signed_out');
  end if;
  select * into me from forex_members where user_id = auth.uid();
  if found then
    return json_build_object('status', me.status, 'role', me.role);
  end if;
  select * into s from forex_settings where id = 1;
  if em = s.admin_email then
    insert into forex_members (user_id, email, role, status) values (auth.uid(), em, 'admin', 'approved');
    insert into forex_allocations (user_id, version, pct) values
      (auth.uid(), 'strict', 34), (auth.uid(), 'balanced', 33), (auth.uid(), 'aggressive', 33);
    return json_build_object('status', 'approved', 'role', 'admin');
  end if;
  if not s.allow_new_members then
    return json_build_object('status', 'closed');
  end if;
  insert into forex_members (user_id, email) values (auth.uid(), em);
  return json_build_object('status', 'pending', 'role', 'member');
end $$;

-- Admin actions
create or replace function public.forex_admin_set_member(target uuid, new_status text, new_balance numeric)
returns void language plpgsql security definer set search_path = public as $$
begin
  if not forex_is_admin() then raise exception 'admin only'; end if;
  if target = auth.uid() and new_status <> 'approved' then raise exception 'you cannot lock yourself out'; end if;
  update forex_members
     set status = coalesce(new_status, status),
         paper_balance = coalesce(new_balance, paper_balance)
   where user_id = target;
  if new_status = 'approved' then
    insert into forex_allocations (user_id, version, pct) values
      (target, 'strict', 34), (target, 'balanced', 33), (target, 'aggressive', 33)
    on conflict do nothing;
  end if;
end $$;

create or replace function public.forex_admin_set_open(open_to_new boolean)
returns void language plpgsql security definer set search_path = public as $$
begin
  if not forex_is_admin() then raise exception 'admin only'; end if;
  update forex_settings set allow_new_members = open_to_new where id = 1;
end $$;

-- Members change their own default vote
create or replace function public.forex_set_default_vote(choice text)
returns void language plpgsql security definer set search_path = public as $$
begin
  if not forex_is_member() then raise exception 'members only'; end if;
  update forex_members set default_vote = choice where user_id = auth.uid();
end $$;

-- ---------------------------------------------------------------- row level security
alter table public.forex_settings    enable row level security;
alter table public.forex_members     enable row level security;
alter table public.forex_allocations enable row level security;
alter table public.forex_proposals   enable row level security;
alter table public.forex_votes       enable row level security;

drop policy if exists "members read settings" on public.forex_settings;
create policy "members read settings" on public.forex_settings
  for select to authenticated using (forex_is_member());

drop policy if exists "see self or admin sees all" on public.forex_members;
create policy "see self or admin sees all" on public.forex_members
  for select to authenticated using (user_id = auth.uid() or forex_is_admin());
-- no insert/update/delete policies: changes only go through the functions above

drop policy if exists "own allocations" on public.forex_allocations;
create policy "own allocations" on public.forex_allocations
  for all to authenticated
  using (user_id = auth.uid() and forex_is_member())
  with check (user_id = auth.uid() and forex_is_member());

drop policy if exists "members read proposals" on public.forex_proposals;
create policy "members read proposals" on public.forex_proposals
  for select to authenticated using (forex_is_member());
-- proposals are written by the agents with the service key, which skips these rules

drop policy if exists "read own votes" on public.forex_votes;
create policy "read own votes" on public.forex_votes
  for select to authenticated using (user_id = auth.uid());

drop policy if exists "vote while open" on public.forex_votes;
create policy "vote while open" on public.forex_votes
  for insert to authenticated
  with check (
    user_id = auth.uid() and forex_is_member()
    and exists (select 1 from forex_proposals p
                where p.id = proposal_id and p.status = 'open' and p.expires_at > now())
  );

drop policy if exists "change vote while open" on public.forex_votes;
create policy "change vote while open" on public.forex_votes
  for update to authenticated
  using (user_id = auth.uid())
  with check (
    user_id = auth.uid()
    and exists (select 1 from forex_proposals p
                where p.id = proposal_id and p.status = 'open' and p.expires_at > now())
  );

-- Newer Supabase projects don't open new tables to signed-in users automatically.
-- These grants let the website reach the tables; the row rules above still decide which rows.
grant usage on schema public to authenticated;
grant select on public.forex_settings, public.forex_members, public.forex_proposals to authenticated;
grant select, insert, update on public.forex_allocations, public.forex_votes to authenticated;

grant execute on function public.forex_join() to authenticated;
grant execute on function public.forex_admin_set_member(uuid, text, numeric) to authenticated;
grant execute on function public.forex_admin_set_open(boolean) to authenticated;
grant execute on function public.forex_set_default_vote(text) to authenticated;

-- Tell Supabase to notice the changes right away
notify pgrst, 'reload schema';
