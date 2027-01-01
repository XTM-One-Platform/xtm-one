insert into ctem_cases (id, organization_id, vertical, title, remediation_kind, fixed_versions, keys, pinned_issues, state, state_since, trigger_path, risk_scenario_ids, tickets, validations, validation_plan, exploitation, attack_path, severity, created_at, updated_at)
select '75480000-0000-4000-8000-000000000001', s.organization_id, c.vertical, 'Restore OpenCRQ coverage: no source reports on 2 assets', 'restore_coverage', '{}', '["restore_coverage:cause/opencrq/no_source"]', '[]', 'new', now() - interval '1 day', 'blind_spot', '[]', '[]', '[]', false, '{}', '{}', 'P3', now() - interval '1 day', now() - interval '1 day'
from (select organization_id from ctem_signals limit 1) s, (select vertical from ctem_cases limit 1) c;

insert into ctem_signals (id, organization_id, trigger_path, lens, source_provider, subject_kind, subject_ref, subject_label, observed_at, first_seen_at, last_seen_at, seen_count, evidence, dedupe_key, state, decision, case_id, recorded_via, recorded_by, created_at, updated_at)
select ('75480000-0000-4000-8000-0000000001' || lpad(n::text, 2, '0'))::uuid, s.organization_id, 'blind_spot', 'inside', 'opencrq', 'asset', 'lab-host-' || n, 'lab-host-' || n || ': no source reports this asset', now() - interval '1 day', now() - interval '1 day', now() - interval '1 hour', 1,
  json_build_object('event', 'coverage_gap', 'state', 'no_source', 'opencrq_asset_ids', json_build_array('lab-a' || n)),
  'blind_spot:opencrq:asset:lab-a' || n || ':no_source:open',
  case when n <= 2 then 'case_opened' else 'confirmed' end,
  '{"outcome": "case", "state": "confirmed", "severity": "P3", "sla_hours": 720, "scope": {}}',
  case when n <= 2 then '75480000-0000-4000-8000-000000000001'::uuid else null end,
  'listener', 'system', now() - interval '1 day', now() - interval '1 day'
from (select organization_id from ctem_signals limit 1) s, generate_series(1, 5) n;

insert into ctem_case_issues (id, case_id, source, external_id, open)
select gen_random_uuid(), '75480000-0000-4000-8000-000000000001', 'signal', '75480000-0000-4000-8000-00000000010' || n, true from generate_series(1, 2) n;

insert into ctem_signals (id, organization_id, trigger_path, lens, source_provider, subject_kind, subject_ref, subject_label, observed_at, first_seen_at, last_seen_at, seen_count, evidence, dedupe_key, state, decision, recorded_via, recorded_by, created_at, updated_at)
select ('75480000-0000-4000-8000-00000000020' || v.n)::uuid, s.organization_id, 'blind_spot', 'inside', 'opencrq', 'asset', 'lab-laptop-' || v.n, 'lab-laptop-' || v.n || ': the version is unknown', now() - interval '1 day', now() - interval '1 day', now() - interval '1 hour', 1,
  json_build_object('event', 'coverage_gap', 'state', 'version_unknown', 'opencrq_asset_ids', json_build_array('lab-l' || v.n)),
  'blind_spot:opencrq:asset:lab-l' || v.n || ':version_unknown:open', 'discarded', v.decision::json, 'listener', 'system', now() - interval '1 day', now()
from (select organization_id from ctem_signals limit 1) s,
  (values (1, '{"outcome": "discarded", "state": "discarded", "reason_code": "set_aside_by_platform", "reason_params": {"why": "covered_by_inventory"}}'),
          (2, '{"outcome": "discarded", "state": "discarded", "reason_code": "set_aside_by_platform", "reason_params": {"why": "version_read"}}'),
          (3, '{"outcome": "discarded", "state": "discarded", "reason_code": "dismissed_by_user", "reason_params": {"by": "Lab Admin"}}')) v(n, decision);
