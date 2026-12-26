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

`services/ctem_evidence_health.py`, called by the autonomous tick after the
attack surface pass, at most once per cadence window (Redis slot
`ctem:evidence-health:pass`, kept only by a pass that reached its end).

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
   (`ctem_case_loop.close_covered`), as does the member of a device OpenCRQ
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
   (`ctem_background_passes.PASS_BUDGET_SECONDS`, then a grace before a
   cancel). The evidence health pass stops between two scenarios or two gaps at
   that deadline and keeps a cursor in Redis (`ctem:evidence-health:cursor`:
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
   members (`ctem_case_loop.close_first_measured`); the last member closed
   resolves the group's case. Counted as `first_measured` in the pass result.

The dedupe key holds the asset, its state and the date of its last evidence
(`never` when none): two identical passes record nothing new; evidence that
came back and decayed again raises a new signal. An emptied source never closes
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

An OpenCRQ read that fails records nothing and gives the slot back; the next
tick retries. A missing or non-OpenCRQ integration skips the pass with its
reason in the log.
