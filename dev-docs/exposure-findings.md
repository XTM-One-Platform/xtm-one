# Exposure findings

The exposure findings layer keeps what each source read, apart from the CTEM
routing. It is the input of the distribution to OpenCRQ, OpenCTI and OpenAEV
(slices S2 to S4); this page covers the layer itself (slice S1a).

## Three switches, three meanings

| Switch | Stored in | Off means |
| --- | --- | --- |
| Intake | `exposure_intake` (one row per integration, no row = on) | The integration is never read; its deliveries keep nothing: no finding, no signal. |
| Routing | `signal_sources.excluded`, `excluded_integrations` (unchanged) | The finding is kept; no CTEM signal is created on that path. |
| Demand | `exposure_findings.source_in_demand` | A polled source is read only when a CTEM path routes it or a distribution destination registered it (`register_demand`). |

The migration writes no intake row, so every connected integration keeps
feeding on the day the layer ships, and the routing keeps its meaning.

## Where a finding is written

Every reader writes first, then routes:

- Sync readers (scanners, EDRs, GitLab, Defender TVM) through
  `code_findings.record_findings(..., integration_id=...)`:
  `exposure_findings.rows_of_read` builds the rows from the same
  `FindingSpec.fields` the signal uses, `exposure_findings.record` upserts them
  before the routing check.
