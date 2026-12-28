-- Webhook calls for the audit logs page, on objects the lab holds.
with
  i as (select id, name, provider from integrations where provider in ('github', 'microsoft') order by provider, created_at limit 1),
  a as (select id, name, agent_id, row_number() over (order by created_at) n from assignments where agent_id is not null),
  one as (select a.*, g.name agent_name from a join agents g on g.id = a.agent_id where n = 1),
  two as (select a.*, g.name agent_name from a join agents g on g.id = a.agent_id where n = 2),
  f as (select id, name from flows order by created_at limit 1),
  r as (select id, assignment_id from assignment_runs order by created_at desc limit 1),
  c as (select id from conversations order by created_at limit 1),
  facts as (
    select
      jsonb_build_object('kind', 'integration', 'id', i.id, 'name', i.name) integration,
      jsonb_build_object('kind', 'agent', 'id', one.agent_id, 'name', one.agent_name) agent_one,
      jsonb_build_object('kind', 'agent', 'id', two.agent_id, 'name', two.agent_name) agent_two,
      jsonb_build_object('kind', 'assignment', 'id', one.id, 'name', one.name) assignment_one,
      jsonb_build_object('kind', 'assignment', 'id', two.id, 'name', two.name) assignment_two,
      jsonb_build_object('kind', 'flow', 'id', f.id, 'name', f.name) flow_one,
      jsonb_build_object('kind', 'conversation', 'id', c.id, 'name', 'teams') conversation,
      jsonb_build_object('kind', 'agent_account', 'id', gen_random_uuid(), 'name', 'Front desk') account_gone,
      jsonb_build_object('kind', 'assignment', 'id', gen_random_uuid(), 'name', 'Triage of incoming issues and pull requests of every repository') assignment_gone,
      i.id integration_id, r.id run_id
    from i, one, two, f, r, c
  ),
  calls as (
    select 0 k, 'provider' route, 'provider:github' target, 'github' provider, 'issues.opened' event, 'verified' verdict, 'runs_started' outcome, '' reason_code,
      'https://platform.example.com/api/hooks/providers/github?token=***' url, array[run_id] runs,
      jsonb_build_array(
        integration || '{"outcome": "runs_started", "reason_code": "", "runs": []}',
        agent_one || '{"outcome": "runs_started", "reason_code": "", "runs": []}',
        agent_two || '{"outcome": "filtered", "reason_code": "", "runs": []}',
        assignment_one || jsonb_build_object('outcome', 'runs_started', 'reason_code', '', 'runs', jsonb_build_array(run_id)),
        assignment_two || '{"outcome": "filtered", "reason_code": "", "runs": []}',
        assignment_gone || '{"outcome": "not_started", "reason_code": "runs_busy", "runs": []}',
        flow_one || '{"outcome": "runs_started", "reason_code": "", "runs": []}') objects
    from facts
    union all select 1, 'agent_account', 'agent_account:microsoft_teams', 'microsoft_teams', 'created', 'verified', 'handled', '',
      'https://platform.example.com/api/v1/agent-accounts/notifications/microsoft_teams', '{}'::uuid[],
      jsonb_build_array(
        account_gone || '{"outcome": "handled", "reason_code": "", "runs": []}',
        agent_one || '{"outcome": "handled", "reason_code": "", "runs": []}',
        integration || '{"outcome": "handled", "reason_code": "", "runs": []}',
        conversation || '{"outcome": "handled", "reason_code": "", "runs": []}') from facts
    union all select 2, 'assignment', '', '', '', 'refused', 'not_processed', 'no_receiver',
      'http://platform.example.com/api/hooks/assignments/***', '{}'::uuid[], '[]'::jsonb from facts
    union all select 3, 'integration', 'integration:' || integration_id, 'github', 'push', 'refused', 'not_processed', 'not_authenticated', '', '{}'::uuid[], null from facts
  )
insert into webhook_calls (id, received_at, route, target, provider, event, address, user_agent, size, verdict, proofs, reason_code, reason, outcome, runs, method, url, reached, reached_keys)
select gen_random_uuid(), now() - (k * interval '7 minutes'), route, target, provider, event, '203.0.113.' || (7 + k), 'GitHub-Hookshot/a1b2c3', 2048 + k, verdict,
  case when verdict = 'verified' then array['signature'] else '{}'::text[] end, reason_code, '', outcome, runs,
  case when url = '' then '' else 'POST' end, url,
  case when objects is null then null else jsonb_build_object('objects', objects, 'cut', false) end,
  coalesce((select array_agg((o->>'kind') || ':' || (o->>'id')) from jsonb_array_elements(objects) o), '{}')
from calls;

-- counts
insert into webhook_call_counts (hour, verdict, outcome, provider, target, address, calls, kept, reached)
select date_trunc('hour', received_at), verdict, outcome, provider, target, address, count(*), count(*),
  (array_agg(case when reached is null then null else jsonb_build_object('cut', false, 'objects',
    (select coalesce(jsonb_agg((o - 'runs') || '{"calls": 1}'), '[]') from jsonb_array_elements(reached->'objects') o)) end))[1]
from webhook_calls group by 1, 2, 3, 4, 5, 6
on conflict do nothing;

insert into webhook_call_counts (hour, verdict, outcome, provider, target, address, calls, kept, reached)
select date_trunc('hour', now()) - interval '1 hour', 'verified', 'filtered', provider, target, '203.0.113.9', 4394, 0,
  jsonb_build_object('cut', false, 'objects', (select jsonb_agg(o || '{"outcome": "filtered", "calls": 4394}') from jsonb_array_elements(reached->'objects') o where o->>'kind' <> 'flow'))
from webhook_call_counts where outcome = 'runs_started' and provider = 'github' limit 1
on conflict do nothing;
