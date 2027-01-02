# CTEM signals: one intake for every trigger path

Issue #826. First brick of the CTEM loop spine: signal, reconcile, scope gate,
case, validate, decide, mobilise, re-test, close and feed back. Cases
(`ctem-cases.md`) are built today only from OpenCTI `has` relations and
OpenAEV CVE findings; a signal is the way in for every other change in
exposure.

## 1. Why

The trigger of a CTEM loop is a change in exposure, not only a new CVE. Eight
of the twelve trigger paths carry no CVE and no actor. Exposure is seen
through three lenses: inside (what runs, where, which version, which
configuration), outside (what the Internet reaches) and world (advisories,
intelligence, leaks, suppliers). A trigger is a delta: a lens moves, or two
lenses disagree. Before this change none of that had a place to land.

## 2. The twelve trigger paths

| # | `trigger_path` | Default lens | Listener today |
|---|---|---|---|
| 1 | `new_vulnerability` | world | OpenCTI Vulnerability created or updated; OpenCTI `has` relationship to a Vulnerability (lens inside); Microsoft Defender XDR vulnerabilities after a Defender asset sync (lens inside, #3927); Tenable vulnerability export, Qualys host detections, Rapid7 InsightVM assets, CrowdStrike Spotlight vulnerabilities, SentinelOne application CVEs: daily scanner sync (lens inside, #3927) |
| 2 | `relevant_threat` | world | OpenCTI Intrusion Set, Threat Actor, Campaign or Malware created or updated |
| 3 | `code_flaw` | inside | Aikido `issue.open.created` (and its open-source and SAST variants), `issue.sla.breached` (re-sights the issue's signal), `ci.gate.failed`, `scan.image.finished` with issues; GitHub `dependabot_alert` created, reopened, auto-reopened or reintroduced (#1331) |
| 4 | `proven_exploitable` | inside | OpenAEV `critical_asset_reached`: a finished simulation's attack path reached a high or very high criticality asset, the simulation as subject (CTEM-13); tool and API |
| 5 | `new_exposure` | outside | tool and API |
| 6 | `stale_asset` | outside | OpenAEV asset turned stale (CTEM-27), tool and API |
| 7 | `surface_drift` | outside | tool and API |
| 8 | `mitigation_regression` | inside | OpenAEV scenario score degraded (CTEM-15) |
| 9 | `control_decay` | inside | tool and API |
| 10 | `credential_leak` | world | Aikido `leaked_secret` issue; an OpenCTI `user-account` or `email-addr` observable with a domain, the identity as subject (the secret is never stored: a fingerprint); Entra ID Protection high-risk, compromised or leaked accounts: daily sync (lens inside, #3927) |
| 11 | `third_party_event` | world | an OpenCTI report containing a monitored organization, or an incident targeting it, one signal per organization (the third-party trigger of the OpenCTI listener, turned on per organization, #7464); a SecurityScorecard rating of a tracked organization at grade D or F or down 7 points or more in 30 days: daily sync, off by default (#3927) |
| 12 | `blind_spot` | inside | inventory devices no EDR sensor reports, or whose sensor went silent: daily inventory evaluation, off by default (#3927); tool and API |

Path and subject kind (#2797): `normalize()` refuses a subject kind the path does not take
(`PATH_SUBJECT_KINDS`: `relevant_threat` takes `threat` only), and the refusal names the
path the kind belongs to (`vulnerability` goes to `new_vulnerability`, where the case reads
the fixed version and verifies the running one). A refusal, not a re-route: a re-routed row
would take a dedupe key the caller never chose and could join or split the world signals
already on the CVE behind its back; the caller re-sends on path 1 with the threat in
evidence. `record_ctem_signals` refuses the row alone, by index; a webhook source is refused
at creation for the same pairing.

Path 9 (`control_decay`, evidence state `never_measured`, `attested_only` or
`expired`) means OpenCRQ holds no current evidence for a control, not that no
control exists (#2354): the Loop Orchestrator reconciles the case first
(`CTEM_CONTROL_DECAY_RECONCILE` in its case prompt, the section of its persona
of the same name). It reads the OpenAEV results on the asset, the EDR and
device-management coverage the inventory holds (`assets_exposure`, filtered by
`source:`), and `get_opencrq_control_validation`; a control found that OpenCRQ
lacks or under-rates becomes one `ctem:remediation:<case id>` decision to record
it in OpenCRQ, none found keeps the decision to put a control in place, and the
decision lists every source checked with what it returned.

What measures the control (#2369, `CTEM_CONTROL_MEASUREMENT_RULE`) states the
facts, not a route: a DETECTION or PREVENTION expectation result on a covered
technique, or CVE findings from a scan that reads versions. A port-only scan, a
clean unauthenticated scan and a block at the edge (#3929) are never the
measurement. The route is the agent's judgment and a recorded organization
decision wins (#6474); the routes by asset type and the scanning know-how are in
the seeded skill `ctem-proof-know-how`. The platform puts a line first on the
`ctem:validation:<case id>` card of a `control_decay` case stating permanent
versus one-off and what OpenCRQ updates
(`control_measurement.complete_gate_ask`).

A `never_measured` case (#2461) closes only on a first measurement OpenCRQ books
for the asset: a DETECTION or PREVENTION expectation result on a covered
technique, or CVE findings from a scan that reads versions. A clean
unauthenticated scan has nothing to book: its pass is recorded `inconclusive`
and never closes the case. Each option of the gate says whether its pass
"closes the case" or "does not close the case". The card of such a case carries
`never_measured_line` instead of the general line; the recommendation stays the
agent's, and the write answers a warning when it sits on a non-closing option
(`not_closing_warning`). The case is recognised by its platform title, which ends
with "for the first time (no test evidence yet)" (`control_measurement.is_never_measured`).

First measurements are rolled up (#3202): a `never_measured` signal does not
open a case of its own. It keys on its group (`control_signals.first_measurement_fix`,
key `restore_control:first_measurement/<group>`), the group being the OpenCRQ
risk scenario its evidence names, else its scope's first risk scenario, else the
first primary asset its scope reaches that is not the asset itself, else
`unscoped`. The scenario comes first: a supporting asset registered as its own
primary asset (a repository, a CI workflow) otherwise made a group of one, and a
resync still opened one case per asset. One case per group,
titled "Measure N assets of <group> for the first time (no test evidence yet)";
each asset is a signal member, and a joining signal adds an asset and moves N.
The evidence health pass closes the member of an asset OpenCRQ now reads in any
state but `never_measured` (`close_first_measured`; an asset the pass did not
read stays open); the last member closed resolves the case on a passing
`first_measurement` validation reference, otherwise N is recounted. The sweep
folds the per-asset first-measurement cases opened before the roll-up, and the
roll-ups keyed on another group than the one their signals name today while still
`new` with no ticket, into their group's case (`merge_first_measurement_cases`, a
system `merge` event, idempotent; a case a person triaged is kept). Administrators
run the same fold at once with `POST /api/v1/ctem-cases/first-measurements/repair`
(`{"dry_run": true}` by default answers `before`, `merged` and `after` and writes
nothing).
`expired` and `attested_only` keep one case per asset (`restore_control:asset/<asset>`).

A caller may name another lens than the default (a `has` relationship is the
inside lens of path 1). `GET /api/v1/ctem-signals/paths` answers this table.

An OpenCTI `has` signal keeps the inside lens only when its software resolves to
something of the organization (#6334): a vulnerability feed imports Software has
Vulnerability edges for the whole market, so the gate store sets the lens after
each decision (`lens_verdict.settled_lens`): `subject_unresolved` is
`world` (never a second lens beside the CVE's world signal), any other reason is
`inside`. The Platform Health check `xtm_one.ctem_source_unresolved`
counts only the signals whose subject names an asset, host, address, repository
or device id (an `asset` or `code` subject, or an evidence naming assets or an
unresolved source id); a CVE or threat naming none is never counted. Neither count
holds a finding its source linked to no asset, nor an asset created since the start
of the last run of its source's inbound asset sync (#7317): it waits for the next
run. Nothing is waited from a sync that is off, paused, failed or older than
`OVERDUE_AFTER` (`inventory/sync.py`, `assets_awaited_since`).

OpenCTI `has` relationship and sighting of a vulnerability (#2524): the signal
is named by the target's value (the OpenCTI extension's `target_value`, a CVE
id), else by the CVE id the event message names, and by the target's STIX id
only when neither exists. The STIX id stays in `evidence.target_ref` and the
CVE goes to `evidence.cve`, so the same CVE delivered as a vulnerability object
and as a relationship is one subject (related signals, case key, KEV/EPSS).
The dedupe key is unchanged (the relationship's internal id). Migration
`r2524relcve01` renames the earlier rows the same way.

Aikido (CTEM-25): the code repository and container image of an issue (name
and id) go to `evidence.assets`, so the scope gate resolves them to a profile
asset row (source `aikido`, `external_id` the Aikido id) and to its primary
asset by the existing asset names; an unmapped repository is `to_validate`.
The issue detail (#5596) names the code repository by its bare name
(`connectors`): #6136 reads the `code_repo_id` detail for a bare name too and
puts the `owner/name` it answers ahead of the bare name (kept) in
`evidence.assets`, and as the ref when the ref was the bare name. When the read
fails the bare name is listed in `evidence.bare_repository_names`, and the
scope gate matches it to the one non-fork `code_repository` asset whose last
path segment folds to it; two or more such assets stay `subject_unresolved`,
the reason naming the name and its candidates. A container whose detail names
its `linked_code_repo_id` adds that code repository (never guessed from the
image name). The same detail gives the scanned branch (`evidence.source_branch`,
#7583), so it is read, once per repository while cached, for an issue that
already names `owner/name` too: that name stands, and a failed read leaves
nothing unresolved. A new sighting on the same `source_entry` that could not
read the branch keeps the one read before (`scanned_entry.carry`).
A dependency issue that names its fixed version opens an upgrade case keyed
and titled on that version (`upgrade:-/<package>@<version>`). An
`issue.closed` records no signal: it closes the case member of the signals the
issue recorded, and the last member closed resolves the case on a passing
validation of kind `rescan` (`member_close.close_signal_members`).

An asset the inventory retires closes its cases too
(ctem-autoresolve-archived-asset, `case_asset_retire.close_retired_asset_cases`,
run by the scheduled case sweep), on a lifecycle fact only (#3802): a signal
member whose `asset` subject names inventory records that all carry a lifecycle
tag (`archived`, `retired`, `decommissioned`: an archived repository), with no
record of the same canonical asset alive in another source, or a record of that
name the change log shows deleted, is closed with the evidence `asset archived`
or `asset removed`. A source's activity status (`inactive`, `stale`,
`agentless`: OpenAEV's `asset_status`, agent not seen) never retires an asset:
for a blind spot that inactivity is the finding. A case whose every open member
is such a signal resolves `not_exposed` with that evidence, the record id, source
and status read named in its history, raises `ctem_case.resolved` and cancels its
open `ctem:<gate>:<case id>` decision items, unless an open gate of the case
waits for a person at the owning fleet's autonomy level (`full_gates`): then the
close is proposed once as a case note and the person decides. A subject the
inventory never held (an outside-lens hostname) is never retired, and a case
with a source issue or one live asset left keeps its state, and closes its retired
members one by one (`issue_closed`, same evidence, the read time named; a
first-measurement roll-up recounts its title): a member close waits for no gate
and leaves the case's decisions open. A code finding (`subject_kind` `code`: a
Dependabot, code scanning or secret scanning alert) is retired on the repository
its evidence names (`repository`), and an asset a repository owns (a CI workflow,
named `<owner>/<repo>: <workflow>`, whose own records, if any, are `source_code`)
is retired with its archived or removed repository. The daily Dependabot pass
(`providers/github/dependabot_gone.py`) reads GitHub's 403 "not available for archived
repositories" as an archive: when the repository's record carries the
`archived` tag it closes each member `asset archived` (record, source, read
time), else it counts an error as before. The same pass first
reopens a case it closed `asset archived` under the earlier activity-status rule
when its records carry no lifecycle fact (`reopen_misretired_cases`).

A code repository learns its lifecycle from every source that holds it (#4186).
The GitHub and GitLab syncs list archived repositories whatever
`include_archived` says: a repository the filter leaves out only updates the
record the source already holds (tag `archived`, status `inactive`,
`ReadResult.update_only`), never adds one, and is never reported gone. The
OpenAEV import maps the lifecycle a collector states
(`openaev_lifecycle_tags`: metadata `<prefix>_archived`, `<prefix>_state`
`archived` or `deleted`, a past `<prefix>_end_date`, tag names
`<prefix>-state:<value>`) to the same tags. A lifecycle-tagged record never
raises `stale_asset` (`inventory_staleness.findings`, counted
`lifecycle_ended`). When a code host record (GitHub, GitLab) of the asset states
a lifecycle end, a sibling record of another source that states neither a
lifecycle nor the status `active` does not keep the asset alive
(`case_asset_retire._silent_sibling`); a sibling reporting `active`, or a
code host record with no end, still does.

A GitHub Dependabot alert (#1331, slice 2 of the code repository sources) is
a path 3 signal keyed `<repository id>:<alert number>` (alert numbers restart
per repository). Its evidence names the package, ecosystem, manifest, vulnerable
range, GHSA and CVE ids, and writes the repository's full name, id and identity
key (`github.com:repository:<id>`, the key the GitHub asset source writes) to
`evidence.assets`, so the scope gate resolves it to the repository asset. With
a first patched version the case is an upgrade in that repository, keyed
`upgrade:<repository>/<package>@<version>` and titled "Upgrade <package> to
<version> in <repository>". `fixed`, `dismissed` and `auto_dismissed` close its
members as Aikido's `issue.closed` does. Read-only: nothing is written to GitHub.
The signal's reference is the package; its label reads `<advisory>: <package> in
<repository>` (the CVE id, else the GHSA id, else no prefix; the repository by its
name), so alerts on one package read one row each (`dependabot_signal_name`,
#3530). The label is a display name: the evidence carries `display_label: true`
and the scope gate (`scope_gate.signal_cve_ids`) reads no CVE id out of such a
label, so the gate's inputs are those of the package-named signal. The signals
recorded under the package alone are renamed by an administrator's one-off
`POST /api/v1/ctem-signals/dependabot/rename` (`dry_run` true by default answers
the count and a sample): only the label and that flag change, a signal whose label
moved since it was read is left to its newer name, a second run renames nothing,
nothing runs it at startup.

OpenAEV finding labels (#4292). A live `finding_created` finding is read
(`openaev_events._read_object`) as the first identity OpenAEV accepts: on a
`platform_managed` row, whose JWT is minted per person and whose owner is often the
seed account OpenAEV does not know, the run-as users of the integration's OpenAEV
signal sources, then the active administrators, the owner last
(`organization_pirs.ordered_identities`); the identity accepted is tried first next
time, and a read no identity could make logs a warning naming the integration. A
stored credential is the owner's, as before. The label is per type
(`providers/openaev/deliveries.finding_label`): a host, IP or port shows its value; a `text`
finding its `finding_name` and the first host of the value (`discovered_hosts
chat.example.com`); a credential its type alone. The signals recorded before with
OpenAEV's line are read again by an administrator's one-off
`POST /api/v1/ctem-signals/openaev/finding-labels` (`openaev_finding_relabel`):
`dry_run` (default) counts them without reading OpenAEV; an apply reads one page,
writes the live label and facts, decides each signal again and answers `next_cursor`.

An OpenAEV `asset_created` delivery records `surface_drift` only for an exposed,
network-reachable asset (#4307, `providers/openaev/deliveries.asset_exposure`): OpenAEV's
internet-facing flag, or a public address of its own on an asset of a reachable
category no agent enrolled. A code-platform object (`SOURCE_CODE`), an identity, a
container workload, an agent's endpoint or an asset whose kind was not read is a new
record, not drift: nothing is recorded, the next OpenAEV asset sync brings it into
the inventory. The label is composed from the observation (`New internet-facing host
<hostname> (<ip>) seen by OpenAEV <source>, <date>`, `display_label: true`), OpenAEV's
line kept as `openaev_message`. The administrator's one-off
`POST /api/v1/ctem-signals/openaev/asset-created/redecide` (`dry_run` true by
default; `cursor`, `limit`) reads every stored one again in OpenAEV: an exposed asset
is relabelled, an unexposed one that holds no case is discarded `not_surface_drift`
and re-keyed, an unexposed case member is flagged for the case re-scope
(`POST /api/v1/ctem-cases/rescope`, reason `not_surface_drift`; a case another member
holds stays open), an asset OpenAEV does not answer holds. Such a signal opens no
case before a port was read open on its asset (#6698, `ctem-scope-gate.md` section 4).

GitHub sends no webhook when it deletes a Dependabot alert (an advisory revision
replaces alert N by alert M for the same GHSA), so a deleted alert's member would
stay open. The daily background pass "dependabot deleted alerts"
(`providers/github/dependabot_gone.py`, #4224) lists each repository's open alerts, then reads
each open member's alert by number with the same credential: a 404 while the
listing answered closes the member through `close_signal_members` with the note
"alert deleted at GitHub", "(superseded by alert M)" when the repository holds an
open alert of the same GHSA and package. A by-number read answering 200 with
`state` `fixed`, `dismissed` or `auto_dismissed` (#4356: the closing delivery for
that alert was missed) closes the member with the note "alert <state> at GitHub",
with GitHub's `fixed_at` / `dismissed_at` time when present, counted as
`closed_at_source`; a 200 `open` stays present. A `fixed` or `auto_dismissed` alert
goes through the manifest guard of the webhook path first (`providers/github/dependabot_close_guard.py`, `check`
on the REST alert body): a pin still in the vulnerable range records a
`source_contradiction` and keeps the member open (counted `contradicted`), a patched
pin closes with the guard's note, an unread manifest closes nothing and counts an
error; a person's `dismissed` closes as it reads. Whatever the source, the last
member closing never resolves a case whose `ctem:remediation:<case>` decision is
open, nor a patch or upgrade case whose running versions still read an asset below
the fixed version: the rescan is stored inconclusive with a `note` event ("close
proposed" or "close held") and the case keeps its state and its work
(`close_hold.source_close_hold`). A 403, an error, a listing that did not
answer or no credential closes nothing and counts an error. A run stops at its
deadline and the next cycle goes on from the repository it stopped before.

A GitLab dependency vulnerability (#1331, slice 3) comes with the GitLab asset
source, not from a webhook: the project's dependency list
(`GET /projects/:id/dependencies`, GitLab Ultimate) names the vulnerabilities
of each dependency when the token may read the security dashboard
(`organization_context_code.gitlab_dependency_findings`). After the sync saved,
`code_findings.record_findings` records each one as a path 3 signal keyed
`<project id>:<vulnerability id>`, provider `gitlab`, with the package,
installed version, PURL, manifest, severity and link, and the repository's
path, id and identity key (`<host>:repository:<id>`) in `evidence.assets`. The
dependency list names no fixed version, so the case keys on the path and the
package (`fix_resolution.fix_of`), never a guessed version. A vulnerability
a project read whole no longer lists closes its members (a cut, refused or
off-tier list closes nothing). Read-only: nothing is written to GitLab.

A Defender device vulnerability (#3927, slice 1) comes with the Defender asset
source the same way: after the machines and the software inventory,
`organization_context_microsoft.read_defender` reads the tenant's
`/api/machines/SoftwareVulnerabilitiesByMachine` export (permission
`Vulnerability.Read.All`) into findings per machine read in the sync. After the
sync saved, `record_findings` with `code_findings.DEFENDER_TVM` records
each one as a path 1 signal (`new_vulnerability`, lens `inside`, subject the
CVE), provider `defender`, keyed `<deviceId>:<cveId>:<vendor>/<software>`, with
the software, the installed version Defender measured, severity,
exploitability, the recommended update, and the device's name, Defender id and
identity keys (Entra device id, hostname, FQDN) in `evidence.assets`. The case
reads `installed_version` as the running version, so a workstation case shows
a verified version instead of one inferred by name matching. A CVE a device read
whole no longer lists closes its members; a refused or cut export records and
closes nothing, and the devices and software still sync. It is the source
`defender:sync` of path 1 (kind `sync`, on by default: it mirrors the OpenCTI
cases reader on inventory software with a measured version), bound once a
Defender integration is connected; taking it off the path stops the recording.
Read-only: nothing is written to Defender.

Vulnerability scanners on one shared finding model (#3927, slice 2,
`scanner_findings_sync`, the reader of each vendor in
`integrations/providers/<vendor>/findings.py`, their shared model in
`services/ctem/sources/scanner_findings.py`): each scanner reader answers `ScannerFinding`s per
scanner asset id (asset name, identity keys: hostname, FQDN, IPs, the asset id;
MACs; the CVE; the scanner's check id; severity; the installed and fixed
versions the scanner wrote in its own output, never guessed; first and last
seen; state). Each open finding is one path 1 signal (`new_vulnerability`, lens
`inside`, subject the CVE, key `<asset id>:<CVE>:<check id>`) recorded through
`code_findings.record_findings`; a finding reported fixed, or no longer
reported on an asset a complete export listed, closes its members; a failed or
cut export records and closes nothing. Tenable is the first reader (the
`/vulns/export` of open, reopened and fixed findings, one finding per CVE of a
plugin, versions from the plugin output). The `scanner sync` pass of the CTEM
tick starts each scanner's export once a day, detached from the pass budget,
with a one-hour backoff after a read that did not complete, on the platform's
connected integrations; never on copilot. A large read routes in committed
batches (#5314) under the signal inbox's record-time gate (#5382: the
organization's reads built once for the whole read, no OpenCTI read per
finding, a new CVE signal left `new` for the scope gate's bulk pass), and a
read cut mid-routing is continued by the next one: the run keeps its start
(`resume_from`, two days at most) and the findings whose signal was seen since
are not routed again, still counted current for the close step. The run is
kept as running before the export and at each page of it (#7158), so a read
killed in its export is the source's last run and reads interrupted once it
stops moving (`exposure_findings.RUN_STALE_SECONDS`). It is the source `tenable:sync` of
path 1 (kind `sync`, on by default: it mirrors `defender:sync`, a measured
version on an inventory asset). Read-only: nothing is written to the scanner.
Qualys (slice 2b) reads every page of `/api/2.0/fo/asset/host/vm/detection/`
(New, Active, Re-Opened and Fixed, results shown, `id_min` followed from the
truncation warning, XML parsed with defusedxml), then the KnowledgeBase CVEs of
each QID in batches of 200; a potential detection is no measurement and records
nothing; the check id is `qid-<QID>`. Rapid7 InsightVM (slice 2b) reads every
cursor page of `POST /vm/v4/integration/assets?includeSame=true` (new and same
findings open, remediated ones close), then the CVEs of each vulnerability id
from `/vm/v4/integration/vulnerabilities`; versions come from the finding's
proof; the check id is `vuln-<id>`. Both are cut past 200 pages (records and
closes nothing) and are the sources `qualys:sync` and `rapid7:sync`, on by
default for the same reason as `tenable:sync`.

The EDRs join the same model (slice 4). CrowdStrike Spotlight reads every
`after` page of `/spotlight/combined/vulnerabilities/v1` (status open, reopen
and closed, facets cve, host_info, remediation): one finding per CVE on a host
(`aid`), the installed version read from the app's `product_name_version`, no
fixed version (Spotlight names an action, never a version), the check id
`spotlight`; a closed record lists its host so its CVE closes. SentinelOne
reads every cursor page of `/web/api/v2.1/agents` (not decommissioned), then
of `/installed-applications/cves`: one finding per CVE of an application on a
listed agent, the installed version the agent reported, the check id
`app-<application>`; a CVE on an agent the read did not list is left out.
Both are cut past 200 pages and are the sources `crowdstrike:sync` and
`sentinelone:sync`, on by default as `defender:sync` (a version the sensor
measured). The CrowdStrike cryptographic inventory (#3976) stays with
`crypto_sync`: the vulnerability pass never stores or clears it.

EDR sensor coverage (#3927 slice 4b, `sensor_coverage`): the source
`xtm_one:pass` of `blind_spot`, off by default (new after #2436, it mirrors no
default-on source). It runs at the end of the daily inventory evaluation
(`inventory_staleness`, `sensor_coverage` in its outcome), once the
inventory was read whole, and also when path 6 is excluded. It reads the
inventory records of category `host` page by page (keyset on the record id,
20,000 at most) and, per canonical asset, the latest `last_seen_at` of a record
of an EDR source (every source the integration catalog types `edr`, read by
`source_types.sources_typed`; #6760). A device
with no EDR record is `no_sensor`; one whose EDR records were all last seen
past `attack_surface.stale_after_days` is `sensor_silent`; an EDR record with
no date is never silent. One signal per device (dedupe key
`blind_spot:xtm_one:<detail>:asset:<id>`, or `record:<id>` while the identity
engine has not matched it), lens inside, the device's name and identity keys
in `evidence.assets`. Nothing is evaluated while no record of an EDR source
exists (`skipped: no_edr_source`): without a sensor fleet every host would
read as a blind spot.

A person's decision and an offline device are never re-raised (#6397). A
finding is not recorded when the device's record carries a lifecycle tag, or
when (`no_sensor`) its EDR record was excluded from its sync by a person
(counted `retired`: the record is gone and its own `external_id`, kept in the
earlier signal's evidence, is in that source's `excluded_external_ids`; another
id excluded on the source, or a signal without the id, proves nothing); nor
when the device's latest case on any trigger path was closed `not_relevant`
and no record has seen the device since that close
(counted `closed_not_relevant`; a sighting after the close raises again). Every
finding, `no_sensor` included, goes through the #4803 premise check: a
`no_sensor` device whose dated device-reported sources (an identity provider's
sign-in never counts) were all last seen past the threshold is handed to the
stale-asset path (counted `no_sensor_offline`), and a silent sensor whose EDR
record is the device's only dated source is `handed_to_stale` too, never held
as a coverage gap. A device with no dated source keeps the gap (never a refusal
on a doubt).

The sensor causes roll up per cause (#6393), as `version_unknown` and
`no_source` do (#5587): `coverage_causes.coverage_cause` reads the cause of a
`sensor_coverage_gap` finding from `evidence.detail`, so every `no_sensor`
device joins one case keyed `restore_coverage:cause/xtm_one/no_sensor`
("Restore EDR coverage: no sensor reports on N devices") and every
`sensor_silent` device one keyed `restore_coverage:cause/xtm_one/sensor_silent`,
never one case per device. A control reading of a silent sensor joins that last
case too (#7319, `ctem-cases.md`). The coverage sweep (`merge_coverage_cases`) folds
the per-device cases opened before the fix into the cause case (merged, their
Loop work cancelled, no notification), and closing a cause case with no
action sets its waiting blind spots aside under either key layout. The daily
evaluation ends by settling these cases with no new signal (#6682,
`settle_coverage_members`): earlier readings close and the title gives the
devices of the open members.

A coverage gap that names no fix of its own joins the open case of its scope
(#6400, `scoped_join.scoped_case`): a `blind_spot` or `control_decay`
signal keyed on its device alone (`restore_coverage:asset/<device>`,
`restore_control:asset/<device>`), whose key matches no open case, and whose
primary asset (the `primary_asset` sources of its gate decision) or inventory
asset group is already held by an open `restore_control` or `restore_coverage`
case (the union of its linked signals' scopes), joins that case as an issue. No
case opens and no `ctem_case.opened` event is raised, so no Loop run starts; the
signal's `decision.joined_case` carries `reason_code` `joined_scoped_case`
with the case id, key and what they share. Precedence: a key match first
(the signal's own fix, an open per-cause roll-up included); then the scoped
join, for a signal keyed on its device alone, a shared primary asset before a
shared group, the oldest case first; then a new case. A signal whose key names
its fix never takes the scoped join (#6828): a coverage cause
(`restore_coverage:cause/`), a control, a fleet-wide fix or a first-measurement
group opens or joins the case of that fix, whatever other case shares its
primary asset. A case is one fix with the devices it applies to, and a joining
signal also gives the case its urgency. Roll-up cases (`restore_coverage:cause/`,
`restore_control:first_measurement/`) are never a scoped target, and a
group holding more than 500 records never makes a match.

Not merged is not uncovered (#6395): before raising `no_sensor` for a
canonical asset, the pass reads its `possible_matches`. When a matched asset
holds an EDR record whose sensor is active within the threshold, the device is
one endpoint the identity engine kept as two assets (an Intune record and a
Defender record with different Entra device ids, or an OpenAEV record with no
device id): the pass records `merge_candidate` instead, naming both asset ids
and the kind and value that matched (`own_asset_id`, `matched_asset_id`,
`matched_kind`, `matched_value`). A strong-key match the identity engine
refused counts alone, the one refused because one source lists both assets under
different ids included (#6616); an IP or name hint counts only when both assets
carry the same name, compared as the host name the hint is built on: "MacBook
Pro de Jean" is "MacBook-Pro-de-Jean", and `ws-7.corp.example.com` is `WS-7`
(a name that is no host name is compared as written). Two different machines
keeping one generic name are therefore a `merge_candidate`, for a person to
merge or split. A shared MAC address, whatever refused it, counts only when
a record of each asset goes by one same name or hostname: two laptops behind one
dock share its address, and the unprotected one stays `no_sensor`.

A silent sensor replaced by an active one is a reconciliation too (#6616): when
a device's own EDR record is silent past the threshold and a possible match on
its serial or device id (never a MAC address, a name or an IP) holds a dated
active sensor, the pass records `merge_candidate` with
`own_sensor_last_seen_at`, never `sensor_silent`. When one EDR source lists both
assets, the silent record must have stopped by the time the active one entered
the inventory (`REPLACED_WITHIN`, one day): two records that reported side by
side are two machines cloned with one id, and the silent one stays
`sensor_silent`, as does a silent record nothing dates.

Every `merge_candidate` rolls up under one reconciliation case keyed
`restore_coverage:cause/xtm_one/merge_candidate`, never a per-device coverage
case. The re-scope rule (`case_rescope`) closes an open `no_sensor` gap
whose possible match now reports (`sensor_on_possible_match`), an open
`sensor_silent` one whose replacing record does (same reason), and a
`merge_candidate` whose two assets were merged since: a device's own silent
sensor never closes it. For a `no_sensor` gap, a match whose last sensor
activity is older than the threshold, or a silent one with no known activity,
leaves `no_sensor` as it was; a silent one with activity inside the threshold
counts as active. The other coverage passes judged for the same assumption:
`case_rescope` (fixed here), `evidence_health`
(`no_source` / `version_unknown` read a source's own report of an asset, not an
EDR presence), `control_source_members` (reads the EDR's own machines,
never the inventory merge).

Coverage paths and cited CVEs (#4815): `blind_spot`, `stale_asset` and
`control_decay` are coverage gaps, never vulnerabilities. A CVE their evidence
cites is kept as context (`decision.inputs.related_cves`): the gate never
matches, scores or reads it as KEV (no `kev_always_in`, `cvss_min`, `epss_min`
or version check, `exploited_in_wild` false), and the case view never enriches
a coverage member (no `kev_count`, no `max_cvss`). A coverage gap is scored on
the gap: an inferred primary asset link alone caps it at P3
(`severity_capped_by` `coverage_inferred_link`). A recorder cites a related CVE
or case as `related_signal` / `related_case` text, never as a CVE id the gate
reads. A `blind_spot` whose subject is `inventory:source:<provider>` for a
provider of `PATH_SOURCES` (a signal source) is refused at record. The name is
read through `signal_sources.signal_provider_key` (#5161): a vendor or
product form of the key (`microsoft_defender_tvm`, `ms-defender`, `tenable_io`)
or a short name its provider declares (`SIGNAL_PROVIDER_ALIASES`: `mde`, `falcon`) names the same
provider. A signal and a case validation are stored under that key
(`signals.canonical_provider`, #5629; the dedupe key keeps the written
form, a module name is never taken from a vendor form), and every reader draws
the integration's catalog name and logo (`defender` reads "Microsoft Defender
XDR"; frontend `lib/provider-key.ts`, the twin of the backend rule); a string
naming no integration reads as written with the neutral sources glyph. What a signal
source sees and the inventory lacks is no coverage gap; the re-scope resolves an
open case whose every member is such a signal `not_relevant`
(`signal_source_not_inventory`) and cancels its open decisions.

Entra ID Protection risky accounts (#3927 slice 3, `providers/entra/signals.py`): once
a day, started on the `scanner sync` tick, each connected Entra ID integration
not taken off the source is read whole: `/identityProtection/riskyUsers`
(at risk or confirmed compromised) and the open `leakedCredentials` detections
of `/identityProtection/riskDetections` (next pages followed on Microsoft Graph
only, cut past 100 pages). An account at high risk, confirmed compromised, or
whose credentials Microsoft found in a leak is one path 10 signal
(`credential_leak`, lens `inside`, subject `identity`, the user principal name;
key `<integration id>:<user id>`): one case per account. An account a whole
read no longer lists (risk remediated or dismissed in Entra) closes its case
members; a failed or cut read records and closes nothing and backs off one
hour. A medium or low risk with no leak is left to Entra's own policies. The
evidence carries the risk level, state, detail and detection types, never a
credential. It is the source `entra:sync` of path 10, off by default (#2436:
new, it mirrors no default-on source); never on copilot. Read-only: confirming
or dismissing a risk stays the agent tools behind a person's decision.

SecurityScorecard ratings of tracked suppliers (#3927 slice 5,
`providers/securityscorecard/signals.py`): once a day, started on the `scanner sync` tick, each
connected SecurityScorecard integration not taken off the source is read whole:
`/portfolios` and `/portfolios/{id}/companies` (cut past 50 portfolios or 5,000
companies in one portfolio). A company is matched to a live tracked organization
by its name, else by its domain (whole, or its label left of the suffix); an
unmatched company is never recorded. A matched company at score under 70 (grade
D or F) or whose score dropped 7 points or more over 30 days is one path 11
signal (`third_party_event`, lens `world`, subject `third_party`, the tracked
organization's name; key `<integration id>:<domain>`), so the scope gate opens a
case when a primary asset depends on it and watches it otherwise, as for the
OpenCTI listener. A company a whole read no longer flags (score recovered, or out
of every portfolio) closes its case members; a failed or cut read records and
closes nothing and backs off one hour. The evidence carries the domain, score,
grade, 30-day change, industry, portfolios, the reasons (`poor_grade`,
`score_drop`) and the organization's relationship and criticality. It is the
source `securityscorecard:sync` of path 11, off by default (#2436: new, it
mirrors no default-on source); never on copilot. Read-only: following or
unfollowing a vendor stays the agent tools behind a person's decision.

A runZero asset no other inventory source knows (#3929,
`providers/runzero/signals.py`): after every asset write of the records
(`apply_record_import`, any source), the runZero source records whose
inventory asset no other source record joins are path 7 signals
(`surface_drift`, lens `outside`, subject `asset`, key
`unknown:<runZero asset id>`) through the shared sync recorder, with the
asset's runZero id, name and identity keys in `evidence.assets`. An asset
another source now knows, or that runZero no longer lists, closes its case
members. Above 1,000 unknown assets nothing is recorded (an inventory coverage
gap, logged). It is the source `runzero:sync` of path 7, off by default
(#2436: new, it mirrors no default-on source); never on copilot. Read-only:
nothing is written to runZero.

An Okta identity at risk (#3929, `providers/okta/signals.py`): an hourly
detached read (background pass `okta risk events`) of each connected Okta
integration's System Log over the last 24 hours, narrowed to
`user.risk.detect`, `user.risk.change`,
`user.account.report_suspicious_activity_by_enduser` and
`security.session.detect_client_roaming`. The newest event per Okta user is
a path 10 signal (`credential_leak`, lens `world`, subject `identity`: the
user's login, key `<okta user id>:risk`) through the shared sync recorder,
with the user id, risk level, detection names and client context in the
evidence (no credential value: an Okta event carries none). A newest event
that lowers the risk to `LOW` or `NONE` closes the identity's case members;
a read that fails or passes 20 pages records and closes nothing. It is the
source `okta:sync` of path 10, off by default (#2436: new, it mirrors no
default-on source), one integration taken off it per #2736; never on
copilot. Read-only: nothing is written to Okta.

A Snyk open issue (#3929, `providers/snyk/signals.py`): a detached read every 6 hours
(background pass `snyk issues`) of each connected Snyk integration: every org
the token reaches, its projects, and its open, not ignored issues of types
`package_vulnerability` and `code` (REST `/orgs/{org_id}/issues`). Each issue
is a path 3 signal (`code_flaw`, lens `inside`, subject `code`: the package,
else the issue title; key `<org id>:<issue id>`) through the shared sync
recorder, with the installed version, the smallest fixed version above it (an
upgrade case keys on it), the CVE, CWEs, severity, Snyk id and project in the
evidence, and the repository (the project name before `:`), the project name
and id in `evidence.assets`. An issue an org read whole no longer lists closes
its case members; an org whose read fails or passes 20 pages records and
closes nothing. It is the source `snyk:sync` of path 3, off by default (#2436:
new, it mirrors no default-on source), one integration taken off it per #2736;
never on copilot. Read-only: nothing is written to Snyk.

A Prisma Cloud open alert (#3929, `providers/prisma_cloud/signals.py`): a detached read every
6 hours (background pass `prisma cloud alerts`) of each connected Prisma Cloud
integration: the cloud accounts the key reaches (`GET /cloud/name`), then the
open alerts of every age (`POST /v2/alert`, time range `to_now` / `EPOCH`) of
the policy type each included source reads, mirroring the Wiz model of #3925:
a `network` policy alert is a path 5 signal (`new_exposure`, lens `outside`),
a `config` policy alert a path 3 signal (`code_flaw`, lens `inside`), a
`workload_vulnerability` policy alert a path 1 signal (`new_vulnerability`, lens
`inside`), all on subject `asset` (the resource name; key `<path>|<cloud account id>:<alert id>`)
through the shared sync recorder, with the policy, severity, resource type,
cloud, account and region in the evidence, and the resource id, RRN and name in
`evidence.assets`. An alert a cloud account read whole no longer lists
(resolved, dismissed or snoozed) closes its case members, a clean account
included; a read that fails or passes 20 pages records and closes nothing. The
same read asks the Code Security periodic scan for its open secrets
(`POST /code/api/v2/code-issues/branch_scan`, category `Secrets`, status
`Error`, paged by offset while `hasNext`): each one is a path 10 signal
(`credential_leak`, lens `world`, subject `code`) on its repository (key
`credential_leak|code:<violation>|<repository>|<file>`, the file path in the
evidence, the secret never read), one group read whole so a clean scan closes
what it opened. They are the sources `prisma_cloud:sync` of paths 1, 3, 5 and
10, off by default (#2436:
new, they mirror no default-on source), one integration taken off them per
#2736; never on copilot. Read-only: nothing is written to Prisma Cloud.

Every detached read above and below starts from one schedule (#7208,
`services/ctem/sources/schedule.py`): a module declares a `ScheduledRead` (its Redis
slot, cadence, the paths its source feeds and the read) and `schedule.start` starts it
when the source is on, no run of it is alive and the slot is free. A source that needs
more says so there: `backoff` (retry after a failed read), `lease` (the slot held only
while the run lives, scanners #5314), `on_demand` (read for a findings destination with
its paths off, #4642). A read with its own run (`code_findings_sync` and its
read-now lock, `exposure_finding_states`) uses the slot and the task of the same module.

The validation platforms (#6849, `services/ctem/sources/reads.py`): one detached read every 6
hours per provider (background pass `validation platforms`) of each connected
Horizon3 NodeZero, Picus Security and AttackIQ integration, off by default, one
integration taken off per #2736, never on copilot. The shared module holds the
exclusions and the recording; each provider's reader answers a
`SourceRead`. A read that failed or was cut records and closes nothing, and a
finding the read does not mention stays as it is: only a finding a reader reports
as proven gone closes its members, an `Observation` is a note on the case, in words: its
ids stay in the evidence. Each finding is a group of its own, so none closes another; the findings layer files it under the
machine it names (`FindingSpec.asset_of`), never under its own id, and one that names no
machine (a credential) is a signal only.

- **NodeZero** (`providers/horizon3/signals.py`): open and regressed weakness series, on
  `proven_exploitable` when the last weakness has `has_proof`, else on
  `new_vulnerability`; subject the CVE when it has one, else the asset. Rapid
  Response assets no series tracks. Credentials a pentest captured and used, on
  `credential_leak`: account, type and fingerprint, the secret never requested. Only
  a completed 1-Click Verify that names the weakness closes; `MITIGATED` without it
  and `NO_LONGER_FOUND` are notes. A person's annotation in NodeZero is shown and
  decides nothing. A tripwire alert is not a signal: no trigger path fits it. Its
  webhook (`providers/horizon3/webhooks.py`, header `X-NodeZero-Webhook-Token`,
  declared in `integrations/webhook_adapters/horizon3.py`)
  starts the assignments listening to `nodezero_tripwire_alert`,
  `nodezero_tripwire_test` or `nodezero_tripwire_unlabelled`: the vendor documents
  no body, so an event with no `is_test` label is never announced as a real alert.
- **Picus and AttackIQ** (`providers/picus/signals.py`, `providers/attackiq/signals.py`, one rule in
  `services/ctem/sources/simulations.py`): the last two completed runs of each simulation or
  assessment. An attack that reached its objective is `proven_exploitable` on the
  machine; one stopped before and not now, or a score down 10 points or more, is
  `mitigation_regression`. The first run read has no baseline, so it proves no
  regression. No CVE is ever written: a simulation proves a control failed on that
  machine. An attack a control stops is a note and closes nothing. AttackIQ publishes
  no reference of its result names; any name other than `Prevented` and
  `Not Prevented` says nothing.

A repository dependency known vulnerable in OpenCTI (#1331, slice 4,
`dependency_matches`): after a GitHub or GitLab sync is saved, each
repository's components that carry a PURL and a known version are looked up in
OpenCTI with the sync owner's own credential, in a session of its own after the
sync's commit. A Software whose `x_opencti_purl` names the same package (type,
namespace, name; qualifiers ignored) at the same version is the component; never
a name-only match. Each `has` relation from it to a Vulnerability is one path 3
signal (`code_flaw`, lens `inside`, subject `code`, source `opencti`, key
`<repository identity key>|<purl base>|<vulnerability id>`) on the repository
asset, with the CVE, CVSS, EPSS and KEV in the evidence. The fixed version is the
smallest Software version OpenCTI says `remediates` it above the installed one
(same PURL base when the remediating Software names one); the case then reads
"Upgrade <library> to <fixed version> in <repository>". No fix known: the case
keys on the package, nothing guessed. At most 2,000 components and 2,000
relations per sync. OpenCTI absent or failing records nothing and never stops the
sync. Read-only.

A GitHub repository security advisory the organization published on one of its
repositories (#1410) is a vulnerability in a product it ships: a path 1 signal
(`new_vulnerability`, lens `inside`, subject kind `vulnerability`) keyed
`<repository id>:<GHSA id>`. Only `repository_advisory.published` with the
advisory's own `state` at `published` records one: a private report in triage
(`reported`), a draft or a withdrawn advisory records nothing. The subject is
the CVE id when the advisory has one, else its GHSA id, so the same CVE seen
from OpenCTI lands on the same subject (related signals, one case per fix). The
evidence names the GHSA and CVE ids, severity, CVSS score, summary, advisory
link, affected packages with their vulnerable range and patched versions, and
writes the repository to `evidence.assets` as for a Dependabot alert.

A Wiz Automation Rule delivery (#3925 S3) reaches the integration webhook route
with the custom header `X-Wiz-Webhook-Token`, compared in constant time with the
Wiz integration's `webhook_secret`. Its event key is `wiz_<object>_<trigger>`
(`integrations/providers/wiz/webhooks.event_key`: `wiz_issue_created`,
`wiz_vulnerability_finding_resolved`). Four listener sources, each off by default
(new after #2436, none mirrors a default-on source): `wiz:listener:vulnerability`
(path 1, lens inside: a vulnerability finding with a CVE, subject the CVE so it
joins OpenCTI's subject, `fixed_version` keying the upgrade case), `wiz:listener:secret`
(path 10: the secret's type and path, never its value),
`wiz:listener:exposure` (path 5: an issue whose title or control says internet,
public or exposed; a `THREAT_DETECTION` issue never records, OpenCTI's `wiz-cloud`
connector holds incidents) and `wiz:listener:configuration` (path 3). The
resource's graph id (the Wiz inventory row's external id, #3938), its cloud id
(`providerUniqueId`) and name go to `evidence.assets`. A `resolved`, `rejected` or
`deleted` delivery closes the members the finding or issue id opened and records
nothing; an unsigned delivery closes nothing.

The polled side (#3925 S3b, `providers/wiz/signals.py`) shares the source
`wiz:listener:vulnerability` on path 1 (UX round 1 on #3969: one source and one
switch for both sides of the same findings, never a second chip), off by default. It
reads the open and resolved vulnerability findings every 6 hours
(`vulnerabilityFindings`, the query of `list_wiz_vulnerability_findings`) with the
first connected Wiz integration not taken off that source, read as its owner, in the
CTEM background passes. An open finding with a CVE records the same signal as the
listener (provider `wiz`, the finding id as external id), so a finding both sides saw
is one signal; a resolved finding closes the members it opened
(`close_signal_members`). It reads nothing while the source is off on the path
(`is_excluded`).

The pass keeps to the CTEM pass budget (review on #3969): each finding is written in
its own savepoint, each batch of `BATCH_SIZE` findings is committed and its case
events published, then the cursor (the page and the findings done in it) is kept in
Redis (`ctem:wiz-findings:cursor`, one hour). Past the deadline it stops after the
batch and the next cycle resumes from the cursor. The 6-hour slot is set only once a
read reached its end (or `MAX_FINDINGS`); a read Wiz refused holds it
`ERROR_RETRY_SECONDS` and keeps the cursor.

## 2bis. Signal sources (the dialog of the command center)

`GET /api/v1/ctem-signals/paths` also names, per path, what fires it
(`description`), its `sources` and its `status`, plus `count_30d` and
`last_signal_at` (the reader's visibility, as the signal list). Each source
also carries its own `count_30d` and `last_signal_at` (#2436): every system
recording point stamps `evidence.xtm_source_key` with the source key
(`provider:kind[:name]`), and `path_activity` groups on it; a signal
recorded before the stamp counts under its provider, credited to that
provider's unnamed source only when the path has exactly one. Additive: the
former fields are unchanged. The table lives in
`services/ctem/signals/signal_sources.py` (`PATH_SOURCES`), built from what each
provider declares with `register_signal_sources`
(`integrations/signal_sources.py`, #6760) in its own package: the paths it
feeds, the line shown, off by default or not, its place in the list, its short
names, whether it measures weaknesses, the events about one device and the module
that reads what a finding sits on. The service names only XTM One's own
platforms: a new source is declared, never added there. A test fails when a
listener row of section 2 has no source row.

| Source `kind` | What it is | `bound` when |
|---|---|---|
| `listener` | an integration delivery a listener row maps to the path | an integration of the provider is connected and either visible to the reader or added as a signal source (#6998); for the OpenCTI and OpenAEV listeners, which XTM One provisions, only when their objects exist and the last check passed (section 4bis) |
| `pass` | a scheduled pass: attack surface (Shodan, GTI; paths 5, 6, 7), evidence health (OpenCRQ; paths 9, 12) | the pass runs on a connected integration of the provider; `off` (never `bound`) when the provider is connected but the pass is off or names none of its integrations |
| `pir_playbook` | the OpenCTI PIR playbook (CTEM-05), delivered through the OpenCTI listener (paths 1, 2) | an enabled platform source holds a provisioned playbook whose last check passed (section 4bis) |

`status`, one per path, the one its sources say (UX round 1 on #2442):
`error` (a source is in error on one of its integrations: XTM One could not
provision it, or its findings reader last ended on an error, below;
`error_count` on the source, and per integration in `errors` its `reason`,
`reason_code`, `last_attempt_at` (the last check) and `fix` / `fix_route`
(#2637); critical tone, the chip says "N sources in
error"), `enabled` (one source bound and every source used on the path, of a
connected provider and not taken off it, is on; low tone) or `partly_enabled`
(one bound, another used source off or not set up; medium tone), never
`connected`: the status reads the sources' on/off state, never the integration
connection alone (#2436, Sam 26 Nov 2026; a provisioned source whose platform
source exists switched off reads `off` on the source, and the trigger an
assignment holds on that platform never turns a source on, #7331), `not_set_up` (none bound, a
source XTM One provisions has its provider connected but is switched on
nowhere, `not_set_up` on the source; neutral tone, action "Set up"), `off`
(none bound, one source `off`: its provider is connected, the source does not
run; neutral tone, action "Turn on" to its card in Settings > Organization),
`not_connected` (a source exists, none bound, off or not set up: no
integration of the provider is connected), `agents_api` (no automatic source:
agents and the API only, never read as connected). In the path panel the
source row of a provisioned source reads its platform status (Off, Connected
or Error), the same word as its lines.

A read the source refuses is the source's error (#7331, `signal_sources.read_errors`):
when the last findings read of a connected integration ended on an error, every
source that reader reads is in error there (`reason_code` `read_failed`), and the
Sources tab shows the same state, until a read succeeds. A 403 names the permission
to grant (Defender, CrowdStrike Spotlight). An integration taken off the source, one
whose intake is off and a provider that is not connected say nothing. On a path, a
reader who cannot change the integration is told to ask an administrator, with no
link (`read_failed_ask`), and one who cannot open it reads that it failed, never the
error's text (`read_failed_untold`). The Sources tab gives `last_run`, its error
included, to every CTEM right, as before.

So are the signed calls it refuses (#7523, `signals/refused_calls.py`): a source fed by
signed webhooks, an integration or a custom webhook source, is in error (`reason_code`
`calls_refused`, `calls_refused_ask` for a reader who cannot fix it) from the first call
refused for its signature since its last accepted one, and until the next accepted one. Read from the
recorded calls (`webhook_calls`, `webhook_call_counts`), nothing stored apart. The address of
a webhook is public, so only the calls of a network (/24, /48) that already sent this source a
verified call count, and only from three of them; a source that never accepted a call has no
known sender and keeps its state. The Sources tab gives `refused_calls` (`since`, `last_at`).

An opened source row is its configuration panel (#2740,
`frontend/src/pages/xtm-one/ctem/loop/SourceConfigPanel.tsx`), one skeleton
for every source kind: a header (what the source listens to; for a
provisioned source, one muted line on what XTM One provisions), then
labelled sections on one grid: Integrations (one aligned row per integration
with its state, run-as and Change, Open in actions and a labelled switch; a
pass's runs-on, schedule, organization-wide switch and settings button;
Connect), PIRs (the PIR playbook only), Objects in the platform (summarized
by kind, "1 notifier and 8 triggers", one row each once expanded past three:
the module event a trigger listens to or the path a playbook serves, owner,
Open; the fleets' objects in their own collapsed group) and Paths (the paths
one switch stops, as chips, this path marked; "Use on this path" as a
labelled switch). No sentence carries a link.

The evidence health pass is on by default (#1344): `evidence_health.enabled`
is unset until an administrator saves it. Unset (or the legacy stored default,
off with no integration declared) with no integration declared, the pass runs
on the single connected OpenCRQ integration; several connected and none
declared read `off` until one is picked. A declared integration is read as
declared, never swapped for another; an administrator who turned the pass off
keeps it off (the card's save of an off on the default setting names the single
connected integration, so the off holds: `evidenceHealthSavedIntegration`).
`evidence_pass.resolve_pass` is the one rule of the badge
and the tick, so the badge never reads Connected when the pass would skip. The
attack surface pass stays opt-in (it needs owned domains or ranges and spends
provider credits): a connected Shodan or GTI with the pass off reads `off`.
Listeners are bound on the integrations visible to the caller and on the ones
the organization added as signal sources (#6998): the page lists those for every
CTEM right, so its status and counts read them too. For a reader who cannot open
such an integration, its webhooks carry its name in place of their organization
or repository, and its read gaps are left out. Both passes
are read on the platform's connected integrations
(`signal_sources.platform_connected_ids`), because a pass is
organization-wide: a reader who cannot see the administrator's Shodan or
OpenCRQ integration reads the same `connected` or `off` as the administrator.

The Signals page (`/ctem/signals`) is a row of the CTEM menu group, between
Cases and Inventory (#1401), with the standard list header and no tabs: a
secondary "Sources" button top right of the header, with the connected count,
opens the signal sources as a page of their own (the Inventory Configuration and
Platform Health settings pattern), "Back to Signals" first, then its title.
That page (`/ctem/signals/sources`, `SignalSourcesPanel.tsx`) is a compact table grouped
by lens: trigger path, sources (the event sentence in a tooltip), status,
signals in 30 days, last signal, action; rows of at most two lines. The
Sources column lists what feeds the path on this platform: every source of a
connected provider (a provider with a bound source or a pass `off` on any
path, `connectedProviders`), each with its state: bound, Off, or Not set up
(the provider is connected, this source is not, e.g. the PIR playbook of a
connected OpenCTI). A source whose provider has no integration here is folded
into one muted "+N possible" whose tooltip lists them with "Not connected on
this platform" (`splitSources`, `sourceState`); a path with no source of a
connected provider lists them muted inline, under its Not connected status.
A path with more than four sources (nine on New vulnerability on a running
version with the #3927 scanners) keeps its row at two lines (UX round 1 on
#3996, B1): line 1 at most three chips of the sources on, in error or
waiting, line 2 every other source in the one-line compact form (short names
with their state, cut with an ellipsis). Line 1 never clips a chip (UX round 2
on #3996, B1): its chips narrow, each name cut with an ellipsis, and the
line 2 tooltip lists every source of the path with its state.
Connect sends a listener to
`/integrations/new?provider=`; Connect or Turn on sends a pass and the
playbook to their card in Settings > Organization (attack surface: outside
lens; evidence health: its card beside it on CTEM > Inventory, whose `?card=`
link opens the edit view on that card and writes `edit=1` in the same URL, so
the view outlives the card parameter the landing drops:
`ctem/inventory-edit-view.ts`). Those two edit the organization profile,
so only an administrator gets the button (`connectNeedsAdmin`); a reader reads
the status. Below the 4xl width the sources step into line 2 of the first cell
on one line, cut with an ellipsis, the whole list in a tooltip. An empty signal list
shows the table's standard empty statement alone; the summary strip carries
the connected count.

**Managing a path's sources (#1445).** A row of the signal sources page opens the
path's side panel (`SignalPathSourcesSheet`): every source of the path,
connected or not, its state (feeds this path, not used on this path, off, not
set up, not connected on this platform) and the control that exists for it.
A scheduled pass of the profile shows its organization-wide switch (the same
`enabled` its card writes, so no second store), the integrations it runs on,
a pointer to its card when no integration is chosen or no owned domain or
range is set, and the other paths it also feeds (`also_feeds`). A live
listener has no switch in the model: it runs while its integration is
connected, and the panel says so. The PIR playbook shows its state and points
to the PIR field. A provider with no integration here gets Connect.

Every connected source has "Use on this path", written by
`POST /api/v1/ctem-signals/routes/use` `{trigger_path, source_key, used}`
(`services/ctem/sources/signal_path_use`, administrators, #6987). Once the organization
holds a route or an added source, the switch removes the routes of the source on
the path, or writes them (the integrations the source already uses, else each
added integration of its provider, its connected ones being added first when
none is) and clears an older exclusion of the profile. The answer's `used` is
the state read back, and the page reports success only on it. Before any route
exists, the switch writes the profile: the per path exclusion
`signal_sources.excluded` of the organization profile, `{path: ["provider:kind"]}`
(`SignalSourcesSettings`, validated against `PATH_SOURCES`). An excluded source
is not bound on that path (`bound` false, `excluded` true, `available` true:
its provider still reads connected), so the path status and the connected count
follow, and it keeps feeding its other paths. The recording points read the
exclusions before they record (`signal_sources.excluded_sources`,
`is_excluded`): the listener and PIR playbook delivery
(`source_events.note_event`), the OpenCTI third party listener
(`note_tracked_organizations`), the evidence health pass, and the attack
surface pass, which skips a finding only excluded providers saw
(`attack_surface._kept_for_path`). Every write is a profile save, so the
controls are an administrator's; a reader sees the same states, controls
disabled.

Each source also names the integrations it reads (`integrations` on every
source of `GET /api/v1/ctem-signals/paths`, from
`signal_sources.provider_integrations`): `id`, `name`, `status`,
`webhook_secret_set` (a delivery records a signal only when signed with it),
`last_delivery_at` (when a verified delivery of that integration last reached XTM One,
whatever it recorded; `null` before any; table `ctem_integration_deliveries`, written by
`note_delivery` at most once a minute per integration and pod) and `used`. A
provider whose OAuth default app is configured lists it as `oauth_default`:
the provider-level webhook route delivers on it. `used` is false for an
integration in `signal_sources.excluded_integrations`, `{"provider:kind[:name]":
[integration id | "oauth_default"]}`; absent, every connected integration is
used. `note_event` takes the delivery's `integration_id` (the integration
routes and the durable inbox pass it, the provider route passes
`oauth_default`) and records nothing for a source that integration was taken
off (`integration_excluded`, cached like the path exclusions).

An integration used on a webhook listener that has no secret or no delivery yet shows its
one next step under its row in the path drawer (`SourceWebhookSetup`): for GitHub, an
administrator creates the webhook through the integration
(`POST /integrations/{id}/github-webhooks` with `org` for an organization webhook,
`events` the ones the listeners declare, `ensure_secret` generating the
integration's `webhook_secret` when it has none, kept in its encrypted config only), then
asks GitHub for a test delivery (`/github-webhooks/{hook_id}/ping`). By hand: the payload
URL, the secret generated once and shown once (`/github-webhooks/secret`, refused 409
once a secret is set), the content type, the events and the GitHub settings link. The
drawer header counts the sources waiting for their webhook and those not connected; a
source not connected shows Connect on its row.

The webhook events have one source (#6860): `signal_listeners.webhook_events` derives
them from `LISTENERS`, for one source (`webhook_events` on `GET /ctem-signals/paths`) or for
every source of its provider (`provider_webhook_events`, what a created webhook and the steps
by hand use). A new listener needs no second list. A last delivery proves nothing about
another event, so each integration also carries `incomplete_webhooks` (the webhooks XTM One
made that leave out an event of the source), `managed_webhooks` (none while it delivers: made
by hand, its events cannot be read, the event to check is named) and `read_gaps` (per reason
code, the repositories whose open alerts the last findings read did not list; the screen words
the code). A webhook that leaves out an event makes the source read "Webhook incomplete"
(`SourceWebhookEvents`). An administrator adds what is missing on a click
(`POST /github-webhooks/{hook_id}/events`): the events are read on GitHub first and all kept,
and the URL, the secret and the state are never sent.

A new webhook secret saved on the integration is sent to every managed webhook, the
assignments' own included (#7523, `on_update` of `lifecycle.py`). GitHub and the database cannot
change together: the secret is stored first with every webhook marked `pending`, then GitHub is
asked (`PATCH .../hooks/{hook_id}/config` with the secret alone, which leaves the URL, the events
and the active state), and each webhook keeps `secret_state` `sent` or `failed` with `secret_error`.
The answer of the edit waits for GitHub, 40 s per send. `POST /github-webhooks/{hook_id}/secret`
sends it again, nobody typing it. The same secret sent back asks GitHub nothing; a cleared one
is no rotation and leaves GitHub as it is. A webhook made by hand is not known here: the page says so.

`repository_advisory` also delivers vulnerabilities reported in private. Its listener keeps
published advisories only, and `repository_advisory.reported` reaches no assignment that
selects no event (`webhooks._CONFIDENTIAL_EVENTS`).

The open secret scanning alerts are also read daily and recorded as their deliveries are
(`GITHUB_SECRETS` of `providers/github/code_findings.py`): same source, path, id and switch, so an alert older
than the webhook opens its case and a delivered one no second. They are routed in batches of
100, and a run cut by an error is continued by the next one. A signal an agent recorded under
another id is not matched to its alert.

One GitHub integration feeds the listeners from any number of organizations and
repositories: one webhook each, all on the integration's payload URL and signed with its
one secret, which a later webhook reuses and never regenerates. Under the row of a GitHub
integration an administrator always sees its webhooks (`GitHubWebhookTargets`, from
`GET /github-webhooks?with_status=true`, which reads each one's newest delivery on GitHub:
`last_delivery_at`, `last_delivery_code`, `github_state` ok, missing or unreadable, never
failing the list), sends a test delivery to one, opens it on GitHub, removes one after a
confirmation (`DELETE /github-webhooks/{hook_id}`, the others untouched) and adds an
organization or repository at any time, the organizations the integration reaches
suggested. A second webhook on the same organization or repository is refused 409.

Several integrations of one provider feed one source (#3040), each its own row with its own
state, last delivery and "Use on this source" switch (an integration taken off the source
alone stops recording, `signal_sources.excluded_integrations`). The typical setup is one
integration per organization or token: an Aikido token covers one Aikido organization, so
four organizations are four Aikido integrations feeding the same source. "Add an
integration" (administrators) opens the new-integration page on the provider and comes back
to the source once it is created (`?return=`, a same-origin path only): the signal sources
page keeps the open path and source in its URL (`?path=<path id>&source=<source key>`), so
the return reopens the panel on that source's row. Each integration is its own block
(separated by a border), its overlap note directly under its own row. Every verified
delivery is attributed to the integration it came on: the recording point stamps
`xtm_integration_id` in the evidence and `merge_evidence` keeps every integration that saw
the signal in `xtm_integrations` (the Sources table counts it on each of their rows,
#6855); the catch-up resync of a purge (Aikido, Dependabot) does
the same per integration. The dedupe key stays per provider and alert, so two integrations
with a webhook on the same organization record one signal, seen twice; the source shows a
note under both rows naming the organization so one webhook can be removed. The drawer
header counts the integrations not connected one by one. No schema change: existing
bindings and exclusions are read as they are.

## 3. Model (`ctem_signals`, migration `c826ctemsignals1`)

One row per `(organization_id, recorded_by, dedupe_key)`.

| Column | Meaning |
|---|---|
| `organization_id` | The organization (FK, cascade) |
| `trigger_path`, `lens` | Section 2 (check constraints) |
| `source_provider`, `source_external_id` | Who saw it (`opencti`, `openaev`, `aikido`, `manual`...) and the object's id there; for OpenCTI the internal id of its extension (#2505: the STIX `id` is the `standard_id`, which changes on a rename or a merge), the STIX `id` when the extension is absent, the STIX ids kept in the evidence (`stix_id`, `stix_ids`) |
| `subject_kind`, `subject_ref`, `subject_label` | What it is about: `asset`, `software`, `identity`, `third_party`, `vulnerability`, `threat`, `code`; a stable reference (hostname, IP, URL, CPE, CVE id, account, organization) |
| `observed_at`, `first_seen_at`, `last_seen_at`, `seen_count` | The latest sighting, the first, the latest time seen, how many sightings |
| `evidence` | JSON, at most 8,000 characters: the facts and a `link` |
| `dedupe_key` | Default `<path>:<provider>:<external id>`, else `<path>:<subject kind>:<lower-cased ref>` followed, when the evidence names CVEs under `cve` / `cve_id` / `cves` that the ref does not hold, by `:<cves sorted, + joined, lower case>` (#5572: one signal per CVE on a subject), hashed past 200 characters; a caller may set its own. A later sighting never takes away a CVE an earlier one named: `merge_evidence` keeps them in `cves`. #6416: a subject key naming no CVE ends with what was found when the evidence says it (`finding_discriminator`: the ATT&CK technique ids under `technique` / `techniques` / `attack_technique(s)` / `mitre_technique(s)` or in `title` / `what` / `finding` / `summary`, sorted, `+` joined, lower case; else `f` and 12 hex digits of the SHA-256 of the normalised `title` / `what` / `finding`), so two findings on one asset are two signals; a claim (below) whose evidence names neither takes its `subject_label` as the title (`label_finding`), except when a source object id, a CVE, the subject kind (`vulnerability`, `threat`) or the path (`stale_asset`) already identifies the finding, or the label only repeats the reference; a listener's label never enters the key; a sighting naming nothing that identifies it keeps the key it always had. No migration rekeys a row: a sighting whose new key is unknown is recorded under its legacy key when a signal there carries the same discriminator (`SignalInput.legacy_dedupe_key`, `_same_finding_key`). #6543: a member signal recorded from a control reading (evidence `member_of_control_reading`) always ends with its control as the case loop keys it (`control_member_key`: `control_decay:asset:<device>:control/<id>`, or `:fix/<fix>`), so a device failing two controls is two signals, one per case; no other signal's key changes, and its legacy key is met only when the signal there names the same control and is in no case or in the case recording it. A claim (an intake `tool` or `api`, or a side finding) under a subject key keeps its first `summary`; a different later one goes to `later_summaries` (newest 5, 500 characters each); without a summary on both sides, another title, technique or label is such a change too (`changed_claim`), and a label that says what was found stays the first sighting's. Such a re-sighting of a signal in a case writes a `signal` case event (`from_value` the first summary, `to_value` the new one, `evidence` both as JSON); when the case is closed (`mitigated_watching`, `resolved`, `accepted_risk`) the signal goes back to the scope gate (state `new`, no case), which opens a case or holds it under the resolved or accepted key rules (#5618, #5902, #5935, #5961). The case write answers such a side finding with `joined_existing_signal`, `joined_case` (`case_id`, `case_state`, `back_to_gate`) and a `note`; `record_ctem_signal(s)` answer the same for a signal in a case, `joined_existing_signal` alone for one in none |
| `state` | `new` (written here), then `confirmed`, `to_validate`, `discarded`, `watchlist` (reconcile and scope gate, `ctem-scope-gate.md`), `case_opened` (cases from signals; a check constraint requires `case_id`) |
| `decision` | JSON written by the reconcile and scope gate: inputs, outcome, reason (`ctem-scope-gate.md` section 6) |
| `case_id` | The case the signal opened or joined (FK to `ctem_cases`, set null on delete) |
| `recorded_via`, `recorded_by` | `api`, `tool` or `listener`; `recorded_by` is `{user_id, agent_id, run_id}`: the user id (or `system` for a listener), and the agent and the run of a tool call (null otherwise) |
| `created_at` | when the row was first written |
| `gate_attempted_at` | the clock of the `new` recheck: the first sighting, then each gate decision attempt (a decision, a deferred row rotated, a failed row); a re-sighting moves `updated_at`, never this clock (#4972); the score recheck reads it too, and a sighting that makes the scores of a kept verdict due sets it back (#6539); null on a row written before the column, read then as `updated_at` |

**The version of a claimed finding (#6622).** A side finding (`update_ctem_case` `side_findings`) carries its version
facts beside its evidence (`VERSION_FIELDS`: `fixed_version`, `running_version`, `installed_version`, `version_basis`,
`version_verified`, `fixes`; a text, a number or a list for the versions). A fact the evidence already states is never
overwritten, and no version is read out of free text. One finding naming several devices speaks for all of them:
devices on different versions are one side finding each.

- **A later sighting never erases a version read** (`keep_version_facts`, claims only; a sensor's signal keeps its
  latest sighting). The running version and its basis are one claim, replaced whole by a sighting that states a
  version, kept when the sighting states none (a text alone, `unknown`) or only an inferred one over a version read. A
  sighting naming a fix replaces the stored `fixed_version` / `fixed_versions`; one naming none keeps them.
- **The answer says what the gate decided** (`gate_answer`, read after `evaluate_after_record`, on the close path too):
  `state`; when no case holds the signal, `reason_code` and `reason`; `next` when it waits for a version; `cves`, which
  are part of its key, so the agent can record the same signal again. A signal the gate has not decided is `new` with a
  `gate_note`, and so is said a re-sighting the gate did not decide again. `ignored_fields` names the fields not kept.

Idempotence: `services/signal_record.record_signal` is one `INSERT ... ON
CONFLICT (organization_id, recorded_by, dedupe_key) DO UPDATE`. The recorder
is part of the key: a caller never reads back, nor overwrites, a row another
user or a listener recorded under the same (guessable) key; it gets its own
row, and the reconcile step merges what several recorders saw. A sighting of
a known key by the same recorder moves `last_seen_at` to the later of the stored value and its own time, adds
one to `seen_count`, merges its evidence into the stored one (#2543,
`merge_evidence`, the stored row read under a row lock) and takes the
sighting's label when it carries one (`subject_label` is the incoming label, the
stored one only when the sighting has none), so a label a source corrected
reaches the row on its next sighting (#3217; a case title is never rewritten;
a claimed finding's label stays the first one, #6416);
recorder, state, decision and case stay as the first sighting and the next
steps left them. The merge takes the latest sighting's facts, except that the
devices of a case member are kept unless the source sent its whole list
(`whole_device_list`, #6739; `ctem-cases.md`, "A decision about a flaw"), the
PIR matches (`pir`) are merged by PIR id with the highest `score_at_delivery`
kept, `pir_floor_met` is the stored value OR the new one (a sighting with no
PIR data never downgrades it, and the listener writes no floor without PIR
data), and every source key that saw the signal is kept in `xtm_sources`
(written once two sources saw it), so `path_activity` counts the signal
under each of them. The result stays under 8,000 characters (the lowest PIR
scores dropped first).

One signal per CVE for software `has` relationships (#6301). An OpenCTI
`Software has Vulnerability` relationship from a real Software is keyed on the
CVE alone (`<path>:opencti:<CVE>`, the vulnerability's STIX id when no CVE id
is delivered), whatever the product: a vendor listing one Software per
hardware SKU no longer makes one signal per SKU. The product family stays in
the evidence only (`software`, the source name in `software_versions`). For an
evidence whose `stix_type` starts with `relationship:`, `merge_evidence` merges
the `software` list with the stored one (distinct, stored first,
`software_total` counting every product), never replaces it. The scope gate
decides a relationship signal on this list alone (#6309), so every product is
kept: `SOFTWARE_PRODUCTS_KEPT` = 2000 is a row-size guard far above any
advisory, not a working cap; any other signal keeps the latest sighting's `software`.
The gate-change test (`gate_fields_changed`) reads the merged evidence, so a
sighting that adds a product decides the signal again and a known product
does not. The signal inbox (#4888) folds every `has` delivery of one CVE before
the gate: the folded payload (`_xtm_folded_versions`) carries the first
`SOFTWARE_VERSIONS_KEPT` versions and, apart from them, the distinct product
families of every folded delivery (`products`, bounded by
`SOFTWARE_PRODUCTS_KEPT`), so a product folded past the versions kept still
reaches `software`. Each folded delivery brings its own product
(`software_fold` returns it with the key and the version), also when its
Software names no version (one Software per hardware SKU). Signals recorded before under `<CVE>|<family>` were
merged once by release 1.261228.1.
The backlog reads of a drain batch (`absorb_waiting`, `_superseded`,
`_fold_into_later`) end together at `fold_until`: `FOLD_SHARE` of the time left
before the last recording may start. Each runs under a server
`statement_timeout` at that bound, and `absorb_waiting` stops merging groups
past it; a read out of time folds nothing and its waiting deliveries stay for
a later batch (#6359: under an OpenCTI create burst they ran past the budget
and grace, and the cancelled batch settled nothing).

## 4. Three ways in

1. **Listeners** (`services/ctem/signals/signal_listeners.py`): `LISTENERS` is the
   declarative table (provider, event keys, object types, path, lens, subject
   kind). The three webhook routes that carry integration events (provider,
   integration, integration-assignment) hand every delivery to `note_event`
   after its signature check; no model call, no run, no quota. Only a
   delivery verified against a configured `webhook_secret` records a signal
   (`verified=True`): the routes accept an unsigned delivery when no secret
   is set, and such a delivery never plants a signal nor costs a write. A provisioned
   OpenCTI trigger delivers on the integration-assignment route, so the
   signal exists only for the objects an assignment subscribes to. OpenAEV
   events (`simulation_finished`, `atomic_test_finished`, `finding_created`)
   carry no exposure verdict yet: they get a row once their payload says
   what was proven.
2. **Agent tools** (`builtin_tools/ctem_signals.py`): `record_ctem_signal`,
   `record_ctem_signals` (#1726: up to 100 rows in one call, one savepoint per
   row and one commit, one result per row with its index; a refused row is
   rolled back alone; idempotent on the dedupe key like the single tool),
   `list_ctem_signals`, XTM One mode only.
3. **API**: `POST /api/v1/ctem-signals` (answers `created` and the signal),
   `GET /api/v1/ctem-signals?state=&trigger_path=&lens=&limit=&offset=`
   (newest sighting first, `total`, `counts` by state; #4492: `state` also takes
   the home exposure funnel stage views `in_scope` and `validated`, several counted
   states at once with `total` their sum (`SIGNAL_STAGE_VIEWS`, frontend
   `CTEM_SIGNAL_STAGE_VIEWS`), and `recorded_since` keeps the signals created at
   or after it, the 72 h number tile's window, so every home figure opens the rows
   it counts),
   `GET /api/v1/ctem-signals/{id}`, `GET /api/v1/ctem-signals/paths`.

### 4.1 The Signals list, paged on the server (#3158)

The Signals page reads one page at a time; it never downloads every signal.

- **Counts per source (#6855).** The Sources table (`attribute_signals`) and Top
  sources on the Overview (the `providers` of each `GET /ctem-signals/counts` row
  grouped by `source`) count a signal once for each provider its source names, so
  a provider with one added source reads the same figure as the Source filter over
  the same window. The rows can add up to more than the signals tile, which counts
  each signal once. A signal the attack-surface pass records again (a port that
  closed and reopened) gains the provider that saw it this time in its
  `source_provider` (`SignalInput.joins_sources`). A signal an agent tool recorded
  under a source that feeds nothing on its path takes the one connected integration
  the same recorder names when it records it again (`corrected_source`, #7522); a
  signal with a source object id, a `blind_spot` and a `stale_asset` never do. Any
  other re-sighting leaves the stored source as it is.
- **Several providers (#4013).** A source several providers saw in one pass
  (the attack-surface pass stores `shodan+censys`) is read as its providers:
  `provider_keys` splits it, the API adds `source.providers` (`["shodan",
  "censys"]`) and `source.name` reads `Shodan, Censys`; the `source_provider`
  filter, the source facet counts and the trigger filter match per provider
  (`provider_condition`: Censys keeps `shodan+censys`). The UI draws each
  provider's logo and name (`SourceBadge`, the first two logos then `+N`),
  never the joined key; the CSV export writes the names.
- **Filters.** `trigger_path` and `source_provider` take several values
  (repeat the parameter: any of them); `q` searches the subject label and
  reference, the source key and product name, and the type label
  (`search_condition`, case-insensitive); `sort` is one of `last_seen`
  (default, newest first), `first_seen`, `subject`, `path`, `lens`, `source`,
  `state`, `case`, with `direction` `asc` or `desc`, the id last so a page
  never repeats or skips a row.
- **`view=row`.** The compact row (`to_row_dict`): no decision record and no
  evidence body, about 1 KB instead of up to 75 KB. Its `decision` keeps the
  keys the state chip and the reason sentence read (`reason_code`, `outcome`,
  `reason_params`, `decided_at`, `incomplete`, `lookup_retry`,
  `reconcile.threat_lookup` and `cve_lookup`), its `evidence` the `link` and
  `software` (the first product family an inside signal names). The
  JSON keys are read on the page's ids only, never on the rows an OFFSET
  skips. The loop trace reads the whole record by id.
- **A CVE's world and inside signals (#4439).** One CVE gives a `world`
  signal (the vulnerability object) and one `inside` signal naming every
  product family it relates to (one per family before #6301); both carry
  the CVE id as subject. The list shows a Lens column (World, Inside, Outside; sortable, in the CSV) and the Signal
  cell names the product of an inside row (`CVE-X · dcs for windows`). The
  type label follows the lens (`signal_path_label`, `PATH_LENS_LABELS`):
  `new_vulnerability` seen through the world lens reads "New vulnerability
  published", through the inside lens "New vulnerability on a running
  version"; the filter options keep the path's own label. No dedupe key and
  no setting change.
- **`facets=true`.** `facets` beside the page (`signal_facets`, one
  GROUP BY query, #7344): `trigger_path` counts under every filter but the path,
  `source` under every filter but the source (the faceted count of the
  Filters panel: a value with count N keeps N rows), `state` under the base
  filters alone (lens, case, since), so the state tabs keep their totals
  whatever the table's filters.
- **Indexes** (migration `u3158sigidx1`): `(organization_id, last_seen_at,
  id)` read backward for the default order, `(organization_id,
  first_seen_at, id)`, `(organization_id, source_provider)`,
  `(organization_id, case_id)`.
- **`/paths`.** The counts by state, the activity per path and the activity per
  source come from one grouped read of the signals (`path_activity`, #7344),
  never one read each. It is not cached: the counts follow the caller's rights.
- **Browser.** `useCtemSignalPage`: one query per page, `keepPreviousData`
  while the next loads, 30 s stale time so a visited tab draws at once; the
  coalesced `ctem_signal_update` frame refetches the page on screen only.
  Export CSV reads every row of the filters 200 at a time, on demand.

Measured on 10,000 signals with a 60 KB decision record each (scratch
PostgreSQL 17, 20 calls): one page of 25 compact rows p95 9 ms, at offset
2,000 p95 10 ms; facets p95 7 ms (19 ms with a search); `/paths` source
activity 13 ms uncached. The former full read of one state (2,500 rows, 13
calls of 200) took 531 ms server side before any transfer.

## 4bis. Platform signal sources (#2434)

The sources XTM One must provision in the source platform before they
deliver (`platform_sources.PROVISIONED`: the OpenAEV listener, the
OpenCTI live listener, the OpenCTI PIR playbook) are platform objects, one
`ctem_signal_sources` row per `(provider, kind, integration_id)` (model
`models/ctem_signal_source.py`, migration `s2434sigsrc01`). No fleet,
agent or assignment holds them: disabling or deleting one never stops a
source.

- **Off by default.** A fresh platform has no row; the Sources API reads a
  source never switched on as `off`.
- **Enable with a run-as.** `POST /api/v1/ctem-signals/sources/enable`
  (administrator) takes the provider, kind, integration and run-as user, and
  provisions at once as that user (`platform_sources.enable`). The UI asks
  it in the enable dialog's "Act in <module> as" field before anything is
  created (#2650): the caller by default, an administrator may pick any active
  user from `GET /users/module-run-as?provider=` (users without the module
  connected listed disabled with the reason). An enabled source shows "Runs
  as" with Change, which enables it again as the new user: its objects are
  removed as the user who made them, then made again. It answers
  the row `connected`, or 400 with the exact reason (no run-as, run-as
  deactivated, run-as without a connection to the integration, no webhook
  secret, integration not connected, organization context missing for the PIR
  playbook) and leaves no object behind in the source platform. An object the
  refusal could not remove stays named in the row's state, main and per path,
  and the next pass removes it (#7504).
- **Only a path with objects of its own (#7504).** The OpenCTI listener whose
  main trigger has nothing to listen to (`idle`) is on while third-party
  events are used (`own_paths_used` in its state): `connected` through that
  path's trigger, `error` with that trigger's reason, or `waiting` with
  `no_organization_monitored` while no organization is monitored. A waiting
  source holds no object, is bound on its path and is never refused, off or an
  error; the first monitored organization makes the trigger, the last one
  turned off removes it. Every path off is still refused. Only the paths named
  in `own_paths_used` read `no_organization_monitored`; an added source whose
  every used path does has the state `no_organization` on the Sources tab and
  its page, never `reading`.
- **Disable.** `POST /api/v1/ctem-signals/sources/{id}/disable` removes the
  provisioned objects; a removal that fails keeps their ids and the error on
  the row, and the next pass finishes it.
- **Recheck.** `platform_sources.maintain` runs on the provisioning tick
  (`trigger_provisioning`): every enabled source is rechecked each
  `RECHECK_SECONDS`, an edited or deleted object is repaired, and a run-as
  that is gone or disconnected puts the source in `error` with that reason,
  never a silent stop.
- **Status.** `connected` only when the objects exist and the last check
  passed (`is_connected`); `waiting` (above); `off`; `error` with its reason. The path statuses of
  section 2bis follow the same rule (`signal_sources.provisioned_pairs`):
  a connected integration alone never reads Connected.
- **Receiver.** The provisioned objects post to
  `/api/hooks/integrations/{integration_id}/signal-sources/{source_id}`
  (`webhooks.receive_signal_source_webhook`): integration `webhook_secret`,
  per-source throttle, delivery de-duplication, then `note_event` records the
  signal. A source that is off or unknown is ignored. No run starts here.
- **Burst admission (#4354).** At most `CTEM_SIGNAL_SOURCE_WEBHOOK_CONCURRENCY`
  deliveries (default 8, clamped to 1..64 and to half of
  `DB_POOL_SIZE + DB_MAX_OVERFLOW`) are handled at once per process
  (`signal_source_admission`); past it a delivery waits for a slot before
  it reads the body or takes a pool connection, so a notifier burst never
  exhausts the web pool. It is never refused (no 429, no 503): OpenCTI never
  retries a webhook, so a refused delivery would be lost. The receiver reads
  the integration and source in one narrow row (provider, webhook config,
  enabled, the third-party path's organization ids), never the whole
  provisioning `state`.
- **Owners (#2640).** `GET /ctem-signals/sources` answers each object of a
  source with its `owner` (`Signals`) and, for a per-event trigger, its module
  `event`. The objects the fleets' assignments provisioned on the same
  integration (`opencti_provisioning` / `openaev_provisioning` in their trigger
  config) come apart in `fleet_objects` on the listener row, each with the
  owner its name carries (`XTM One - <Owner> - <Purpose>`,
  `platform_sources.object_owner`), so a source row counts only its own.
  A source trigger whose event a fleet also listens to carries `shared_with`,
  and the page says why both exist: each owner keeps its own trigger, its own
  receiver and its own run as its own run-as user (the source records the
  signal and moves the case, the desk runs its analysis); merging them would
  route a desk run through a Signals source it may have turned off.

## 4ter. Generic signed webhook sources (#2506)

A tool XTM One has no integration for records signals on one trigger path
through a webhook source (`ctem_webhook_sources`, model
`models/ctem_webhook_source.py`, migration `w2506webhooksrc01`). It is a
source of its path in the signal sources view: kind `webhook`, provider
`webhook`, key `webhook:webhook:<id>`, listed with its 30-day count.

- **Off by default.** `POST /api/v1/ctem-signals/webhook-sources`
  (administrator) creates the source off, with its name, path, subject kind
  and mapping; `PATCH .../{id}` switches it on or off, renames it or changes
  the mapping; `DELETE .../{id}` removes it (its signals stay).
- **Per-source secret, shown once.** The create and
  `POST .../{id}/rotate` answers carry `secret` once; it is stored encrypted
  and never read back. A rotation refuses the old secret at once.
- **Signed receiver.** `POST /api/hooks/ctem-webhook-sources/{id}`
  (`webhooks.receive_ctem_webhook_source`) checks `X-XTM-Signature:
  sha256=<hex HMAC-SHA256 of the raw body>` before anything else: a wrong or
  missing signature answers 401 and records nothing, the source on or off. A
  verified delivery to a source that is off answers `ignored`.
- **Mapping.** `mapping` names the dotted path (`event.id`, `items.0.name`)
  of the signal fields in the posted JSON: `id` (required, the signal's
  external id and dedupe key), `label` (the subject label), `severity` (kept
  in the evidence). A delivery with no id at its path answers `unmapped` and
  keeps the reason on the source (`last_error`).
- **Test.** `POST .../{id}/test` with a sample answers what the mapping reads
  in it, recording nothing.
- **Counts.** Every path of `GET /api/v1/ctem-signals/paths` carries
  `sources_enabled` (its sources on) and `sources_available` (its sources that
  are or could be on here); a source of a provider with no integration here
  counts in neither.

**Fleets route on signals.** The F2 triage assignments of the vulnerability
prioritization orchestrator (New KEV or EPSS jump, Vulnerability on software
we run, Vulnerability flagged in a PIR, Vulnerability sighted) are
`platform_event` triggers on `accepted_presence.recorded`, scope all, filtered on
`trigger_path`, `source_provider` and one routing fact each (section 6bis).
They provision nothing.

**Migration, no breaking change.** `adopt_from_assignments` runs first in
every provisioning pass. For each enabled built-in holder
(`HOLDER_ASSIGNMENTS`) whose objects exist, the source of the same
integration is enabled with the holder's run-as and provisioned. The holder's
own objects stay until that source is enabled and connected
(`replaced_by_source`), then its provider pass removes them: new before old,
no delivery lost. A refused adoption stays off with its reason and is tried
once (`adopted_from`).

## 4quater. The inventory evaluation of path 6 (#2642)

`services/ctem/cases/inventory_staleness.py` evaluates the inventory records of the primary organization as they stand: a record whose `last_seen_at` is older than `attack_surface.stale_after_days` (30 by default, set in CTEM > Inventory > Configuration) is `unseen`, a record whose `sync_id` names a sync that no longer exists is `orphaned`. A record of a sync whose last run failed or that paused itself is withheld and counted (`withheld_sync_failed`): its age is the sync's failure. So is a record nobody looked for since it was last seen (#7327, `services/ctem/assets/source_looks.py`): its sync runs once (`withheld_sync_once`: one read never proves an absence), is off (`withheld_sync_off`), or has no good run within `OVERDUE_AFTER` for its frequency, or none that started after the record's `last_seen_at` (`withheld_sync_late`). Switching a sync off writes no `paused_reason`, so `enabled` is read. A finding (`exposure_findings`, matched on the asset, not held) or a signal (matched on the asset's name, any path but `stale_asset`, `blind_spot` and `control_decay`) of the record's own source seen within the threshold is a sighting too (`seen_in_findings`). Once the sync runs again its records are judged as before. A record with no sync and an orphaned one are judged whatever the syncs do. `silent_reason` answers `upstream_sync_off`, `upstream_sync_late` or `upstream_sync_once` when records were withheld for it. At its end the pass takes back what was raised that way (`withdraw_unlooked`, `withdrawn: {signals, cases}` in its outcome): the case-less signals are discarded and the cases whose every member is one of them close, with the re-scope's reasons `source_not_read` and `seen_in_findings` and no other. `never_looked` judges the sync at the date the signal was raised, so a sync that goes off, late or failed after a good read takes nothing back. Each finding is recorded through `record_signal` (source `xtm_one:pass`, dedupe `stale_asset:xtm_one:<detail>:<record id>`). It runs daily on the autonomous tick (Redis slot `ctem:inventory-staleness:pass`) and once in the resync step of a purge (`resync_passes`); the source is always on and can be taken off the path like any other.

**A new build runs the passes once (#4996).** `services/ctem/scheduling/pass_release.py` gives the cadence slots of the attack surface, evidence health and inventory staleness passes back once per build, so pass logic a build ships reaches the open cases at the next tick instead of after the remaining window. `platform_builds.record_running_build` schedules it on the `platform.release.deployed` that says `rollout_complete: true` (the release, else the follow-up of a mixed rollout, #4701); a release with `rollout_complete: false` gives nothing back. The build is claimed once (`SET NX` on `ctem:pass-release:<version>:<git_sha>`, 30 days), so a second boot or refresh of the same build releases nothing; nothing is released while a purge runs (its resync runs the passes); a pass that is running is waited for (30 s polls, 30 minutes at most, else its slot is kept), and the next tick's `SET NX` on the slot still serialises the run when two builds serve at once. Only the slot is deleted: the inventory cursor of a run cut by its deadline (#3578) stays and the next tick resumes from it.

On the background loop the evaluation honours the pass deadline (#3578): records are handled in batches of 100, each batch's findings recorded, committed and published, then a keyset cursor is kept (`ctem:inventory-staleness:cursor`: organization, the run's `at`, last record id, counts so far, the inputs it was judged on: `stale_after_days`, the ids of every sync, the ids of the failed syncs and, when there is one, the syncs that run once, off or late at the run's `at` (`unread_syncs`, #7327); 2 days). A cursor whose inputs differ from the current ones is dropped and the run starts again from the first record, so one run never mixes two thresholds, and a sync deleted with its rows left (which turns them into orphans) restarts the run too. A run that reaches the deadline stops between two batches, answers `complete: false, deferred: true` and gives the daily slot back, so the next cycle resumes from the cursor with the same `at` and counts (`resumed` counts the cycles). The slot is kept, the cursor cleared and the outcome kept only once the cursor reaches the end. A run that fails or is cancelled past its budget (`asyncio.CancelledError`) also gives the slot back. The purge resync and `run_ctem_pass` pass no deadline: they evaluate the whole inventory from the first record.

The final part honours the same deadline and keeps its position in the same cursor (#6834). Once the inventory is read whole (or left out, path 6 excluded), `_coverage_passes` runs three steps: `sensor_coverage`, `blind_spot_rescope`, `coverage_cases`. The cursor then carries `final`: `inventory_read`, `truncated`, the `results` of the steps that ended and the `position` of the current one (last id handled, counts so far); its last record id is `null` when no record was read. Each step commits a unit of work, then keeps the position: a page of 100 device records for sensor coverage (the deadline is checked between two pages), the cases read in the seconds left for the re-scope (the deadline is checked between two cases, never its own 60 seconds) and one case for the settling. A run stopped there answers `complete: false` with the partial counts of the step under its name, and the next one goes on in that step; one cancelled in the middle of a unit does that unit again. The devices already judged are read back from the records up to the position, not kept in Redis, so a device whose records fall on both sides of a stop is judged once. In the final part only the threshold restarts the evaluation: a sync that fails or recovers does not, since the final part does not use the failed syncs. The outcome is kept before the slot is, so a cancellation in the last step (`close_observed_code_repositories`) loses its count alone, never the outcome.

The last outcome is kept (`ctem:inventory-staleness:last`, 30 days). `GET /ctem-signals/paths` answers, on every path that is on with no signal in 30 days, `silent_reason` `{code, detail, evaluation?}`: `never_evaluated`, `no_asset_past_threshold`, `upstream_sync_failed` or `inventory_truncated` (the inventory holds more records than one evaluation reads, 100,000 in pages of 5,000 keyed on the record id; the outcome counts them as `truncated`) for path 6, `listener_never_fired` for a path no source ever fed.

## 4quinquies. Loop guards: what XTM One wrote never comes back (#4641)

XTM One distributes findings and inventory to OpenCTI, OpenAEV and OpenCRQ (#4639). Before any distributor writes, every reader of those modules skips what XTM One itself wrote there: `services/xtm_one_authorship.is_xtm_one_authored(obj, destination, author_ids=())` is the one test, pure and per destination. An object is XTM One's when it carries an external reference whose source is `xtm-one`, the source tag `xtm-one` among its labels or tags, an origin `xtm_one`, an external id prefixed `xtm-one:`, the author `XTM One` (OpenCTI `createdBy`) or one of the caller's known author ids (run-as user, connector id), or, for an OpenCTI System, the description the outbound inventory sync writes. A distributor writes at least one of these marks on every object it creates.

Where it applies:

- `signal_listeners.match`: an OpenCTI delivery (`data`, PIR playbook events and the resync's replays included) or an OpenAEV delivery (`_openaev_event`, the finding and asset facts stamped on it) about an object XTM One wrote matches no listener and records nothing;
- `opencti_system` (`providers/opencti/systems.py`) and `openaev_asset` (`providers/openaev/inventory_reads.py`): a System or asset XTM One pushed is never imported back as an inventory row (the Systems query reads `description` and `externalReferences`);
- `evidence_health.gaps_of`: an OpenCRQ asset XTM One wrote, or whose every evidence source is XTM One, raises no evidence or coverage gap; an asset with no source keeps its `no_source` gap.

Tests: `tests/test_xtm_one_authorship_4641.py`.

## 4sexies. Exposure findings: intake apart from the routing (#4642)

Every reader writes what it read to `exposure_findings` before the routing of this page decides whether it also becomes a signal (`services/exposure_findings.record`, then the path check). Three switches, three meanings: the intake of an integration (`exposure_intake`, no row = on) decides whether it is read at all; the routing (`signal_sources.excluded`, `excluded_integrations`, unchanged) decides whether a finding becomes a signal on a path; the demand (`source_in_demand`) reads a polled source only when a path or a distribution destination uses it. A source off every path keeps its findings, so they can be distributed to OpenCRQ, OpenCTI and OpenAEV (#4639) without opening a CTEM case. A cut or failed read writes and closes nothing. A signal about a vulnerability, a threat or an identity whose evidence names no asset (an OpenCTI CVE, `email-addr` or `user-account`) records no finding (#5820, #6863): the signal and its scope decision are unchanged. The layer, its rows, retention and read API are in [exposure-findings.md](exposure-findings.md). Tests: `tests/test_exposure_findings.py`.

### Distribution: the shared layer of the destinations (#4645)

The distributors (OpenCRQ evidence `services/exposure_distribution_opencrq`, OpenCTI vulnerabilities in `organization_context_opencti_outbound`, OpenAEV external findings `services/exposure_distribution_openaev`) ride an outbound organization sync. `services/exposure_distribution` is the layer they share, wired per `(source, section)` in `_READERS` (a module without a distributor has no entry, so its syncs are not destinations; the OpenAEV row, #4787, reads the finding plan summary of the `assets` sync, its `aevf:` outbound ids, and counts the findings OpenAEV answered `rejected`):

- `run_stats(sync, plan)` reads what one run did with its findings (pushed, withdrawn, rejected, error); `organization_context_sync._run_outbound` writes it as `last_result["distribution"]` (with `last_success_at`, kept across a failed run) and observes the per-process series `xtmone_distribution_findings_{pushed,withdrawn,rejected}_total` and `xtmone_distribution_run_seconds`, label `destination`.
- A module that answers it lacks the push (`NEEDS_OPENCRQ_EVIDENCE`, the OpenCTI `NOT_SUPPORTED`) is state `not_supported`, shown as `Module does not support this push yet`, never an error and never a failing health check.
- Health: `xtm_one.distribution_destination` (platform checks, warning, one result per destination sync) fails on an error, a rejected finding, a pause, or no good push for 3 h / 2 d / 8 d by the sync's frequency.
- Purge by source: the sync filter `finding_excluded_providers` (providers, lower case). Each distributor drops those findings from its read (`keep_finding`), so the closure rule withdraws what they pushed at the next run; restoring the provider lets them back. API (administrators, XTM One mode): `GET /api/v1/exposure-findings/destinations`, `POST .../destinations/{sync_id}/purge` and `.../restore`, body `{provider}`, audited on the sync.
- The Destinations tab per module (#4787, `services/exposure_destinations`): `GET /api/v1/exposure-findings/destination-modules` answers one card per module with its state read live: `not_connected` (no connection for the caller), `not_supported` (OpenCRQ without the evidence procedures of opencrq#713, OpenAEV without the external-finding ingest of openaev#10472; OpenCTI has no module-side check, connected is supported), `off`, `on` or `paused`, plus the kinds it accepts, its `finding_*` filters, its run-as and the last run's destination view. `POST .../destination-modules/{module}/preview` plans the next run with `apply=false` (push and withdraw counts, nothing written); `.../enable` writes the switch (`findings`, `push_findings` for OpenCTI) and the `finding_*` filters on the module's outbound `assets` sync, creating it (daily, run as the picked user, checked by `module_run_as.resolve`) when absent and queuing its first run for the scheduler's next tick (as an off destination switched on is), never the next daily slot, and refuses a module not connected (400) or not supported (409); `.../pause`, `.../resume` and `.../disable` (findings off, so the next run withdraws what XTM One pushed; a paused sync is resumed so that run happens); `.../sync-now` (#5058) queues an on destination's run for the scheduler's next tick through `organization_context_sync.queue_now` (the Run now path, never a run in the request), refuses an off or paused one (409) and queues nothing while a run is queued or running. Each card carries `run_status` (`queued` while due, `running` while its run lock is held, else null) and the Destinations tab reads the cards every 3 s while one is set, so the run's counts show without a reload. Every write is audited on the sync.
- The OpenCTI push (#4944) takes the same `finding_*` filters as the other modules: `organization_context_opencti_outbound.finding_filter` is the shared OpenCRQ filter narrowed to open vulnerabilities, applied in SQL on the open-findings read. Its dialog also writes `markings` (marking-definition STIX ids, at most 20, listed for the run-as user by `GET .../destination-modules/opencti/markings`), set as `object_marking_refs` on every object of the bundle (System, Software, `uses`, Vulnerability, `has`). #5533: the read has no cap. `_open_vulnerabilities` keyset-pages `(last_seen_at, id)` by `FINDINGS_PAGE` to the end, and so does `exposure_distribution_opencrq.read_findings` (OpenCRQ and OpenAEV, `PAGE_SIZE`); only `READ_BUDGET_SECONDS` stops a read early, which then answers how many findings wait (`exposure_findings.count_after`). A cut run pushes what it read and withdraws nothing (`OutboundPlan.findings_partial` / `findings_waiting`, the evidence summary's `complete` / `waiting`); the destination view carries `partial` and `waiting`, and the card says "N findings wait for the next run; nothing is withdrawn until all are read." (no chip). `run_stats` carries `matched` (findings the filters kept on a pushed System, already in OpenCTI or not) and `partial`, so the card tells nothing new (`pushed` 0, `matched` > 0) from nothing found (`matched` 0). The Vulnerability is never deleted, and only the `has` this sync created is withdrawn.

## 4septies. Explicit signal routes (#4686, S1c)

A route (`ctem_signal_routes`, migration `r4686sigroute1`, model `models/ctem_signal_route.py`) names one trigger path, one source (`provider:kind[:name]`) and one integration, or every integration of the source (`integration_id` empty, `oauth_default` for the provider's OAuth default app); `origin` is `person` or `migration`. A source will feed a path only when a route exists, replacing the exclusion lists of s.2bis. `services/ctem/sources/signal_routes.routes_from_profile` writes the routes effective under a profile (not excluded on the path, a default-off source only when included, provider connected or needing no integration, one route per integration still used when the profile takes one off the source), and `is_routed` is the recording points' question. `PATH_SOURCES` stays the compatibility table. First slice: the table and the pure service only; no recording point reads routes yet, no row is written, so nothing changes. The later slices write the routes at upgrade, move every recording point from `is_excluded` / `integration_excluded` to `is_routed`, drop `excluded`, `included` and `excluded_integrations`, and replace the Paths tab. Tests: `tests/test_ctem_signal_routes.py` (parity with the exclusions per path, source and integration).

Routes API (slice 2a, administrators, XTM One mode): `GET /api/v1/ctem-signals/routes` lists the stored routes with `origin`, `created_by` and `created_at`; `POST /api/v1/ctem-signals/routes` adds routes and `POST /api/v1/ctem-signals/routes/remove` removes them, body `{routes: [{trigger_path, source_key, integration_id}]}` (1 to 200). `services/ctem/sources/signal_route_store` writes them: a source must be listed for the path in `PATH_SOURCES`, a custom webhook source (`webhook:webhook:<id>`) feeds only the path it was created for, and one refused route writes nothing (422). Adds are idempotent on the unique key, a remove of an absent route is not an error, the integration id is stored lower-case, and each write that changed a row leaves one audit entry (`ctem_signal_route`, `create` or `delete`). The recording points still read the exclusion lists, so these routes change no signal until the next slice moves them. Tests: `tests/test_ctem_signal_route_store.py`.

Added sources (slice 2a', refinement of 10 Dec 2026): connecting an integration and adding it as a signal source are two acts. `ctem_added_sources` (migration `s4686addsrc1`, model `models/ctem_added_source.py`) holds one row per `(organization, provider, integration_id)`: an integration id, `oauth_default`, a custom webhook source id (`provider` `webhook`), or empty for a provider that needs no integration; `paused` true is intake off with its routes kept; `origin` is `person` or `migration`. `services/ctem/sources/added_sources` holds the provider catalog (`catalog`: every provider of `PATH_SOURCES`, its source keys, the paths each can feed and the suggested ones, `default_on`), adds (idempotent, every source checked first: a provider that produces signals, an integration of that provider, an existing webhook source; one refused source writes nothing), pauses and resumes, removes (the routes of that integration go with it; a route of every integration goes once no integration of the provider is left added; a webhook source takes its own routes), and lists one page searched on the server (integration name or provider, filters provider and paused, with the paths each source feeds). API (administrators, XTM One mode, at most 200 sources per call, each change audited as `ctem_added_source`): `GET /api/v1/ctem-signals/added-sources/catalog`, `GET /api/v1/ctem-signals/added-sources` (`q`, `provider` repeated for several providers, `paused`, `state`, `kind`, `sort`, `offset`, `limit` up to 200; a source with no integration is named by its product, never its provider key), `POST /api/v1/ctem-signals/added-sources`, `POST /added-sources/pause`, `POST /added-sources/resume`, `POST /added-sources/remove`, body `{sources: [{provider, integration_id}]}`. `POST /added-sources` answers `added` (a count) and `sources`, the ones this call added: the Add source dialog reads every added source before it offers any (an added one is ticked, disabled and links to its page) and writes routes for the answered `sources` only, so a source already there keeps its own routes (#6853). No recording point reads the list yet: the intake switches and the exclusion lists stay in force until the slice that writes the sources and routes effective at upgrade (every integration that feeds a path or a destination today) and moves the recording points. Tests: `tests/test_ctem_added_sources.py`.

Written at upgrade (slice 2b): `services/ctem/repairs/signal_routes_upgrade` writes once, for the primary organization, the rows that say what records today, origin `migration`, from the worker's upgrade steps (`ctem-signal-routes-upgrade` in `upgrade_repairs`). `plan` is pure: the routes are `routes_from_profile` of the current profile over the platform's connected integrations (a provider's OAuth default app counted as `oauth_default`), plus one route per custom webhook source to its path; the added sources are exactly the integrations those routes name (a route of every integration adds each connected integration of its provider, a provider that needs no integration is added once); an integration whose `exposure_intake` is off, or a webhook source switched off, is added paused. `write_upgrade` skips an organization that already holds an added source or a route (the rows are the marker: a rerun writes nothing, a person's choice is never overwritten). Still no recording point reads the rows. Tests: `tests/test_ctem_signal_routes_upgrade.py`.

Read by the recording points (slice 2b-ii): once the organization holds a route or an added source, `excluded_sources` and `excluded_integrations` answer from them (`signal_sources.routed_maps`, pure part `route_maps.maps_from_routes`), so every recording point follows the routes with no change of its own; the passes handed a profile (attack surface, inventory staleness, sensor coverage) read the same maps through `excluded_for`. A source with no route on a path is off there; an integration not added, paused, or named by no route of its source (when no route of that source covers every integration) feeds nothing for it; a provider needing no integration feeds only while added and not paused. Before the upgrade writes a row the profile's lists apply as before; after it, what the old Paths panel still switches off in the profile (`excluded`, `excluded_integrations`) stays off too (union) until slice 3 deletes the panel, so no switch records more than before. Every route or source write drops the recorders' 30-second exclusion cache of the pod. Parity tests: `tests/test_ctem_signal_routes_recording.py` (the maps of the routes the upgrade writes equal the profile's maps for every source a connected provider can feed).

## 4octies. Side findings of a case become signals before any close (#4994)

A side finding is an exposure an agent meets while working one case that is about another subject (an identity, an IP, another asset). `update_ctem_case` takes `side_findings` [{subject, subject_kind, trigger_path, source, evidence}]: each is checked with `signals.normalize` before any write, recorded at once through `record_signal` (subject and source make the dedupe key, so a subject recorded elsewhere is joined, never duplicated) and linked from one `side_finding` history event (`issue` `signal:<id>`, `to_value` `recorded` or `unrecorded`, `reason` the finding as JSON, `evidence` why it is not recorded yet). `services/ctem/cases/case_side_findings` holds it.

The close guard: every close (`cases_store.update_case` for a person's or an agent's close, the re-scope sweep in `case_rescope`) first records the side findings of the case not recorded yet (`record_pending_before_close`). One that still cannot be recorded holds the close: `update_case` refuses it with `close held: ...`, the sweep proposes the close instead, the reason in the history.

A `blind_spot` side finding the premise check refuses (a device every source stopped reporting) is a verdict, not a failure: its event is written `refused_premise` (`case_side_findings.REFUSED_PREMISE`), the close guard never retries it and it never holds a close. Every side finding meets the premise check whatever its intake (`record_signal(check_premise=True)`), and the close guard records through the closer's intake (`CLOSER_INTAKE`: `tool` for an agent, `api` for a person, `listener` for a sweep), so no retry path bypasses a refusal. `update_ctem_case` answers `side_findings`: one entry per finding the call or its close guard recorded or refused (subject, trigger_path, recorded, signal, case_id when a case was opened, status and why when not recorded). The premise also declines to refuse when a compared inventory source saw no device of the organization later than this one (`sync_lagging`, `CoverageContext.source_alive`): a stopped sync is never read as a silent device.

The agent rule `CTEM_SIDE_FINDING_COVERAGE_RULE` and the two orchestrator personas say side findings go in `side_findings`, never only in a note.

The subject of a side finding is one exact name (#7535): the scope gate never reads a name out of a sentence or a list. Several devices go in `evidence.assets`, what was found in `evidence.title`. A finding held `subject_unresolved` answers `next` (`unresolved_subject.next_step`, the text `record_ctem_signal` answers as `hint`): the exact names to add on the same signal, or the names given that the inventory lacks.

A threat reach with no verified version: on a `relevant_threat` signal the typed products come from the threat's own software list, so `scope_gate.threat_unverified_reach` reads the reach on the hops alone (`name_only_reach` with `typed_products` False); a threat whose hops are none `version_verified` stays a candidate (`to_validate`, kind `unverified_threat_reach`), after the PIR desk hunt rule.

## 5. Visibility

Signals are organization data; their content is what the recorder chose to
write, not a mirror of a source product's object (cases render per viewer,
`ctem-cases.md` principle 8; signals do not, so they never copy a source's
restricted fields). An administrator reads every signal of the organization;
anyone else reaches CTEM only through the CTEM capabilities of a role one of
their groups carries (#1748, #2441, #5157: `ctem.signals.view`,
`ctem.cases.view`, `ctem.cases.decide`; `services/ctem/core/access.py` is their one
reader, `services/capabilities.py` resolves them as a family of their own, so a
CTEM role narrows no general capability and the `Default` role carries none).
Without a right there is no CTEM at all: every signal
and case route answers 403 (a router dependency), no CTEM tool is wired in
their turns or runs (`access.wires_ctem`), the `ctem_signal.*` and
`ctem_case.*` events are neither offered nor saved in their triggers
(`platform_events.ctem_event_error`), and the menu hides the section. There
is no own-signals fallback. Two built-in roles and two built-in groups are
seeded in XTM One (`services/ctem/core/groups.py`; roles found by
`roles.builtin_key`, groups by `groups.seed_key`; a built-in group is renamable,
its members, managers and roles manageable, and never deletable: 409): "CTEM
Viewers" (the "CTEM Viewer" role, both views; Auto join on, #2478: every active account at its first seed, every
account created afterwards once, at its creation; the single sign-on auto join
skips it (`groups.JOINED_AT_CREATION_KEYS`), so an administrator's removal
holds; migration `t2478viewersaj01` turned the toggle on once on platforms
seeded before, and nothing turns it on again, so a toggle-off holds) and
"CTEM Operators" (the "CTEM Operator" role, both views and decide; empty). A
view capability reads every signal and case of the organization as an
administrator does and writes nothing (a triage or a case write answers 403, a
tool answers "Refused"); `ctem.cases.decide` also triages the signals and
changes the cases. The group page's Roles tab (`GET`/`PUT /groups/{id}/roles`)
gives a group its roles. Migration `r5157ctemroles01` mapped each former
`groups.ctem_access` to its role and dropped it with `groups.ctem_notify`: a
decision card goes to every decide holder it is routed to, and the first
answer closes it for all. Two organizations never share a row (the unique key holds the
organization).

An agent tool takes the administrator's reach through
`agent_tool_admin_bypass`: strict admin access for agent tools and the
Platform Health reach keep an administrator to their own signals. A CTEM
right of the person the run acts for gives the organization's reach in the
tools too (`scope.ctem_right` names it). Every
`list_ctem_signals` answer says which rule applied (#1359), so an empty page
is never read as an empty organization: `scope` holds `applied` (`own` or
`organization`), `acting_user`, `is_admin` and `reason` (`administrator`,
`not an administrator`, `strict admin access for agent tools`, `Platform
Health reach`); under `own`, `hidden_by_scope` counts the signals the same
filters match beyond the person's own (a count only, no content) and `note`
is the line the agent repeats. Who reads what is unchanged.

## 6. Agents

The tools are offered to the built-in `ctem-assistant`,
`ctem-discovery-analyst`, `ctem-vuln-prioritization-orchestrator`,
`ctem-vuln-triage-analyst`, `ctem-threat-response-orchestrator` and
`ctem-threat-relevance-analyst`, acting for the person the turn or run acts
for. No persona or seeded assignment uses them yet: the fleets are rewired on
signals and cases in a later step of the loop.

`list_ctem_signal_sources` (#2637) answers every path with its `status`,
`sources_in_error` and each source's `state` (`error`, `on`, `off`,
`not_used_here`, `not_configured`, `not_set_up`, `not_connected`), an error
carrying its reason, last attempt and fix: the status and text of the Signal
sources page, so a monitoring agent reads why a source is in error. A source
switched off after a refused enable for a missing setting (no run-as, run-as
without the integration, no webhook secret, organization context missing;
`source_status.CONFIGURATION_CODES`) is `not_configured`, never
`error`, and counts in no path's errors.

Any other agent reaches the signals through the `signals` built-in tile
(#5222, split out of `ctem`; the former `ctem_read` and `ctem_repair` ids are
renamed into `ctem` and the migration `t5222tiles01` adds `signals` to every
agent holding `ctem`): `list_ctem_signals` with the same visibility as
section 5, triage, sources, passes and `get_ctem_signals_settings` /
`update_ctem_signals_settings`. The case functions stay on the `ctem` tile
(`dev-docs/ctem-cases.md` section 8.1); the inventory reads and the exposure
findings are the `inventory` tile's ("Inventory and findings").

### 6.1 Administrator functions: run the loop end to end (#2830)

The `signals` tile also carries six administrator functions
(`builtin_tools/ctem_admin.py`), so an agent (a partner orchestrator over A2A
included) runs a reset and the passes itself. Each re-reads at call time that
the person the turn or run acts for is an administrator, as the route does;
anyone else is answered `Refused: ...` and nothing is read or changed.

| Function | Route or code | Notes |
| --- | --- | --- |
| `get_ctem_signal_purge` | `GET /ctem-signals/purge` | counts, artifact counts per module, confirm word, resync routes and default windows, the running or last job |
| `purge_ctem_signals` | `POST /ctem-signals/purge` | `confirm` (the word), `resync`, `resync_windows`, `resync_sources` (validated by `signal_resync.plan`), `module_artifacts` (`keep` default, `remove`; section 6ter), `keep_manual` (default true; section 6ter); `always_ask`: every call waits for a person; a running job is refused; the job writes its own audit row |
| `run_ctem_pass` | `module.release_pass_slot` then `module.scheduled_pass`, as the resync step | `attack_surface`, `evidence_health` (control decay, blind spot), `inventory_staleness` (alias `inside_state`); refused while a purge job runs or intake is paused; a pass off in the profile answers `skipped`; the answer carries `settings` (the profile values the pass runs with, `pass_runs.pass_settings`: the profile stays the source of truth, no settings argument) and `run` (the kept run, below); `dry_run: true` answers `settings` alone and runs nothing (#3059); `attack_surface_reraise` (#3079) runs `attack_surface.reraise_baseline` as `POST /ctem-signals/attack-surface/reraise-baseline` does (commit, then `publish_pending`), `dry_run` answering the hosts |
| `evaluate_ctem_signals` | `POST /ctem-signals/evaluate`, `POST /ctem-signals/{id}/evaluate` | one `signal_id`, or one page of the gated signals (#2882): optional `state` (one gated state, `watchlist` for a held-signal recheck), `limit` (default 200, cap `MAX_BULK`) and `cursor`; rows are read oldest id first after the cursor and decided until `TRIAGE_DEADLINE_SECONDS` (60 s), the decided rows committed; the answer is `evaluated`, `counts` (by state after), `deferred`, `total` (the whole selection, never cut), `next_cursor` (`null` at the end) and `truncated`; the caller calls again with `next_cursor` until it is `null`; a signal that opened a case is refused |
| `count_ctem_signals` | `signals.count_signals` | counts grouped by `trigger_path`, `state`, `reason_code` (the gate decision's, `null` before a decision), `source`, `lens` (#4492; also over HTTP, `GET /ctem-signals/counts?group_by=...`, the home exposure funnel), `recorded_hour` and `recorded_day` (#4281: the UTC hour or day the signal was recorded, its volume per source over time), `decided_hour` (the UTC hour of the gate's latest `decision.decided_at`, #3042), `case_state` (`open` or `closed` by the state of the signal's case, `null` for a signal in no case, #4241); filter `decided_since` on that time; `recorded_since` (inclusive; `signals.count_signals` also takes `recorded_until`, exclusive) filters on `created_at`, the time `recorded_hour` and `recorded_day` read, so a past bucket stays the same across reads (#4500), while `since` filters on `last_seen_at`, which moves forward on every re-sighting (a past `recorded_hour` bucket read with `since` grows between reads); the answer's `time_basis` names the time each filter and bucket reads; no rows. A `case_opened` signal of a closed case counts under the `state` key `case_closed` and the `case_opened` filter keeps the signals of an open case only (#4241); `state=case_closed` on this function, on `list_ctem_signals` (#6741) and on `GET /ctem-signals` keeps the others, and each list row carries `case_state` (`open`, `closed`, `null`). A signal decided twice counts once, at its latest decision: there is no transition history, so decisions per hour are the latest decision of each signal |
| `get_ctem_pass_outcomes` | `ctem_admin.pass_outcomes` | read only (#3042): the attack surface's latest committed pass (`pass_to_dict` without `coverage`, or `never_run` with `why_no_pass`), the inventory evaluation's kept outcome (`inventory_staleness.last_outcome`) and the evidence health pass's kept outcome (`evidence_health.last_outcome`: `at`, `scenarios`, `recorded`, `new`, the events, `by_state` per OpenCRQ state, or `skipped`); `null` for a pass with no outcome kept (never ran, or older than the 30-day Redis key); `runs` (#3059): the last run of `attack_surface`, `case_sweep` (#4703), `evidence_health`, `inventory_staleness`, `lookup_retry`, `new_signal_recheck`, `parked_recheck` (#6628), `changed_recheck` (#7355), `score_recheck` (#6320) and `signal_inbox` (#4172) (`pass_runs.read_all`: `started_at`, `finished_at`, `duration_s`, `settings`, `trigger` `schedule` / `run_ctem_pass` / `purge_resync`, `state` `running` / `completed` / `skipped` / `failed` / `interrupted`, `outcome` or `error`); `signal_inbox_depth` (#4172): the verified deliveries waiting in the signal inbox, `null` when unreadable; `signal_inbox` (#4281): the top provider and event key groups waiting, the oldest age, accepted and settled per minute over 15 and 60 minutes, `drain_eta_minutes` (`null` when the inbox does not drain; #5235: on the 15-minute rates, the 60-minute ones only when no settled rate of the last 15 minutes is kept, so it follows a burst) and `deferral_reason` (`pass_budget_reached`, `only_retries`, `gate_reads_building`, `nothing_recorded`, `pass_failed`, `pass_interrupted`, `batch_limit`, `no_run_kept`, `pass_running`; while a pass is in flight it is read on the newest finished run, `pass_running` only when none is kept, #4727); with `inbox` (dimensions `provider`, `integration_id`, `event_key`, `attempts`, `age`, comma-separated, or `true`) it answers the inbox composition alone: count, oldest and newest per group (at most 200 rows, `truncated`), the integration's name, the rates, and `head`, the first 10 deliveries of the claim order without payload (`signal_inbox_metrics`, read only, on the intake engine), and `dead_lettered` (#7273), the deliveries past an attempt cap, which `total`, `rows` and `head` leave out (`null` with a `dead_lettered_note` when the count cannot be read, never 0); `inbox="dead_letters"` (#7273), alone, lists those deliveries instead (`signal_inbox.dead_letters`: the full `count`, then `limit` rows, 50 by default and at most 200, newest first, with id, provider, integration, event key, attempts, `accepted_at`, `dead_lettered_at` and `last_error`, no payload); its `last_error` goes through `signal_inbox.readable_error` (first line, at most `READABLE_ERROR_MAX` characters, credentials, URLs and quoted values masked), since a stored database or validation error can quote the delivery: the administrator route `GET /ctem-signals/signal-inbox/dead-letters` keeps the stored text, and a replay stays on its `POST .../replay`; with `name` (#4414) it answers that pass alone (`ctem_admin.named_pass_outcome`: `run`, its kept `outcome` or, for `signal_inbox`, the inbox figures) and its `history`, the last `NAMED_HISTORY_LIMIT` (5) runs unless `since`, `until` or `limit` say otherwise, never `passes`; `cancellable` (#4703): every pass of the background loop (`ctem_admin.cancellable_passes`) by its id (`background_passes.pass_id`, the id the `ctem_pass_cancelled` evidence names), with `display_name`, `tracked`, `budget_seconds`, `grace_seconds` and `cancelled_last_hour` (`{count, last_at, slot}` or `null`); `name` takes that id or the display name (`ctem_admin.resolve_pass_name`): a tracked pass answers its run and history with its budget and cancellations, any other pass its budget and cancellations with `tracked: false` and the note `not tracked: ...`, never a refusal; only a name of no pass is refused with every id; never runs a pass |
| `ctem_ticket_priorities` | `ctem_admin.ticket_priority_view`; a save as `PATCH /organization-context` with `ticketing` | read (#3079): `priority_map`, the provider's `defaults` (its `TicketingProvider.default_priorities`, empty for a system whose tickets carry no priority), and for Jira `allowed`, the priority names the project offers for `record_type` (`null`: the scheme could not be read); `priority_map` `{P1, P2, P3: name}` replaces the map, checked by `ticketing.target_problem` as the settings save is (a name the project lacks is refused with the allowed ones), and saves the next profile version (`saved_version`); refused with no ticketing target |
| `repair_ctem_signals` | `attack_surface.repair_rolled_back_case_opened` (`POST /ctem-signals/attack-surface/repair-rolled-back-case-opened`), `attack_surface.repair_partial_read_new_hosts` (`POST /ctem-signals/attack-surface/repair-new-hosts`) | #4249: `kind` `rolled_back_case_opened` or `new_hosts`; `dry_run` true unless the call passes `false` (a missing or unreadable value stays a dry run); answers the route's body with `kind`: `discarded`, `cases` or `hosts`, the capped `signals`; commits as the route |

A pass run (#3059, `services/ctem/scheduling/pass_runs.py`, its records in `services/ctem/core/pass_records.py`) is written `running` at its
start with its settings and a heartbeat key (60 s, refreshed while it runs),
then rewritten at its end with the timing, the state and the counts. A
`running` record whose heartbeat expired is read `interrupted`: its process
ended mid-pass (a restart, a lost pod), and its work is rolled back to its
last committed batch. A pass cancelled past its budget is kept `failed`.
Records live 30 days in Redis; without Redis nothing is kept and the pass
still runs.

`list_ctem_signal_sources` answers what the Signal sources page reads (#3042):
per path `count_30d`, `last_signal_at`, `silent_reason` (`silent_reason`, with
the inventory evaluation's outcome for `stale_asset`) and `quiet_reason` when
the path counted nothing; per source `count_30d` and `last_signal_at`
(`source_activity`), under the caller's scope. A source its provider's findings
reader reads (`exposure_finding_inventory.reader_covers`, from the reader's
specs) carries that reader's `last_run`; a source that only comes by webhook has
none. What the read could not read for one source (#7158) is that source's
`read_gaps` (integration, `reason`, `count`, `names`, `permission`), under the
page's visibility rule. `reader_failing` of the path is the field to check: true
when a `last_run` there ended on an error, or when a source used on the path has
a gap. `status` is the page's: it says a failed read (#7331), never a gap.

`list_ctem_signals` and `count_ctem_signals` take a `reason_code` filter
(`decision.reason_code`, `signals.reason_code_condition`) and a `cve`
filter (#2880, `signals.cve_condition`): a CVE id, any case, matched in
`subject_ref`, `subject_label` and the evidence text, never a longer id;
anything but a CVE id (4 to 19 digits after the year) is refused. The `cve`
filter is wider than `signal_cve_ids`, which the gate decides on: it also finds
an advisory's CVE, a CVE in a free text and one in a display label.

Both filters, and the counts grouped by `reason_code`, read two small indexed
columns, never the decision or evidence records (#6880,
`services/ctem/signals/signal_filter_keys.py`): `source_status.reason_code` and
`ctem_signals.named_cves` (every CVE id in those three texts, upper case). One
row trigger derives them on every insert and on every update of the subject, the
label, the evidence or the decision, whoever writes: no writer sets them, and
they are read in SQL only. `named_cves` is `NULL` on a row written before the
trigger and not filled by release 1.261228.1; the filters read that row's
records instead, so an answer is right. A new filter or count on
the reason code uses these helpers, not `decision ->> 'reason_code'`.

The same trigger keeps `source_keys` (#6303), the sources that saw the signal:
`xtm_sources` of the evidence, else `xtm_source_key`, else `source_provider`.
`path_activity`, behind `GET /ctem-signals/paths` on every CTEM screen,
counts by it: on the evidence, one read of 260,000 signals went through about
16 GB of pages and slowed every read beside it. A read over all the signals
never names `evidence` or `decision`: derive the key it needs here.

Past the statement timeout, both functions say so and name the filters that
narrow the call; any other error keeps the generic message.

The `state` filter of `list_ctem_signals` and `count_ctem_signals` takes every
state key of `counts` (`SIGNAL_FILTER_STATES`, #6741): `case_opened` keeps the
signals of an open case, `case_closed` those of a closed one, so a list's
`total` equals the count of that key. The stage views of the page (`in_scope`,
`validated`) are not agent filters. The stored `state` of both stays
`case_opened`; every row of `list_ctem_signals` (full, compact and `signal_id`)
carries `case_state` (`open`, `closed`, `null` for a signal in no case). The
tool adds it to the full rows (`page_case_states`, one read per page);
`to_dict`, the REST shape, does not carry it.

`list_ctem_signals` takes `compact` and `fields` for a bulk read (#4225).
`compact=true` answers one short row per signal (`signals.to_compact`,
keys `COMPACT_SIGNAL_KEYS`), read in SQL (`list_signals(bulk=True)`) so neither
the evidence nor the decision record is loaded:

- `id`, `trigger_path`, `state`, `case_id`, `case_state`, `subject_label`,
  `last_seen_at`, `seen_count`, and `facts`, the `routing_facts` of the evidence
  and of the decision's `exploited_in_wild` (section 6bis).
- `decision`: the short decision of the Signals table (`reason_code`,
  `outcome`, `decided_at`, `reason_params`, `incomplete` and the two OpenCTI
  lookup states), bounded whatever wrote it. A string over 60 characters ends
  with `…`, a list keeps 3 items then `… +N`, and `reason_params` holds at
  most 200 characters; `reason_params_cut: true` says something was cut.
  `inputs`, `scope` and the `reconcile` lists are read with `signal_id`.
- `software`: `{first, names}`, `null` when the signal names none. `first` is
  the evidence's first `software`, else the gate's first `software_refs` entry
  (a CVE's or a threat's software read from OpenCTI is in the decision, not in
  the evidence); `names` is how many it names, the longer of the two lists.

`fields` keeps only the named top-level keys of the shape asked for
(`SIGNAL_KEYS` for the full shape), an unknown key refused with the valid
list. `total`, `counts` and the `scope` block are the same as the full read; a
`signal_id` read and a call without these arguments keep the full `to_dict`
shape.

## 6bis. Signal events and the CTEM signal trigger (#1409)

Two platform events (`services/platform_events.PLATFORM_EVENTS`, listed by
`list_platform_events`), never one per sighting:

| Event | Raised when | Raised by |
|---|---|---|
| `accepted_presence.recorded` | the first sighting of a signal, after the scope gate gave its first verdict (or none when the gate did not run) | `signal_admission.evaluate_after_record` |
| `ctem_signal.triaged` | a later evaluation changes a verdict the signal already had (`confirmed`, `to_validate`, `watchlist`, `discarded`) | `scope_gate_store.evaluate` with `events`, from `POST /ctem-signals/{id}/evaluate` and `POST /ctem-signals/evaluate` |

A re-sighting raises nothing; the first verdict of a new signal is carried by
`recorded`, never a `triaged`. Both are queued in `pending_events.PendingEvents`
and published after the commit, `recorded` ahead of the case events of the
same sighting. Event ids are stable (one per signal for `recorded`, one per
verdict change for `triaged`).

The gate run by a recording or a background pass gets no event list, so it raises
no `triaged`. When it joins a signal to a case that waits for a decision, the re-check
it asks for (`ctem_case.rescope_requested`, #6580) is kept on the session and raised
after the commit (`scoping/commit_events.py`, [ctem-cases.md](ctem-cases.md)).

**Payload: ids and routing only.** `signal_id`, `trigger_path`, `lens`,
`source_provider`, `subject_kind`, `verdict`, `case_id`, `pir_floor_met`,
`facts`, plus `previous_verdict` on `triaged`. These are the filter keys.
`facts` (#2434, `signals.routing_facts`) holds yes/no only, never a
value: `kev`, `epss_high` (EPSS at or above 0.5), `sighted`,
`software_named`, `pir_flagged`. The agent reads the
signal itself with `list_ctem_signals signal_id=...` under the run's
permissions.

**One reader for KEV and EPSS (#7278).** Sources write them under several
names (`kev` or `cisa_kev`, `epss` or `epss_score`). `services/ctem/core/evidence_scores.py`
holds the names and the readers; the scope gate, the routing facts, the cases
and the exposure findings use it, so a new name is added there only.

`facts.kev` can come from two places:

| Read | `kev` is true when |
|---|---|
| Compact row, `ctem_signal.triaged` | the evidence flags it, or the gate's decision says `exploited_in_wild` (known from OpenCTI or OpenCRQ) |
| `ctem_signal.recorded` | the evidence flags it: what the source delivered, so "New KEV or EPSS jump" does not start on every sighting of a CVE long known exploited |

`false` means that nothing read here says yes. It is never the answer of a check.

**Visibility.** Both events are viewer-checked (`VIEWER_CHECKED_EVENTS`), the
case events' delivery check: a subscription hears one only when the user its
run executes as reads the signal (`signals.user_reads_signal`: an
administrator or a member of a group with a CTEM right, read at delivery
time, #2441). A delivery dropped because the run-as person lost the right is
counted (`xtmone_platform_event_object_dropped_total`, label `reason`) and
logged.

**The trigger.** The assignment form shows a "CTEM signal" tile next to
"Platform event" (XTM One mode). It saves a `platform_event` trigger: `event`
is one of the two events or both, and `filter` holds an any-of list for each
of `trigger_path`, `lens`, `source_provider`, `subject_kind` and `verdict`
that is filled (empty: every signal). A stored `platform_event` trigger on the
signal events alone, with those filter keys only and no one-off watch,
deadline or scope, reopens on the tile (`frontend/src/lib/ctem-signal-trigger.ts`).
`create_assignment` and `update_assignment` set the same trigger with
`trigger_type="platform_event"`; no new trigger type.

**Bursts.** One run per signal, under the assignment's `max_concurrent_runs`
(the platform-event queue). Platform events have no batching today, so the
trigger offers no "batch every N minutes" setting.

## 6ter. Purge every signal (#2528)

When the scope threshold was set wrong and too many cases were opened, an
administrator starts over from the Signals page: a destructive icon button next
to **Sources**, administrators only. `app.services.ctem.scheduling.signal_purge` runs one
job at a time on the platform (Redis lock `ctem:signals:purge-job`), in a strict
order:

1. **Pause intake.** The flag `ctem:signals:intake-paused` (2 h TTL, so a lost
   pod never leaves intake off; the running job refreshes it and the job lock
   every third of the TTL, #2652, so a resync of any length keeps intake paused
   on every pod, the status `running` and a second purge out, while a job whose
   process died loses both within one TTL and reads interrupted) is read by `signal_record.record_signal`, which
   every source goes through: while it is set each one is refused with
   `SignalIntakePausedError` (a `SignalError`) and records nothing. The refusal is
   neutral and retryable (#2820): `Signal intake is busy; nothing was recorded.
   Retry in 60 seconds (code intake_busy).`, with `code` `intake_busy` and
   `retry_after` 60 on the exception; `POST /api/v1/ctem-signals` answers it 503
   with `Retry-After` and `{code, retry_after, message}`, and `record_ctem_signal(s)`
   return the same text, which never names the purge or the resync (an agent copies
   it into a case note). The pause covers step 2 only: it is lifted as soon as the
   delete step ends (#2820), so live intake runs during the resync, and a live
   delivery and the resync's replay of the same source object meet on the same
   recorder and dedupe key (one row, its sightings merged).
   A refused signal is kept (#2821, `app.services.ctem.signals.signal_refused`): normalized,
   in the Redis hash `ctem:signals:refused`, one field per organization, recorder and
   dedupe key (the latest sighting wins), at most 5,000 and 7 days. The refusal then
   reads `the signal is kept and recorded automatically once intake reopens ... do not
   retry it`, the exception carries `kept` true, the API's 503 detail `kept`, and
   `record_ctem_signal(s)` answer `kept` instead of `Refused`. Right after the delete
   step lifts the pause (and at the end of a job that failed before), the job replays
   them through `record_signal` and the scope gate, so each case opens or joins as
   for a live delivery, its counts on the `resume` step (`replayed`, `dropped`, and
   `left` when some stay kept); the CTEM background passes replay too (first pass), so
   a pause a lost pod left to its TTL is drained. A replay drops a kept signal only on a
   deterministic refusal (a `SignalError` other than the pause, or a malformed kept
   entry); any other failure (database, lock timeout, scope gate, publish) keeps it,
   counted `left`, for the next replay within the 7 days (#2849). A store that is full
   or unreachable falls back to the retryable refusal. No agent files a retry work item: none has a consumer.
   The replay never blocks the job (#2959): the status reads `step` `resume`, `resume` `running`
   the moment intake reopens; the manual snapshot (#2880) is replayed first; the refused replay
   writes `resume.counts.progress` (`{done, total}`, at most every 5 s), cuts a recording past
   30 s (`ENTRY_TIMEOUT_SECONDS`, counted `left`) and stops after 300 s
   (`REFUSED_REPLAY_BUDGET_SECONDS`), the rest kept for the background pass. An ended job
   holds no `pending` or `running` step: one it never reached reads `skipped`.
   The scheduled recheck and case sweep, the paced opening, the attack surface,
   evidence health and inventory passes and the retention pass skip their tick for
   the whole job (`intake_pause.job_running`: a job of this process, the
   pause or the job lock), their cadence slot left for after the purge.
2. **Purge.** The cases a signal opened or joined (a signal names it, a
   `signal` member, or a `created ... signal` or `signal` event) go 200 at a time
   through `case_delete.delete_cases`: members, history, open work items,
   armed timers, coverage, one tombstone audit row per case. Their signals are
   never handed back to the scope gate: every signal is deleted next, 1,000 per
   transaction. Then the raised state outside `ctem_signals`: the attack surface
   pass's `ctem_surface_observations.signalled` keys, each undone so the next pass
   finds its difference again (a raised port leaves the host's baseline ports, a
   raised new host keeps its row with the `rearm:new_host` mark, so the next pass
   that sees it raises it once without the provider-date check, then drops the
   mark; a deleted row was withheld `known_to_provider` and never raised again).
   A raised port of path 5 or 7 also leaves a `rearm:<signal key>` mark.
   No other source keeps raised state outside the signal row.
3. **Resync**, only when the administrator ticked it (unchecked by default),
   `app.services.ctem.scheduling.signal_resync`, beside live intake (the pause is already
   lifted; `RESYNC_BYPASS` stays set for this step). It opens with `reraise_held` (#2634): every `rearm:` mark of the
   baseline is raised again at once, dated now, from what the last committed pass
   held (a new host still undeclared on path 7, a held port on path 5 or 7), and
   the mark is replaced by the signal key, so the next pass dedupes on it; every
   undeclared, in-scope baseline host the latest pass saw that holds no new-host key
   is raised as a drift too (#2969, `baseline_findings`); the
   pass itself runs only after every route and diffs against the pre-purge pass.
   Its live progress is `steps.resync.counts.progress` (#2652): `read` entities
   over every route (a resume starts from what its finished routes read, #3157),
   `read_this_run`, `rate_per_minute` and `elapsed_seconds` of this run,
   `routes_done` of `routes_total` and `eta_seconds`, an estimate from the routes
   this run finished (null before the first ends), written at most every 5 s
   while entities are read.
   While the routes replay, the paths list gives the outside paths the reason
   `resync_queued` (`quiet_reason`, `attack_surface.quiet_reasons`);
   after it, an outside path with no signal in 30 days names why (first pass
   baseline, no undeclared host, new hosts withheld, re-armed hosts waiting, or
   an owned scope the provider read `empty`). The reason is data, never a
   sentence: `{code, at, count, scopes, empty_scopes}`; the signal sources panel
   words each code through `t_i18n` (`quiet-reason.ts`) and renders `at` with
   the locale date format. The routes follow, each route with its own read window and its own cap
   (`MAX_PER_ROUTE`), so no type starves another. The sources (world, PIR, path 11, the
   declared ones below, OpenAEV findings) are read at the same time and each route's entities are gated
   concurrently (#3139), every route of the resync sharing one bound,
   `CTEM_SIGNAL_RESYNC_CONCURRENCY` (default 12, clamped to 1..20; each gate holds one web
   pool connection); two deliveries of one subject (its type route and its PIR route) never
   gate together, so dedupe and case joining stay as for two live deliveries in a row. A
   route still reports the moment it ends, and a cut job cancels the entities in flight. Each
   entity records in a session of its own, so the resync (a resumed one included) runs inside
   `scope_gate_store.shared_reads()`: the organization's software profile, its link index
   and the OpenCRQ reads are built once for the whole resync (fresh for `READ_CACHE_SECONDS`),
   never once per entity, which kept a resync near 13 entities a minute whatever the bound
   (#3139 reopen). A signal's own CVE software read stays in its session, and so does a failed
   shared read (a link index not loaded, an OpenCRQ read not connected): one transient error never
   decides every entity of the resync (#3139 review). The routes and their default
   windows come from `all_windows`; the dialog sends the chosen ones as
   `resync_windows`, validated by `validate_windows` (1 to 365 days; an
   inside-state route also takes null, no age limit; a pass takes none). The
   dialog sends `resync_sources` `{route: {enabled, window, unit}}` instead,
   validated by `plan`: an unticked route is never queried and an unticked pass
   never runs (reported skipped, `not selected in the purge dialog`), a window is
   in `days` (default) or `hours` (1 hour to 365 days), and the job carries the
   windows in hours as `spans` and the unticked ones as `skip`; without
   `resync_sources` every route reads its days window, as before:
   - one route per OpenCTI type the live listener reads (paths 1, 2, 10;
     vulnerabilities 7 days by default, the others 30), from every enabled
     OpenCTI source as its run-as, each fed to `note_event` as an `update`
     delivery (same extractor, exclusions, internal-id dedupe and scope gate);
   - PIR matches: the entities flagged in each PIR, delivered as the PIR
     playbook delivers them (`xtm_source` and the PIR score), so the relevance
     floor is computed as live;
   - path 11: the reports naming a tracked organization's OpenCTI identity,
     through `note_tracked_organizations`;
   - inside state (paths 3, 10): the sources that declare a route (#6760).
     `signal_resync` names none: a provider declares its line in the
     dialog, its default window and the module that reads it with
     `register_signal_resync` (`integrations/signal_resync.py`) in its package,
     or, when nothing lists its signals (GitLab: its asset sync records them),
     the reason; the module (`providers/<key>/signal_resync.py`) holds
     `resync_signals` and `check_signals` (the preflight).
     `tests/test_ctem_signal_resync_declared_6760.py` proves it on an invented
     source. Shipped: the open Aikido issues and the open Dependabot
     alerts of each GitHub organization, read with the integrations visible to
     the administrator who started the purge and the credential agents use for
     them (`resolve_token_holder`: their own account on a `per_user`
     integration). A replay never reads wider than live intake (#3193,
     `read_targets`): the GitHub targets are the integration's managed
     webhooks (`extra_config.managed_webhooks`: an organization webhook reads
     `GET /orgs/{org}/dependabot/alerts`, a repository webhook
     `GET /repos/{owner}/{repo}/dependabot/alerts`), else the holder's recorded
     installations, else, only when it has neither, the organizations its token
     reaches (#3157, `token_organizations`: `GET /user/installations` account
     type `Organization`, else `GET /user/orgs`); the route row names its
     `scope` (`webhooks`, `installations` or `token`) and its `targets`. Every
     replayed alert reaches `note_event` with `replay=True`: the evidence carries
     `xtm_replay: true` (dropped by the next live sighting, `merge_evidence`), the
     source key stays `github:listener` for the exclusions, and the integration's
     last delivery time is not stamped. A route error names the
     integration (the provider once when the name is the provider's) and "the
     purge starter's credential";
   - path 5 (#2641, #2643): the open findings of every enabled OpenAEV listener
     source (`openaev_findings`, declared by its package, no age limit by default), read through
     `POST /api/findings/search` with the purge starter's credential and fed
     to `note_event` as the provisioned `finding_created` trigger delivers them
     (`finding_delivery`: same `_openaev_event` shape, keyed on the finding id, so
     a second resync adds nothing; #3208: it also carries `finding_type`,
     `finding_value` and `finding_assets`, which `providers/openaev/deliveries.signal` turns into the
     `hostnames` / `ips` / `urls` / `assets` evidence the scope gate resolves on;
     #4418: the signal's `subject_ref` is the asset the finding is on
     (`finding_subject`: a named asset of its location, else the host, IP or URL
     its value names, else its asset), never `openaev finding <id>`; a finding
     that names no asset keeps that reference, which the case loop keys as
     `<kind>:finding/<id>` and the case views never list as an affected asset;
     `decision_assets` never lists `openaev finding <id>`
     (nor any other OpenAEV reference, #6699: `object_references.object_reference`)
     from a decision stored before,
     and a live `finding_created` delivery gets the same fields from one
     `GET /api/findings/{id}` read with the owner's credential,
     `openaev_events.stamp_finding_facts`; a CVE value is named once in the
     label; `finding_value` is carried and stored for a host, IP or URL type only:
     a `credentials` value is the secret, never stored nor named in the label; #3509:
     a live `asset_created` delivery (path 7) gets the asset's `asset_name`, `asset_hostname`,
     `asset_mac_addresses` and `asset_external_reference` from one `GET /api/endpoints/{id}`
     read (else `/api/assets/{id}`), `openaev_events.stamp_asset_facts`, which
     `providers/openaev/deliveries.signal` carries as `assets` / `hostnames` / `macs` / `external_references`
     evidence, never the IPs); skipped with its reason when that source is
     off on path 5, a refused read is one error line naming the integration and
     "the purge starter's credential" (#3157) and the other routes go on; like
     the GitHub and Aikido routes it reads as the administrator who started the
     purge (`openaev_connection`, the holder agents use for them), never as the
     integration's owner: on a platform-managed integration the owner may be the
     local bootstrap account, which has no OpenAEV user (#3196). A refused token
     says OpenAEV did not accept the purge starter; nothing is to re-authorize;
   - the attack surface (5, 6, 7) and evidence health (9, 12) passes, once each,
     their outcome reported (recorded, off in the profile, skipped and why, the
     error, or nothing to raise).
   GitLab findings (the GitLab asset sync) and OpenAEV simulation results and
   score degradations (transitions of a simulation run: run a simulation to raise
   them again) are reported with that reason. The step's counts carry `windows`,
   `routes` (per route: window, read, recorded, capped, errors, skipped) and `by_path`
   (signals and cases per trigger path).
4. **Resume intake**, always, also after a failure (a no-op when step 2 already
   lifted the pause), which the job status and the audit row report. A step still
   `running` at the end (the job was cancelled under it) is closed `failed` with
   the job and named in `error` (#2857): a job never reads `done` beside a
   running step.

**Module artifacts (#2857).** `module_artifacts` is `keep` (default: nothing
changes in the modules) or `remove`. With `remove`, step 2 reads, before it
deletes each case, the module objects the case recorded on its history
(`case_artifacts.artifacts_of`): the OpenCTI threat package (the Grouping,
its security coverage and, while drafted, its draft) and every OpenAEV scenario
of the validation. Nothing is searched by name. Once the cases and signals are
gone, `case_artifacts.remove_artifacts` deletes each with the
administrator's own access (drafts first: what lived only in a deleted draft goes
with it), and keeps, naming why: an object created before the case (a package
reused, a scenario adopted), one whose `updated_at` is past the case's newest
history event plus `EDIT_GRACE` (10 min; a person changed it; not applied to the
security coverage, which the case delete's own `retire_coverage` writes just
before), one whose times
cannot be read, a draft no longer open, a recurring scenario, and everything of a
module the administrator has no access to. The `purge` step's counts carry
`artifacts_removed` and `artifacts_kept` per module and `artifacts` (each
`{case_id, module, type, id, action}`, at most 200).

**Manual signals (#2880).** No resync route reads a manual signal again: one
recorded through the API or a tool (`recorded_via` `api` or `tool`) under the
provider `manual`. A signal an agent recorded under another provider (an
integration it read) is not manual and goes with the purge. With
`keep_manual` true (default), step 2 first keeps each of them as recorded
(recorder, agent and run, provider, subject, evidence, dedupe key) in the Redis hash
`signal_refused.MANUAL_KEY`; a snapshot that cannot keep every one fails
the job before any delete. Once intake reopens the job records them again
through `record_signal`, as the recorder did, so the scope gate opens or joins
their case as for a live record; the replayed signal names nothing of the
purge. `purge.counts.manual_kept`, then `manual_replayed`,
`manual_not_replayed` and `manual_left` on the resume step as soon as they are
replayed, before the refused signals (#2959), and again on the resync step when
the job resyncs; what is left the background pass replays. With
`keep_manual` false they are dropped and `purge.counts.manual_dropped` says
how many.

**Cases made by hand (#3114).** With `keep_manual` true, a case a person or an
agent made by hand (`create_ctem_case`, a split: a `created` event to `manual`)
is never purged: it keeps its id, ticket, validations, owner, due date, SLA and
history. Before the delete, every signal it holds (a `signal` member, whatever its
provider) is pointed at that case and left in place, so the delete of the
automatic case it was split from never releases it, and a resync or a live
delivery of the same object meets the same row (same recorder and dedupe key)
instead of opening a new case. Those signals are neither deleted nor snapshotted:
`manual_kept` and `manual_replayed` count only the manual signals of other cases.
`purge.counts.manual_cases_kept` and `manual_case_signals_kept` say how many,
`purge.kept_case_ids` lists the kept cases (at most 500); the live counts
(`GET /ctem-signals/purge`) leave them out. With `keep_manual` false these cases
are deleted and tombstoned like the others. `purge.removed_case_ids` lists the deleted case ids by trigger path
(at most 500 per path; `counts.cases` is the total). Every deleted case keeps
its tombstone (`case_delete.deleted_case_answer`, its title and path
included), answered by id or by an 8+ character prefix on every case tool.
`merge_cases` with `audit_user` writes one `audit_logs` row (`action` `merge`)
per merged-away case (the API route and the `merge_ctem_cases` tool pass it).

Sources, trigger paths, webhook sources, exclusions and the case-opening switch
are never touched. One `audit_logs` row (`entity_type` `signal_purge`)
holds the actor, the resync choice and the counts per step.

`GET /api/v1/ctem-signals/purge` (administrators): the live counts
(`{signals, cases}`), `artifact_counts` (the objects a `remove` purge would
consider per module, before the module checks; null when unreadable), the
confirmation word, the resync routes with their
default windows (`resync_routes`, each with `selectable`; `resync_max_days`,
`resync_units`) and the running or last job. Its `Server-Timing` header names
the time of each read (`job`, `counts`, `artifacts`; #3164); the signal count
leaves out the signals of hand-made cases through uncorrelated `IN` subqueries,
read once, never a correlated `EXISTS` per signal.
`POST /api/v1/ctem-signals/purge` `{confirm, resync, resync_windows?, resync_sources?, module_artifacts?, keep_manual?}`
(administrators): 422 without the word `PURGE` or on a window it refuses, 409
while a job runs, else 202 with the job's first status (its `windows` filled
in with the defaults). A non-administrator gets 403 on both.

A job whose process restarts mid-job never writes its end. The job lock and the
intake pause hold the owning process's token, and that process keeps a liveness
key `ctem:signals:purge-alive` (90 s TTL, refreshed every 30 s by the heartbeat,
#3129); a lock or pause whose owner's liveness key is gone belongs to a dead
process: it holds neither intake nor a second job, `_take_job` takes it over (a
new purge or a resume; one taker wins through the liveness key's `nx` write), and
the status reads interrupted within 90 s instead of the lock's 2 h. A lock valued
`1` (a pod of an older build) keeps the TTL rule. `read_status` reports such a
status (`running` with no live job lock) as interrupted (#2539):
`state` `failed`, `interrupted` true, a reason in `error`, the step it reached
failed and the counts reached kept. Its steps say what is true now:
`intake_paused` reads `PAUSE_KEY`; once the pause is gone, intake runs again, so
`resume` reads `done` and a `resync` that never started reads `skipped`; while
the pause is still there, `resume` stays `pending` and the dialog says intake is
still paused. The progress dialog stops polling and the purge button opens the
confirm dialog again.

**Resume a cut resync (#3058).** A job whose resync step was cut (a restart, a
rollout, a stray error) ends `failed` with the signals already deleted. Its
resync alone runs again, never the delete: `GET /purge` (and the
`get_ctem_signal_purge` tool) answers `resume` `{resumable, routes, why_not,
confirm_word}` (`signal_purge.resumable`): resumable is a `failed` job
that asked for a resync, whose `purge` step is `done`, whose `resync` step is
`failed` or `skipped`, with routes left; the routes are every `route_keys` entry
not in `steps.resync.counts.paths` (finished) nor in the job's `skip`
(unticked). A route that ended with an error and recorded nothing is not
finished (#3157): it is resumed, also from a job whose resync ended `done`, so a
source fixed after the job (a credential re-authorized) is replayed without a new
purge. Before the delete step a job with a resync writes `preflight`
`{at, routes: {<a declared route>: ok | the error}}`
(`signal_resync.preflight`, 30 s per route at most): the credential-bound
routes checked as they will read; it never refuses nor stops the purge. `POST /api/v1/ctem-signals/purge/resume-resync` `{job_id, confirm}`
(administrators; the tool `resume_ctem_signal_resync`, `always_ask`) checks the
word `RESYNC` (422), then `resume_resync`: 409 when a job runs, the id is not the
last job, or the job is not resumable; else it takes the job lock, puts the same
job back to `running` on its resync step and runs `signal_purge.run_resume`
in the background: the heartbeat as in the job, intake live (#2820), the
finished routes passed as `skip` and their counts kept, the held signals raised
again only when the cut run had not, the refused signals replayed at the end,
one `audit_logs` row with action `resync_resumed`. The reason the run before
stopped stays readable in `resumes` (`error`, `cancelled` for a restart,
`interrupted`, `not_reached`, the routes run). A resume cut again ends `failed`
with the union of the finished routes in `counts.paths`, so it resumes again on
what is left.

**Resync chosen routes, no purge (#3217).** After a fix to how a route's
deliveries are parsed or decided ships, the signals already recorded keep their
old evidence and decision until they are seen again. `POST
/api/v1/ctem-signals/resync` `{routes, sources?, confirm}` (administrators; the
tool `resume_ctem_signal_resync` with `routes` instead of `job_id`,
`always_ask`) replays those routes now and deletes nothing: the word `RESYNC`
(422), `routes` one or more `ROUTE_KEYS` entries (422 on an unknown one),
`sources` `{route: {window, unit}}` for a chosen route only, as the purge dialog
(`signal_purge.routes_plan`: every other route and pass is in `skip`).
`start_routes_resync` takes the job lock (409 `BUSY_DETAIL` while a purge or a
resync runs, and a purge is refused while it runs) and runs `run_routes_resync`
in the background as a job with `kind` `resync` and `routes`, read by `GET
/purge` as any job: steps `pause` and `purge` `skipped`, no held signal raised
again, intake live, the heartbeat as in a purge, the refused signals replayed
at the end. Each replayed entity is a sighting of its known signal (same dedupe
key, no new row): evidence merged, label refreshed, and a `to_validate` or
`watchlist` row decided again by the gate (`RE_DECIDED_ON_SIGHTING`), so a
`subject_unresolved` finding whose host the inventory now holds turns
`in_scope`. `steps.resync.counts` adds `before`, `after` and `moved`: the
signals by `state/reason_code` before and after the replay, and their change.
One `audit_logs` row with action `resync_routes` (actor, routes, counts). Such a
job is never resumable (it deleted nothing): run the resync again.

**A lock left by an older build (#3140).** A job lock or pause valued `1` was
written by a build before #3129: it has no liveness key. It is read live only
while the job status keeps being written: `status_age_seconds` reads the age of
`STATUS_KEY` off its TTL (every write resets it), and a status older than
`LEGACY_STALE_SECONDS` (the liveness TTL, 90 s) makes the lock dead, so a job
whose pod a rollout stopped reads `failed` + `interrupted` and resumable within
minutes instead of the lock's 2 h, while a live job of the older build (its
progress written every few seconds) stays `running`. `POST
/api/v1/ctem-signals/purge/clear-lock` `{confirm}` (administrators, word
`UNLOCK`, 422 without it) runs `clear_dead_lock`: 409 while this process runs a
job, a liveness key exists, or a legacy lock still sees its status move; else it
deletes the job lock and the pause, writes the interrupted status back, writes
one `audit_logs` row with action `purge_lock_cleared` and answers `{lock, pause,
job, resume}`.

## 6quater. Retention of discarded and watchlist signals (#2581, #2726, #4282)

Without it a signal is only deleted by the purge (section 6ter) or with its
organization. `services/ctem/scheduling/signal_retention.py` deletes the signals nobody will
act on, in the hourly retention pass of the autonomous tick
(`autonomous._run_retention_pass`, next to the file, coordination and run
retentions):

| State | Deleted when | Window key (Settings > Observability) | Default |
|---|---|---|---|
| `discarded` by the scope gate | not seen (`last_seen_at`) for the window | `coordination_retention.ctem_signal_discarded_days` | `CTEM_SIGNAL_DISCARDED_RETENTION_DAYS`, 30 |
| `watchlist` | not seen for the window | `coordination_retention.ctem_signal_watchlist_days` | `CTEM_SIGNAL_WATCHLIST_RETENTION_DAYS`, 90 |
| `to_validate` (parked, #4282) | never: parked signals are the archive, no event lost | `ctem_signal_unmatched_days` is kept as a setting and read by nothing | n/a |

- **0 turns a rule off.** The windows are keys of
  `platform_settings.coordination_retention` (`services/coordination_retention.py`),
  saved through `PUT /api/v1/settings/observability` (`CoordinationRetention`,
  optional: a body without them keeps the stored windows), and fall back to the
  environment defaults.
- **Never deleted:** a signal a person dismissed or the platform set aside
  (`dismissal_codes.HELD_CODES`: deleting it would bring it back at its next sighting);
  a signal in a case (it names one in `case_id`, or a case holds it as a
  `signal` member, `ctem_case_issues`); any other state.
- **A later sighting** of a deleted signal records it again as a first
  sighting: the scope gate decides it anew and `accepted_presence.recorded` is raised.
- **Watchlist re-decided on every sighting:** a new sighting of a watchlist
  signal runs the scope gate again (`ctem-scope-gate.md` section 1), so it
  rarely reaches its window while it keeps being seen.
- **A weakness on an unknown host is kept (#7317):** a `finding_unlinked`,
  `finding_orphan` or `finding_unread` signal whose type is a weakness, or was
  never read, is not deleted by the watchlist window: it was parked, so never
  deleted, before it was watched. An address or a note ages out. A vulnerability
  watched `no_product_named` (#7333) is kept the same way.
- **Parked signals kept and re-decided whatever their age (#4282, replaces
  #2726):** the sweep never deletes a `to_validate` signal
  (`signal_retention.NEVER_DELETED`; `expired_rules` refuses the state), and
  every profile change decides all of them again
  (`parked_recheck.recheck_parked`, `seen_within_days=0`).
  `GET /api/v1/ctem-signals/{id}` answers `unmatched_retention_days: 0` on a
  parked signal, so the loop trace reads its inventory sentence.
- **Batches:** `SIGNAL_RETENTION_BATCH` (1,000) per transaction, oldest
  sighting first; the DELETE re-applies every rule, so a signal seen again or
  joined to a case meanwhile stays. A pass deletes at most
  `MAX_BATCHES_PER_PASS` batches per state; one that reached it sets the
  `RETENTION_DRAIN` backlog and the next ticks drain the rest.
- **Skipped during a purge:** `purge_running()` reads the purge job's guards
  (a job of this process, the intake pause `PAUSE_KEY`, the job lock
  `JOB_LOCK_KEY`); a Redis error never stops retention for good.
- **Audit:** one platform audit row per pass that deleted anything
  (`system:signal_retention`, action `retention_purge`, entity type
  `ctem_signal`), with `details.deleted` per state (`discarded`, `watchlist`,
  `to_validate`) and `details.retention_days`.

## 7. Tests

`tests/test_ctem_signal_retention.py` and
`tests/test_ctem_signal_retention_postgres.py` (section 6quater: each rule on
PostgreSQL, a 0 window, the batches, the audit row, the purge guard, the
bounded unmatched re-decision, a deleted unmatched signal seen again),
`tests/test_ctem_signals.py` (input rules, listener table, API and tools:
one signal per path through each, idempotence, filters, recorder scope,
Copilot mode), `tests/test_ctem_signals_postgres.py` (the upsert, a new
sighting keeps the next steps' writes, organization isolation, filters, the
check constraints), `tests/test_ctem_signal_events.py` (section 6bis: first
sighting raises `recorded`, re-sighting nothing, a verdict change `triaged`,
a non-admin subscriber does not hear an admin-only signal, filters match),
`tests/test_ctem_platform_sources.py` (section 4bis: off by default, enable
with a run-as provisions, refusals with their reason, disable deprovisions,
an assignment off never stops a source, adoption new before old, status reads
Connected only when provisioned), `tests/test_ctem_f2_vuln_prioritization.py`
(the F2 assignments on `accepted_presence.recorded` and their routing facts),
`tests/test_ctem_signal_purge.py` and `tests/test_ctem_signal_purge_postgres.py`
(section 6ter: the admin gate, the paused intake refuses every source, the job
order, intake resumed after a forced failure, the cascade with no orphan, a large
set in batches, the attack surface pass raising again after a purge).
