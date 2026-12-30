# CTEM evidence decay and blind spots: the evidence health pass (CTEM-28)

Trigger paths 9 (control or evidence decay) and 12 (blind spot or coverage gap)
fire on absence and on time, not on a fresh observation: an in-scope asset that
nobody measured recently, or nobody measures at all, must never read as safe.
OpenCRQ knows the evidence behind each supporting asset; this pass reads it and
records each gap as a CTEM signal. The spine (reconcile, scope gate, cases:
`ctem-signals.md`, `ctem-scope-gate.md`) decides what each signal becomes. No
model call and no human gate on this path.

## 1. Profile

| Field | Meaning |
|---|---|
| `evidence_health.enabled` | Opt-in, off by default. |
| `evidence_health.integration` | The id of the OpenCRQ integration the pass reads. |
| `evidence_health.run_as_user_id` | The user the pass reads OpenCRQ as (#2739). Unset: the integration's owner. A save that sets or changes it, or changes the integration, is refused (422, the field named) when that user cannot use the integration (`module_run_as.integration_refusal`). |
| `evidence_health.max_age_days` | The re-test delay: evidence older than this has expired (30 by default). |
| `evidence_health.cadence_hours` | Hours between two passes (24 by default). |

An exposure field: read by the pass, never dumped into the always-on profile
block, not a contract field.

## 2. The pass

`services/ctem/sources/evidence_health.py`, called by the autonomous tick after the
attack surface pass, at most once per cadence window (Redis slot
`ctem:evidence-health:pass`, given back by a pass cut before its end; section 4
for one that could not read OpenCRQ).

Every tenant the OpenCRQ account can read is read apart (`readers_for`, one
reader per tenant, `risk_scenarios.tenants`), with its own cursor; the case
budget and the deadline are the whole pass's. A signal keeps its tenant
(`opencrq_tenant_id`). With several tenants it also keeps the tenant's name
(`opencrq_tenant`), written after the risk scenario and the sync kind and in the
coverage cause (`restore_coverage:cause/opencrq (<tenant>)/<state>`), so two
tenants never share a case; a namesake asset of another tenant never covers a
gap. With one tenant the names and the cases are the ones it always had. The
scope gate reads the risk scenarios of every tenant too, and a signal of one
tenant is scoped by that tenant's scenarios alone (`ScenarioIndex.for_keys`).

1. Read: the risk scenarios (`riskScenarios.getRiskScenariosOverview`, 50 at
   most), then for each `riskScenarios.getEvidenceHealth` with the re-test
   delay (OpenCRQ #45): per in-scope supporting asset a state and the date of
   its newest evidence, and per connector sync whether it emptied.
2. Map, in code (`gaps_of`, a pure function):

| OpenCRQ state | Event kind | Path |
|---|---|---|
| `expired`, `attested_only`, `never_measured` | `evidence_expired` | 9 `control_decay` |
| `no_source`, `version_unknown` | `coverage_gap` | 12 `blind_spot` |
| a connector sync that emptied (a run far below the previous one) | `coverage_gap` | 12 `blind_spot`, subject `opencrq:<sync kind>` |
| `current` | none | |

3. Record: each gap is a signal of the inside lens, subject kind `asset`,
   recorded by `system` through `record_signal`; a new one goes through the
   scope gate (`evaluate_after_record`). An asset or a sync seen in several
   scenarios is recorded once. A `version_unknown` gap whose merged XTM One
   inventory asset (matched by the OpenCRQ record id, then by name) holds `os_version` from any source is
   not recorded, and the open member of that device closes
   (`member_close.close_covered`), as does the member of a device OpenCRQ
   now reads `current`, so with a version. A pass gates at most
   `MAX_CASES_PER_PASS` (5) case openings; the new signals past it stay `new`
   for the paced recheck. The `blind_spot` asset gaps of one cause
   (`version_unknown` or `no_source`, per source) join one
   `restore_coverage:cause/<source>/<state>` case with one open member per
   device and cause, the title counting the devices as the case page does (#6682):
   a newer signal of the same device and
   cause closes the earlier member (`settle_coverage_case`, on join), and
   the end of a pass does the same on the cases already open
   (`settle_coverage_members`); the sweep folds the per-device coverage cases opened
   before into it (`merge_coverage_cases`).
4. Commit by batch: the scheduled pass commits every `COMMIT_BATCH` (25)
   recorded gaps, created or refreshed (#4056), raises their case events at
   once, and hands the event loop back between signals.
5. Deadline and cursor (#4056): the background passes give each pass a budget
   (`pass_budget.PASS_BUDGET_SECONDS`, then a grace before a
   cancel). The evidence health pass stops between two scenarios or two gaps at
   that deadline and keeps one cursor per tenant in Redis (`ctem:evidence-health:cursor`:
   scenario index, gap offset, the gaps handled, the counts so far), moved at
   every committed batch so a cancellation keeps it too. A cut pass gives the
   cadence slot back and keeps a partial outcome (`complete: false`, `resumed`,
   the counts reached); the next cycle goes on from the cursor. The slot is kept
   only once a pass reaches its last scenario. A cursor for another
   organization, re-test delay or scenario list is dropped. Without a deadline
   (the purge resync, `run_ctem_pass`) the pass reads every scenario.
6. First measurements (#3202): a `never_measured` signal joins its group's
   first-measurement case instead of opening one per asset (dev-docs/ctem-signals.md,
   path 9). The pass collects, by supporting asset id only, the assets it read in
   a state other than `never_measured` (`measured_assets`) and closes their
   members (`member_close.close_first_measured`); the last member closed
   resolves the group's case. Counted as `first_measured` in the pass result.

**One signal per gap** (`services/ctem/cases/evidence_gap_signals.py`). A gap is
an asset and a state, or a tenant and a sync that emptied. Its dedupe key is
`<path>:opencrq:asset:<asset id>:<state>:open` while it lasts: a later evidence
date updates the signal. A whole pass that reads the asset in another state (or
the sync refilled, or the device covered by the inventory) ends the gap: the key
becomes `...:closed:<time>`, and the same gap raises a new signal when it comes
back. An asset the pass did not read ends nothing. A gap an open case or an
accepted risk still holds keeps its key, since that case has it if it comes back.
A gap whose case was resolved also raises again when newer evidence shows it with
no pass having read it closed (`free_resolved`).

The keys used to end with the date of the last evidence, one signal per date.
`fold_copies`, at the start of each pass, brings them to one signal per gap: the
newest one a case holds, else the newest. A copy no case holds is merged into it;
one a case holds stays with that case, its member closed only when the kept
signal's member is open in the same case. No case closes. An emptied source never closes
the findings it used to report: it is a gap, recorded as one.

## 3. Segregation

- OpenCRQ reads are system work, as a named user: `evidence_health.run_as_user_id`
  when an administrator picked one (Inventory > Evidence health, or "Change" on
  the pass in a path's sources), else the declared integration's owner, listed
  in the credential gate (`tests/test_integration_credential_gate.py`). A picked
  user is checked at every pass with the module run-as rules
  (`module_run_as.integration_refusal`: active, the integration resolves and is
  connected for that user); a refusal records nothing, is the pass's reason in
  the log, and the source reads Error with it on the paths (`bound.error_details`).
  The pass never falls back to another user. The token only reads the tenant's
  risk scenarios and their evidence health; OpenCRQ answers under the run-as
  user's tenant RLS and clearance.
- The signals carry asset ids and names, the state, dates and source origins,
  never finding content. They are recorded by `system`: only an administrator
  reads them (`ctem-signals.md`, visibility).
- Markings fail closed (CTEM marking parity, G5): the run-as credential reads
  OpenCRQ rows its clearance allows, and an administrator reading the signal may
  not hold that clearance. OpenCRQ's evidence health states the markings of the
  scenario and of each asset (`markingRefs`, OpenCRQ #60); a gap is recorded only
  for an asset whose `markingRefs` is `[]` in a scenario whose `markingRefs` is
  `[]`. A marked row, or an answer that does not state its markings (an older
  OpenCRQ), names nothing; an emptied connector sync names no asset and is kept.
- The pass settings are profile fields: only the profile edit right changes them.

## 4. Failures

- No OpenCRQ connected: the pass does not run, logs nothing and keeps no outcome.
  OpenCRQ is optional.
- The pass cannot run or OpenCRQ refuses (no credential, no accessible tenant, a
  4xx): nothing is recorded and the slot is kept, so it is tried again at the next
  cadence. A change of the integration or of the run-as user is tried at the next
  tick.
- OpenCRQ does not answer (no response, a time-out, a throttle, a 5xx;
  `risk_scenarios.unanswered`): tried again after an hour
  (`UNANSWERED_RETRY_SECONDS`), or at the cadence when it is shorter.
- One tenant of several cannot be read: the others are, and the tenants read whole
  are not read again while it is asked again.

In each of the last three the kept outcome holds the reason (`unread`) and what
the pass read with, and the source reads Error with it on its paths
(`evidence_pass.unread`, `bound.error_details`) until a pass reads OpenCRQ. The
reason counts the tenants and never names them.