- Webhook deliveries through `source_events.note_event`: the intake is
  checked first, the routing next; the finding the delivery carries is written
  either way (`_keep_finding`), a resync replay writes nothing: what a source still
  lists is read by its own pass (#6867, below). The asset is the
  one the evidence names (`finding_asset`). A vulnerability, a threat or an
  identity (an address, an account) is what the signal is about, never an asset
  (`REF_IS_NO_ASSET`, #5820, #6863): with no asset in its evidence, the delivery
  records its signal and no finding.

## Rows

One row per `(organization, source provider, integration, asset key, finding
key)`. The finding key (`finding_key`, the one rule) is the CVE, else the
scanner's check id, else the source's own finding id, else the advisory with its
package and location, else the id of the source's issue, so two flaws of one
package or file never share a row (#6859). A check on a file (a code scanning
rule) carries its issue too (`check:<rule>#<issue>`). `kind` follows the CTEM path the reader
routes to (`PATH_KINDS`); a threat, a rating or a stale asset is not a finding.
A secret is kept by `secret_fingerprint` (sha256 of the name the source gives
it), never its value. `asset_quality` is `stable` when one identity key is a
key a scope gate resolves without a name match, else `weak`.

### Only exposures are stored (#7331)

OpenAEV reports notes too (a text, a port, an address). A finding is stored only when
the scope gate would call it an exposure: `from_signal_fields` asks the class rule of
#4557 (`scope_gate.stored_class`), on a delivery as in the hourly list. A note, a
passive observation and a finding on nothing stay in OpenAEV; their signal is recorded
and decided as before. One that names one CVE is keyed on that CVE, so it meets the
same CVE of another source on the asset; the OpenAEV id stays its `external_id`.

What older builds stored is put right by the same hourly check
(`exposure_finding_states.keep_listed`), with no script: a CVE row takes its key with
its id and first sighting, and a row that is no exposure is deleted, never marked
fixed. A row behind a signal of a case or of an accepted risk stays as it is, so no
case opens, closes or changes. A finding whose class could not be read stays too.

### The source issues behind a finding (#6859)

A source may track one flaw under several issues (one CVE in two products of a
device, on two branches of a repository). The row names them all
(`services/exposure_finding_issues`): its columns are those of its lead issue,
the most severe one still open (`external_id`), and `other_issues` maps the id of
each other open one to its facts. Null, the usual case: one issue only.

- A delivery adds its issue to the row; a whole read replaces the row's issues.
- An issue its source closed leaves the row, which ends with its last one
  (`mark_fixed_at_source`). `ended_issues` keeps what each became, so the row is
  `fixed` only when all of them were, and one that opens again comes back to it
  (`reopen_issues`).
- An issue read under another key (an advisory that got its CVE, a key an older
  build wrote) takes its row with it before anything is closed: same id, same
  first sighting, never a false fix.
- An issue delivered under another asset key (#6867: an asset renamed at the source or
  attached after the first delivery, a value an older build read no host in) takes its
  row to it (`record(one_asset=True)`): same id, first sighting and last use, and its
  inventory link is resolved again. When the asset has that finding already, the two
  rows become one. A whole read, and a delivery about an issue group, never do.
- Read a finding by issue id with `of_signals`, then `views`: the row is answered
  with the version, product and severity of the issue asked, not its lead's.

The findings an older build overwrote come back at the next whole read of their
source.


## Close and cut reads

`record(complete=False)` writes and closes nothing: a cut or failed read never
marks a finding fixed. Only an asset a sync read covered whole has its
no-longer-listed findings marked `fixed`. A delivery (`close_gone=False`)
closes nothing.

A source read as several lists closes list by list (#6860). GitHub's open
Dependabot, code scanning and secret scanning alerts
(`GITHUB_ALERT_LISTS` of `providers/github/code_host.py`) each fail, are reported and
close alone: `covers` tells `record` which issue ids the read speaks of
(`alert_scope`), and an issue of a list not read whole stays open behind its
row (`exposure_finding_issues.keep_uncovered`). A 404 on the secret scanning
list is "not read", never "no secret". That list is asked with
`hide_secret=true` and only `SECRET_ALERT_FIELDS` of an alert are kept.

### Findings delivered one by one (#6858)

A source with no full read never says what is missing. Its provider declares how
its findings end (`register_finding_states`, `app/integrations/finding_states.py`):

| Declared | Providers | How a finding ends |
| --- | --- | --- |
| `module` | Aikido, OpenAEV | The hourly check reads its state at the source. |
| `closed_read` | Wiz | A pass of its own reads the closed ones. |
| neither | OpenCTI | Nothing closes it, and the Sources page says so. |

`tests/test_exposure_finding_states_6858.py` fails for a listener provider that is
read whole by no reader and declares nothing.

- **The check** (`services/exposure_finding_states`, background pass `exposure
  finding states`) gives the reader the findings of one integration, reads with
  that integration's credential, and writes the states through the paths a closing
  or a reopening delivery takes (`end_at_source`, `reopen_at_source`), so the case
  members follow. At most `MAX_READS` findings are read by id per integration and
  run; the run, its counts by state and the finding the next one goes on after are
  kept in `exposure_intake.state` under `state_check`.
- **The rule of a reader**: a finding ends on the source's own word about it. Being
  absent from a list only makes it read by its id. A failed read, an unknown id or an
  answer about another flaw changes nothing. Aikido issue ids and issue group ids share
  one number range, so an answer counts only when it names the finding's CVE, rule,
  package or file. OpenAEV's 404 is a deletion only for an identity that lists findings.
- **Ignored and deleted** are states of their own: they prove no fix. The finding
  leaves `open`, destinations withdraw it, but its case is resolved
  `closed_at_source` with no passed validation, an accepted risk stays, and the case's
  asset table reads `no_data`. Once the case is closed such a device is not counted as
  still to act on: `closing.case_dropped` counts it, and the sentence says no fix is
  proven. Every findings table sorts its state as `FINDING_STATES` lists it. A snoozed
  issue stays open.
- **Deliveries** go first when they come: Aikido `issue.ignored.manual`,
  `issue.unignored` and `issue.unignored.manual`; OpenAEV `finding_updated` and
  `finding_deleted`, written as OpenAEV reads the finding then.

### The open findings a source lists (#6867)

A webhook tells of a finding once. One older than the findings layer, or whose delivery
was lost, was never stored, and a stored one never got a newer last seen. A reader that
lists the open findings hands them over (`StateRead.listed`, `lists_open` in its
declaration: OpenAEV), each as the delivery its webhook would have made, so the same
check writes them with the mapping of a live delivery (`keep_listed`). The first pass is
the backfill.

- **Findings only**: no signal, no case, nothing stamped used. Nothing while the intake is
  off. An added source, not paused, is read even when it holds no finding yet.
- **Dates are the source's** (`finding_first_seen`, `finding_last_seen`): the first one only
  moves earlier, the last one only later. The findings by day show them on their real day.
- **Only what changed is written** (missing, another asset or key, other dates), each asset
  in a transaction of its own. The others are stamped `listed_at`, at most every 6 hours.
- **A cut list closes nothing** and goes on at the next run (`listed_after` in the run).
  OpenAEV's is sorted on the creation time, which no scan moves.
- **What XTM One pushed is not a finding of the source.** OpenAEV answers `finding_origin`,
  set when the finding is created, and `finding_observation`: one XTM One created is
  skipped on every path while it is `PASSIVE`, and is OpenAEV's own once a simulation
  proved it (`ACTIVE`). A copy already stored is deleted, never marked fixed.

### A source that drops a silent device's findings (#6632)

Defender shows the vulnerabilities of a device that stopped reporting for up to
30 days, then no longer, while the device stays in `/machines`: a finding that
leaves the export is not a fix. Such a reader gives `ScannerRead.activity`, per
device its last proven sensor data (`active_at`), its last contact of any kind
(`contact_at`) and whether its sensor is silent. One pure rule,
`exposure_finding_holds.settle`, then decides each finding no longer listed:

- **Proven gone** only when the device sent sensor data after the finding was
  last listed (`last_seen_at`): `fixed`, as above. No number of days is used.
- **Held** otherwise, an unknown date included: `state` stays `open`, so the
  finding still counts as exposed and is still pushed to destinations, with
  `held_at`, and `silent_since` (the last contact) when it is known. A check-in
  of a sensor that sends no data is not sensor data.
- **Back from silence**: when a device with held findings sends data but its
  whole list is empty, the first such read is only noted (`returned_at`); a
  later read with newer data settles it. A list that is not empty was assessed.
- **Repair**: a `fixed` finding last listed after the device's last contact is
  held again at the next read. This is how rows closed on silence before this
  rule come back; it is idempotent and has no script.
- **A proven fix outlives a later silence** (#7453): a `fixed` finding whose device
  spoke after it was last listed stays fixed when the device goes quiet later
  (`silent_since_listed`, the one test of that date).

An active status is dated by the check-in, so it proves nothing for a device that
was silent (#7319). For a device the inventory stores silent, or one with a held
finding, `ctem/sources/proven_activity` asks the source for the data the sensor
sent, by the one rule of `services/sensor_activity` (`ctem-cases.md`). Every other
device keeps the date of the read.

- No data sent: its findings are held, and one marked `fixed` that was last listed
  after the device's last data is held again (`quiet_since`). Only a finding the
  source proves was closed too early comes back, one read at a time.
- The read fails: its findings stay held.
- The source refuses it (a missing permission): they settle once the device was
  reported active for `attack_surface.stale_after_days` (`claimed_at`).

`code_findings.record_findings` closes no case member of a held finding
(`held_ids` reads the layer's own answer, so the two never disagree). An id with no
finding of its own (one row stands for a CVE two products of a device share) is judged
on the date its signal was last seen: by the rule of a `fixed` finding once its source
closed it on every case (`source_closed.closed_keys`, #7453), else by the rule of an
open one. An issue open again since a person reopened its case is judged as open. Only
Defender gives an activity today; a reader that gives none keeps the plain rule.

### A record its EDR replaced (#6688)

A computer enrolled again gets a new record, and the EDR keeps listing the old
one with its findings for weeks. The inventory joins both in one asset and marks
the old record replaced (`asset-model.md`, #6627). That record is silent for
ever, so its own activity decides nothing: one rule, `exposure_replaced_records`
(`judge`, pure), reads its findings on the current record of the same asset.

- **Settled** when the current record does not hold the same finding and either
  the EDR assessed it (it listed at least one finding on it, whatever the CVE),
  or the computer runs a version at or above the fix of its own release line on
  the finding's case, read since the old record's last contact. A line no fix
  names, an incomplete version and a case with no fix prove nothing by version.
- **Not settled** otherwise: the finding stays open, held or listed as above.
  With several current records, each one must be assessed, and none may hold it.

`record_findings` asks the rule before it writes (`settled_of_read`): a settled
finding is stored `fixed`, listed again or not, is not routed, and its case
member closes. The stored state carries the answer, so no figure, count or
destination has a filter of its own: each follows the next complete read. The
case's asset table and `case_unaffected_close` ask the same rule
(`current_findings`) for the time between two reads.

The state follows the source both ways: `fixed` with a `fixed_at` when a
complete read no longer lists the finding or when the source names it
resolved (`mark_fixed_at_source`) or a current record settles it, `open` again
with `fixed_at` cleared when a read reports it again (the upsert writes `state` and `fixed_at` from the read).
Nothing else writes `fixed`: there is no time-based close. `fixed_at` holds the end
of an `ignored` or `deleted` finding too; the API answers it as `ended_at`. Every findings
table of the frontend draws this state through one shared column
(`pages/xtm-one/ctem/finding-state.tsx`, "Finding state"): visible by
default, sorted open first, exported, filtered, `fixed_at` in the chip's
tooltip, distinct from the case state of the Case column.

## Retention

`last_used_at` moves when a path routed the finding (or, from S2, a
destination took it). The `exposure findings retention` background pass
(hourly) deletes the findings not seen and not used for
`EXPOSURE_FINDINGS_UNUSED_RETENTION_DAYS` (30 by default, 0 keeps them), but
only the ones on no inventory asset (#5204): a finding linked to an asset is
kept whatever its age (it still moves to `fixed`), and one whose link was never
resolved is kept until the linker has tried it. A source that dates its findings may
still list one it last detected long ago: `listed_at` keeps it (#6867).

The same pass then deletes the findings older builds stored on the subject of an
OpenCTI signal (#6863, `signal_listeners.delete_subject_findings`): written
by OpenCTI, no asset named in the evidence, the asset key equal to the signal's
label (a CVE, a GHSA id, an address), and no inventory asset found by the linker.
It runs every hour and not once at upgrade, because a process of the previous
build still writes such rows while a rollout ends. 500 rows per transaction,
the number deleted logged by kind. The triggers of `exposure_finding_counts`
correct every count, the findings by day included. The signals stay as they are;
a case reads their address or CVE from them. The leaked accounts Entra ID
Protection reports are kept: another source, and evidence that names the account.

## Inventory asset link (#5204)

`asset_id` is the canonical inventory asset (`organization_assets.id`) the
finding is on, `asset_linked_at` when that link was last resolved
(`services/exposure_finding_assets.py`). The resolution reuses the inventory
identity index (`organization_asset_store.identifier_index`, the tiers of
`lookup_assets`): the source reference `(provider, asset_key)` of a record
first, else the asset key and each identity key, the first naming exactly one
asset. It runs at record time for the assets a read wrote (in a savepoint) and
in the hourly pass before the retention for the rest: rows never tried (the
backfill of the rows of before #5204, a bounded batch per organization), rows
whose asset left the inventory (unlinked, then under the 30-day rule), and
unlinked rows tried before the inventory last changed (a re-keyed or merged
asset). The column carries no foreign key: the canonical store is rewritten by
delete-and-insert keeping its ids, and `ON DELETE SET NULL` would drop every
link at each rebuild; reads join the existing assets.

Reads: `GET /api/v1/organization-context/assets/{id}/findings` and
`GET /api/v1/organization-context/asset-groups/{id}/findings` (a CTEM read
right, XTM One mode): offset pages up to 500, `sort` (finding, kind, severity,
state, source, first_seen, last_seen) and `order`, `state` (open, fixed), `q`,
the `total` of the filter and `counts` by state; the group read joins
`organization_asset_store.assets_in_groups` on the indexed link. The asset and
asset group pages draw them, with the cases of the asset or group from the Cases
list's own mode (`GET /ctem-cases?scope=all&f=status:...` with `asset_id=` /
`asset_group=`; the primary asset page passes `primary_asset=`): a case is on an
asset its issue holds by id (`asset_ids`), else on one it names (`about_assets`,
#6688).

Both tables open on what is left to do (#7307, `AssetScopeSections.tsx`): the
findings on `open`, the cases on the five `OPEN_STATES`, as a State filter the
reader sees and can remove. The heading counts the rows the filter keeps, the
toolbar says it out of every state ("3 of 6"), and the export holds the same rows.
Each table keeps its state in the URL on every page that draws it (`oc_` for the
cases, `of_` for the findings), so a cleared filter stays cleared after Back.
A section is one line only when it has nothing in any state. `open_only` keeps
every case not resolved (accepted and mitigated ones included) for the callers of
the API; these pages do not use it.

## Read API

`GET /api/v1/exposure-findings` (administrators, XTM One mode): one page,
newest sighting first, keyset cursor `<last_seen_at>|<id>`, the total of the
filter. The cursor is a row comparison (`after_cursor`), where the scan of
`ix_exposure_findings_org_last_seen` starts: this list and every destination push
read page N without walking the pages before it (#6303). `GET /intake` lists each finding-source integration with its switch,
its status, the finding kinds and trigger paths its provider feeds, its open
findings seen in 30 days and its last sighting (`intake_counts`: the counts
kept on write in `exposure_finding_counts`, #6248, and the newest sighting of
each integration on `ix_exposure_findings_org_integration_seen`, #6303). A
statement timeout of that read answers 503 `intake_counts_unavailable` here and
on `GET /ctem-signals/added-sources`, never every source at zero findings. `PUT /intake/{integration_id}`
`{"enabled": bool}` switches it. The
filter (`FindingFilter`, `filter_clauses`) is the one the distributors'
preview and push use.

`POST /intake/{integration_id}/read-now` (administrators, #5342) starts the
findings read of one GitHub or GitLab integration now, detached, through the
daily read's code path (`code_findings_sync.start_read_now`, then
`sync_provider(..., only=integration_id)`): 202 with the job, the run recorded
on the intake row (the Sources row) as the daily read records it. One read of a
provider runs at a time: the running lock `ctem:code-findings:running:<provider>`
(Redis, the job as value, released at the end, expiring after 3 hours) is
taken by the daily read and by a read-now; a read-now while it is held answers
409 with the running job, a daily read steps aside and comes back an hour
later. 409 also for an intake off, an integration taken off the code findings
source (the daily read skips it too) or an integration not connected, 400 for a
provider no findings reader reads, 404 for an unknown integration, 503 without
Redis. The agent side is `run_ctem_findings_reader(integration_id)` of the
signals tile (a write, administrators).

### The page of a finding at its source (#7485)

Each finding the API reads (`GET /exposure-findings`, `/by-source`, `/{id}`, and
`GET /ctem-cases/{id}/findings`) carries `source_page`, `{url, opens}` or null.
`opens` is `record` (the finding itself) or `device` (only the device it is on).
`exposure_finding_page.with_pages` reads the registered addresses once per page of
findings: no query per row, no remote call. The address comes from
`inventory/record_links.py`, the one resolver.

- Each source declares what its findings open, `finding_page` of
  `register_signal_sources`: `SENT_PAGE` (GitHub, GitLab, Horizon3, Wiz, OpenAEV),
  `DEVICE_PAGE` (Defender) or `NO_PAGE` (every other source).
- `source_link` keeps the address the source sent, read by `sent_address` under
  `ADDRESS_KEYS`. Plain http(s) without user info only, and never the home page of
  a platform.
- A sighting without an address keeps the stored one when it is of the same record.
- `finding_address_backfill` fills the findings stored before, from their signals,
  at the worker's upgrade steps: 500 per transaction, no date and no state changed.
  No push key holds the link, and the fill starts no push. The next ordinary run of
  a destination, which sends every finding it selects, carries the address: OpenCRQ
  in `externalReference`, OpenCTI in the external reference.

## Assets from findings (#5219)

A findings reader keeps what it read whatever the inventory holds: no asset
sync is needed and none is called (`test_findings_intake_guard_5219`). After
the read, `exposure_finding_inventory.reconcile` matches each open finding of the
integration on the one merged inventory asset its asset key or an identity
key names (`match_asset`, the matcher the OpenCRQ, OpenAEV and OpenCTI pushes
also use). The integration's option, `assets_from_findings` on its
`exposure_intake.state`, says what an unmatched finding's asset becomes:
`match_only` (default) keeps the finding without an asset, still pushable;
`create` writes one record per unmatched asset from the finding's identity
keys, source `<provider>_findings`, `sync_id` `findings:<integration id>`,
deduped by asset key, removed once no open finding of that integration sits
on it or another source holds it. `PUT /intake/{integration_id}/assets-from-findings`
`{"mode": "match_only" | "create"}` sets it; `GET /intake` and the Sources
rows carry it, and the reader's `last_run` carries `matched`, `unmatched`,
`assets_created` and `assets_removed` once the inventory step ran.

The readers write the keys the asset syncs and the webhooks wrote (Defender
`<deviceId>:<CVE>:<vendor>/<software>`, GitHub `<repository id>:<alert number>`
and `<repository id>:code:<alert number>`, GitLab `<project id>:<vulnerability
id>`), so the switch from an asset sync to a reader reopens and closes nothing;
a device or project not read whole closes nothing
(`test_findings_keys_compat_5219`). Every source of
`ENDPOINT_SOFTWARE_FORMATS` names its findings reader, or none, in
`test_findings_intake_guard_5219.FINDINGS_OWNER`.

`GET /by-source` (every CTEM right, as the source page, XTM One mode) reads
the findings of one signal source for the last section of its page
(`SourceFindingsSection`): `provider`, `integration_id` (empty: every
integration), the kind, state and severity filters, `q`, a sort key of
`SOURCE_SORT_KEYS` (severity sorts by rank, the id last so a page is stable),
`offset` and `limit` (at most `SOURCE_PAGE_MAX`). It answers the page and the
total of every match; each row carries the case its signal joined
(`cases_of_findings`: same provider, one of the finding's source issues = signal
`source_external_id`, organization-scoped on both sides).

Neither read grows with the tables (#7344). A filter on the provider, the
integration, the kind and open or not takes its total from
`exposure_finding_counts` (`_source_total`); any other filter counts the
findings. The cases are matched on `ix_ctem_signals_case_external`, the signals
of a case by their source's own id: a query on the pair (provider, id) names the
id by itself too, or no index serves.

### Agent reads (#5188)

The `ctem` built-in group serves `list_exposure_findings` and
`get_exposure_finding` (`builtin_tools/ctem_findings.py`): the same
`FindingFilter` and keyset page as `GET /api/v1/exposure-findings` (source,
integration, kind, state, severity, KEV, CVSS, EPSS, `since`, `asset` or
`query` text; open findings by default; at most 200 rows a page) and the same
gate, re-read at each call for the person the turn or run acts for: XTM One
mode and an administrator. A finding of another organization is answered as
not found. Nothing is written.

The same group serves the CTEM settings reads of `builtin_tools/ctem_settings.py`
(#5188): `get_ctem_signals_settings` (signal sources, attack surface, evidence
health, owned domains, address ranges, intelligence policy) and
`get_ctem_cases_settings` (prioritization policy, case attention, default owner,
recompute, ticketing, validation groups, reachability controls, posture target,
risk appetite, decision fallback),
and `get_inventory_summary` (counts and syncs), with the CTEM read right. The
writes sit on the same tiles (#5222): `update_ctem_signals_settings` (owned
domains, address ranges, attack surface, evidence health) on signals and
`update_ctem_cases_settings` (the prioritization policy rules, the validation
sample) on ctem, administrators only, validated and versioned as
`update_organization` saves; `update_organization` refuses those paths and names
the write that owns each. A
`get_organization` read of the former inventory or CTEM categories still
is refused like an unknown category: no index lists them and the CTEM stage
analysts bind the inventory tile's reads instead.

## Configuration page

`/ctem/signals/configuration/<tab>` (frontend `SignalsConfiguration`), opened
by the Signals header button "Configuration" (a red dot on a path or an
intake integration in error, amber when a webhook waits for its secret):
Sources (the `GET /intake` rows and their switch, administrators), Paths (the
trigger paths and their routing, the former `/ctem/signals/sources`, which
redirects there with its query) and Destinations (OpenCRQ, OpenCTI, OpenAEV,
off by default until each distributor ships).

## Findings push and inventory push

A module (OpenCTI, OpenCRQ, OpenAEV) has two outbound syncs, each with its
own switch, filters and run history: the inventory push (section `assets`)
and the findings push (section `findings`, `exposure_findings_push`). The
Destinations cards read and write the findings sync only; the inventory sync
never carries a finding. The findings push sends the findings its
`finding_*` filters keep and, for each, the one asset it sits on, resolved to
the entity the inventory push writes (the same OpenCTI System standard id,
the same OpenCRQ `sourceAssetId`, the same OpenAEV endpoint), whichever runs
first: no Software, no `uses`, no other asset. Withdrawing a finding never
deletes an asset the inventory owns: OpenCTI releases a merged asset's
System, OpenCRQ never withdraws an asset from this push.

OpenCTI writes one System per merged XTM One asset: the name of its OpenCTI
record when it has one (that System is reused, never deleted), else the
lowest of its records' names in case-folded order; the other names are
`x_opencti_aliases`. A System an earlier run created under a name that is
now an alias is released, never deleted.

## OpenCRQ distributor (S2)

`exposure_distribution_opencrq` is the OpenCRQ findings push (section
`findings`): `filters.findings` on (off by default) pushes the findings, each
with its asset upserted by its identity only (`sourceAssetId`, name,
`categoryId` and `subcategoryId`, which `upsertPushedAssets` requires, and the
identity `properties`, with the OS name and version when OpenCRQ declares
them; #5082, #6497), as OpenCRQ evidence
(`upsertPushedEvidence`, opencrq evidence route), assets first, batches of
200, run as the sync's owner (its OpenCRQ token writes). A transport failure
(no response, an incomplete chunked read, a gateway 502/503/504) is tried again
in the run after 2, 10 and 30 seconds; one that stays stops the run at its page,
which becomes the resume cursor, counts what OpenCRQ took as pushed and nothing
as rejected (`error_kind` `connection`), and the sync retries within the hour.

A push is not one transaction (#6495, every destination: `PushProgress`). Each
accepted page ends its own, and the connection goes back to the pool while the
module is called. The ids sent and the resume cursor are written on the sync
row every 15 seconds at most, and at once when the run raises or is cancelled,
so the next attempt goes on after the last accepted page and a finding sent by
a cut run is still withdrawn once it is closed. A resumed run read the tail
alone: it withdraws nothing, the next read from the first finding does. One
page read walks `SCAN_ROWS` (5,000) rows at most, whatever its filters reject,
so a page may be short or empty and still name a next cursor. The bound holds
only on an ordered index walk, so these reads run in `in_index_order`: with a
sort allowed, a planner that expects few rows reads all that remain and sorts
them. A pushed finding
is stamped `last_used_at` by its row id, every 6 hours at most
(`mark_ids_used`), never by its finding key, which many assets share.

Selection: open findings on a stable asset key with a
CVE, kinds `vulnerability` and `code_flaw` unless `finding_kinds` says
otherwise (never `secret`), plus `finding_providers` (the Sources of the
Enable dialog, #5007; lower-case provider keys, none = every source),
`finding_severities`,
`finding_kev`, `finding_min_cvss`, `finding_min_epss`; a finding whose source
leaves `finding_providers` is withdrawn at the next whole read.
`finding_cases_only` (the gate filter, #5062, every destination, default
off): on, only the findings whose signal (same provider, the finding's
`external_id` = the signal's `source_external_id`) passed the scope gate and
joined a case leave; the others are counted under the skip reason
`not_a_case` and what the sync pushed for them is withdrawn. A finding resolves to
the one pushed asset whose identity value equals its `asset_key` or one of
its `identity_keys`; none or two is skipped and counted. OpenCRQ keys the
evidence on `(source, externalId)` = (provider, XTM One finding id) and
merges it with its own connectors' report of the same asset and CVE.

Optional inputs, negotiated from the OpenCRQ procedure manifest
(`evidence_inputs`, read once per push by `served_features`): each of
`weakness`, `cwes`, `installedVersion`, `fixedVersion` and `fixAvailable` is
sent only when the manifest's `upsertPushedEvidence` input names it, so an
older OpenCRQ gets the body it takes. A named one is sent on every item, null
or empty when unknown (OpenCRQ reads one left out as cleared). `cwes` is the
finding's `cwes` column (`CWE-<n>`, at most 10: Snyk problems, GitHub code
scanning rule tags, Dependabot advisory CWEs, read at each delivery or sync);
`fixedVersion` is sent only when the stored fixed version is a version, never
Defender's recommended-update sentence.

`name` and `description` (#5951) follow the same gate, read on the finding
item of the manifest (the `findings` array's items) only. `description` is
sent on every item, CVE or weakness: the finding's `description` column (the
source's own text: a GitHub code scanning rule's help or description, a
Dependabot or repository advisory's description, a Wiz issue's, rule's or
CVE's description, a Snyk issue's description; null when the source gave
none, filled at each delivery or sync, no backfill). `name` is sent on a
weakness item only: the finding's `main_value` (its title without the
` on <asset>` suffix; a code scanning alert's `rule.description`). A CVE item
sends no `name`. `weakness` and `externalId` are unchanged, so a renamed rule
re-sends the same `externalId` with its new name and OpenCRQ moves the
observation.

The pushed keys live in the sync's `outbound_ids` as `ev:<source>:<id>`.
A finding fixed, purged or out of the filters is withdrawn
(`withdrawPushedEvidence`, XTM One's report only) after a whole read and a
clean push only; switching `findings` off withdraws them all. The preview
(`apply=false`) runs the same plan and answers `evidence` in the plan
summary. An OpenCRQ without the route answers "OpenCRQ too old for
findings" and the assets still sync.

## OpenAEV distributor (S4)

`exposure_distribution_openaev` rides the OpenAEV `assets` outbound sync
(the AI target push) with the same `filters.findings` switch and the same
`finding_*` selection as the OpenCRQ distributor. Each finding becomes a
PASSIVE occurrence through `POST /api/tenants/{tenantId}/findings/external`
(batches of 1,000, one call per source), on one OpenAEV finding per asset
and CVE: OpenAEV matches or creates the endpoint from the XTM One asset's
identity keys (hostname or FQDN, IPs, MACs, cloud resource id). The source
is `<provider> via XTM One`, the external id the XTM One finding id; the
ingest is idempotent on that pair. A finding with no CVE, or on an asset
with none of those keys, stays home and is counted.

Capability first: every run reads `GET /api/settings`; without
`platform_external_findings_ingest: true`, or on a 404 or 405 from the
route, the plan state is "Module does not support this push yet": nothing is
pushed or withdrawn, no error is counted, the AI targets still sync and the
next cycle checks again, so the push starts by itself on an OpenAEV release
that ships the routes. The pushed keys live in `outbound_ids` as
`aevf:<source>:<id>`; withdrawal (`.../findings/external/close`) follows the
OpenCRQ rules: after a whole read and a clean push only, and all of them when
`findings` is switched off. The preview answers the plan under `evidence`.
