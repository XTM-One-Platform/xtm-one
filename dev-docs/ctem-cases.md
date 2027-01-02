# CTEM Cases: open exposures grouped by shared remediation

Issue #11545 (work item dev:ctem-cases, proposal C of the exposure
prioritization program). Read on main `9ee057f3`. This document is slice S0:
the design the UX Director reviews before any code. Proposal A (the
prioritization funnel, Prioritization stage) and proposal B (#11543, assets,
exposure and prioritization policy in the organization profile) are built in
parallel; this design consumes their fields and never invents them.

## Principle: the agent judges, the platform guards (#6474)

The platform enforces safety, truth and data integrity. A judgment (what to recommend, which
route first, how to phrase it) belongs to the agent, the organization's recorded decisions and
the person. What the platform knows goes to the agent as a warning in the tool answer: it
neither refuses the write nor changes the answer. Before adding a rule, ask: could an operator
decision or a learned lesson carry this? Then no code.

## 1. Why

The Remediation stage (`/ctem/remediation`, labelled "Mobilization" in the
cyber vertical, `verticals.py`) shows facts (case closure, playbooks,
blocked simulations) and an AI assessment. Nothing turns the open exposures
into units of work: a team that patches one product version closes dozens of
findings at once, but the page counts findings, not fixes. Act now ranks what
to do first; no object follows a fix to closure with an owner, a due date and
a state.

Reference behaviour (exposure-management products, 2026): 17,000 open issues
sharing the same fix become 479 cases with four states (needs attention, in
progress, resolved, accepted risk).

## 2. Principles

1. **One case = one fix.** A case groups every open issue that one remediation
   closes. Two fixed versions of the same product are two cases.
2. **Nothing invented.** A case exists only when a source issue exists and the
   remediation key is read from the data (section 4). An issue whose fix is not
   known is never forced into a case: it is counted in "No known fix" on the
   list, with a link to the issue in its product.
3. **The user's work is never lost.** Recompute adds and removes member issues;
   state, owner, due date, notes, manual merges and splits and history stay.
4. **Every number traceable.** Each case lists its member issues with source
   (OpenCTI, OpenAEV), the id and a link to the object in its product.
5. **Additive.** Act now, Recommended actions and Done for you keep their
   behaviour; a case links to them and they link to cases, nothing is replaced.
   Existing widgets, saved layouts and agent tool contracts are unchanged.
6. No new drawer (Sam, 7 Nov 2026): a case opens a page with its own URL; bulk
   actions and the accepted-risk form are centred dialogs.
7. XTM One mode only. Light and dark, en / fr / es / ja, 1080 to 1728 wide,
   text >= 12 px, controls 36 px, keyboard reachable, exact counts (no "99+").
8. **Shared cases, per-viewer content: the source products are the only judge
   (#11613).** Cases (the fix and the workflow: state, owner, due date,
   history) are shared by the organization; their content is not. The
   database stores ids and workflow only: no name, CVE, score, KEV, asset,
   primary asset, priority or count. Every read renders the case for the viewer
   from the viewer's OWN source read (their JWT, the same reads recompute
   makes; `services/ctem/reporting/cases_view.py`), cached per user and vertical for
   5 minutes. XTM One mirrors no group, role, marking, organization or scope.
   Reaching cases at all needs a CTEM right (#2441, #5157, `services/ctem/core/access.py`):
   an administrator, or a member of a group carrying a role with
   `ctem.cases.view` (read) or `ctem.cases.decide` (read and change); anyone
   else gets 403 and no CTEM menu, tool or trigger. The built-in `Default`
   role carries both views and never decide (#5243): the built-in "All users"
   group (seed key `default_members`, Auto join on, every account, joined at
   creation) carries it, and so does the platform default; its role counts as
   a fallback only, so a narrower role given through another group is never
   widened. The built-in "CTEM Viewers" group (role "CTEM Viewer", Auto join
   on, #2478) also holds every account and is now redundant with "All users"
   (kept as is; its retirement is a later decision), "CTEM Operators" (role
   "CTEM Operator") starts empty and is where decide lives. A case gate waits for the
   groups carrying `ctem.cases.decide` that have an active member
   (`access.gate_recipient`); with none, the
   routing of the person the run acts for, never every administrator.
   - The reminder of a case (timer key `ctem-loop-reminder:CASE_ID`) is part of
     the case: arming, moving or cancelling it asks what a case update asks
     (`reporting/case_reminder.py`): `access.refusal`, then the case as the
     person sees it, a demo copy for administrators alone. The case row stays
     locked from that read to the write of the timer, as in a case update. Both
     are read for the person the turn or run acts for, so every agent, fleet and
     assignment follows one rule, built-in or custom.
   - A case with no issue the viewer sees is absent from their list and their
     counts (a count is data) and answers 404 (`No case` for a tool).
   - A member issue the viewer cannot see is a row `{"restricted": true}`,
     nothing else: no id, source, name, score, asset or link (OpenCTI's
     "Restricted" pattern). The member count shows the total and the
     restricted count; priority, scores, assets and primary assets are
     computed on the visible issues only and may differ from one viewer to
     the next. A history line about an issue they cannot see shows
     "Restricted".
   - A product that does not answer: the viewer sees the cases they were
     shown before (ids kept 7 days, ids only) with their details marked
     unavailable, never empty and never someone else's.
   - An owner must see at least one issue of the case, checked with the
     owner's own read; an issue the actor cannot see cannot be split out.
   Audit of every CTEM surface: `ctem-data-segregation-audit.md`.

## 3. Information architecture

```
/ctem/remediation            Mobilization stage page
  └─ Cases board (signature viz, top of the page, above the AI assessment)
       needs attention -> in progress -> resolved | accepted risk
       each column: count, ageing bands, owners; "View all cases"
/ctem/cases                  Cases list (filters, bulk actions, export CSV)
/ctem/cases/:id              Case page (fix, issues, assets, history)
Command center               widget "cases" (counts by state, overdue, expiring)
/ctem/prioritization         funnel last layer "Cases" (proposal A) -> /ctem/cases
```

The board is the Mobilization entry of the per-stage signature viz system
(dev:ctem-stage-viz): one viz per stage, its own shape, the same tokens,
legends, tooltips (source and period) and click-through rule. The command
center widget is not the board in small: it answers "how many fixes are stuck"
in one line (section 7.3).

## 4. Grouping rule

### 4.1 Source issues (open only)

| Source | What counts as an open issue | Read |
|---|---|---|
| OpenCTI | A Vulnerability related by `has` to a Software observable matching the organization tech stack (the match already used by the tailored KEV, `metrics_collector._stack_matches`, read through `StackMatcher`, which indexes the stack once by CPE and product name so a read is linear in its nodes, #4153: CPE equal, else the product name when nothing known on both sides contradicts it (`product_identity.conflict`: vendors, a side's vendor being its `vendor` or else the vendor its CPE names, #1693; two CPEs naming another vendor:product; a stack entry with a language-package purl against an OpenCTI Software that is another package, an OS or hardware CPE, or an application CPE not of that ecosystem; an OS-only product against software whose assets all report another OS family; a field unknown on either side never rejects, so a name-only entry still matches by name, #2036; the case's running versions leave out a language package row (`pkg:maven`, `pkg:pypi`, ...) of a repository unless the vulnerable OpenCTI Software is itself a language package, signal `evidence.case_fix.language_package`, #2223, or a signal of the case is a repository dependency finding, trigger path `code_flaw` or a language ecosystem `evidence.purl`, #3244, whose `installed_version` is also the version match's running version when no asset reports the package; a package case counts only the rows of its own ecosystem, the purl type of a signal's `evidence.purl` or its Dependabot `evidence.ecosystem`, so an npm `tar` case never counts the Rust crate `tar`, and only the repositories its signals name, the other assets running the package served apart as `same_product_elsewhere` and never in the totals the gate quotes, `package_case_scope`, #3891); a CVE OpenCTI links to several stack products is one issue, so one case, per product), and passing the prioritization policy of #11543 when one is set | GraphQL, per-user credentials (as the posture) |
| OpenAEV | A finding of type `cve` on an asset or asset group, not older than the validation window | `/api/findings/search`, per-user credentials |

Without a tech stack in the profile, OpenCTI contributes nothing (no case from
the whole vulnerability base: that would be a pass-through); the list says
"Add your tech stack in Settings > Organization to build cases from OpenCTI".

**One case issue per CVE x asset (#6301).** A case member's identity is its source, the CVEs it
names and the inventory assets its decision matched (`advisory_members.member_identity`). A
signal joining a case whose open member already has that identity folds into the member as a
sighting (evidence merged, `seen_count` summed, `last_seen_at` widened, the signal linked with
`decision.folded_into_member`): no new issue row, no new "A signal joined the case" history row. A
signal naming a GHSA id and no CVE compares by its advisory instead (#6580, `advisory_identity`): source,
GHSA ids, package, installed version, repository, file and the source's own entry id (`evidence.source_entry`:
Aikido keeps one entry per scanned branch, under one repository name). An entry that differs or is not known
folds nothing, so two branches stay two members. Any other signal naming no CVE joins as its own member.
A member closes at source only once its own signal and every signal folded into it closed there
(`decision.closed_at_source`, `open_at_source`); until then a case note says how many are still open. A signal
closed before that mark existed carries no key at all: its exposure finding, `fixed` with none of its rows open,
counts as its close. A reopening writes a null, so a reopened signal never reads as one of those.

**A finding a sync lists again (#6632).** A source close is undone when its source lists the finding again:
`source_reopen.reopen_listed` runs after the routing of every read `record_findings` takes, from all the keys the
read lists (a read continued from a cut one included) and the ones it holds (`exposure-findings.md`, a silent
device). Only a member whose newest close event is a source close (`closed at source`, by the system) reopens; one a
person, an asset retirement, a rescope or another module closed stays closed. A case the source close resolved
reopens with it (`reopen_signal_members`), or goes back under the accepted risk that ended with it (#6841); an
accepted risk or a case a person resolved keeps its state.

A finding closed on proof is not reopened by a later silence of its device (#7453, `exposure-findings.md`). The issues
an earlier build reopened that way are closed again once, by the upgrade step `silent_reopening_undo`: the newest
reopening carries that reason, a source close came before it, and a passing check of the device, or its sensor data in
the inventory, is dated after the last listing. A check-in proves nothing, and with no date the issue stays open. The
case follows only when no issue is left open and no person acted since; its cards end with it, nobody is notified.


**A signal's device id wins over its name (#6688).** `case_signal_devices` is the one rule: the device id of a
signal is the head of an EDR finding's `source_external_id` when `evidence.assets` lists it, else
`evidence.device_id`, and its device is the one inventory asset whose source record carries that id, even when the
name matches exactly one other asset. `member_identity` compares that asset, never the raw id: two records of one
computer are one issue, two computers of one name are two. An id the inventory does not hold is compared as it is
and its ambiguous name is never settled. When the inventory cannot be read, the page falls back to the names and the
close pass closes nothing. The assets of a case that share a name are listed as `name (first 8 of the asset id)`;
an issue carries `asset_ids` (name to asset) and each row of the asset table a unique `key`. In the table, a finding
that has an asset never joins, by its name, the row of another asset nor an ambiguous one. The open cases of an
asset or of an asset group are found the same way (`about_assets`): by `asset_ids`, by the name only where an issue
carries none. The `asset` filter takes a name, so it answers for every device of that name.

The same three filters also keep a case one of whose recorded checks names the asset (#7472), since `get_ctem_case`
lists the assets of its checks: a scan can prove a port open on servers no signal of the case names.
`case_check_evidence.reading_on` reads every entry of `validations` (never `attached_assets`, which stops at 50), by
inventory id when the check holds one, else by name. Only a case the viewer sees an issue of is kept, so the answer
reveals no other one. Its row carries `listed_by_check` (`why`, `asset`, `asset_id`, `result`, `at`), absent when an
issue names the asset, with the newest result that settles the asset (`check_of`): a passed check is listed too and
says `passed`; `pending` and `inconclusive` prove nothing. This read changes no device
count of the case: which devices its checks put on it is another rule (#7484, "The devices a check proved exposed").
A server that rule puts on the case is in `asset_count` and still carries `listed_by_check`, since no issue names it.

A finding of an inventory pass (provider `xtm_one`) has no device id: it names the record it was raised on
(`evidence.record_id`, then `evidence.source` with `evidence.external_id` when that record was deleted and synced
again). `record_ref` makes it the device id of the signal, so the same rule applies (#6854): the finding is about the
asset that record is on today, listed once with every name the finding gives it, and two findings on two assets of one
name are two devices. A record on no asset leaves an ambiguous name as it is.

**A former name keeps the computer it leads to (#6773).** A name that leads to one asset only and is not the name the
asset shows decides that asset, as a device id does: the issue carries its `asset_ids`, so the row is never looked up
again by a name another asset shows too. Two such computers of one name are two rows, whatever the order of the
issues. The close pass and the ticket name them the same way (`signal_names(former=True)`). A shared name with no
other clue stays ambiguous.


### 4.2 Remediation key

The key is computed per issue, first rule that answers wins:

| # | Rule | Key | Case title |
|---|---|---|---|
| R1 | The vulnerability has a Course of Action related by `remediates` or `mitigates` | `coa:<course-of-action standard id>` | the course of action name |
| R2 | The matched Software observable carries a version and the vulnerability states a fixed version for that product (CPE range end, `versionEndExcluding`, read from the vulnerability's external data when OpenCTI has it) | `upgrade:<vendor>/<product>@<fixed version>` | "Upgrade <vendor product> to <fixed version>" |
| R3 | An OpenAEV CVE finding whose CVE is an OpenCTI vulnerability keyed by R1 or R2 | the same key | joins that case |
| R4 | Nothing above | none | counted in "No known fix" |

Not verified yet (checked live in S1 before any grouping code): OpenCTI's
Vulnerability schema has no fixed-version attribute (`vulnerability.ts` on
master: CVSS, EPSS, KEV, SSVC, CWE, first seen active); R2 depends on the
connector data reaching OpenCTI (external references, CPE ranges in the
description, or a Software `version` with a `has` relation). If S1 finds no
reliable fixed version, R2 falls back to `upgrade:<vendor>/<product>@latest`
("Upgrade <vendor product> to a fixed version") and the case page says the
target version is not known.

Keys are normalized (lower case, trimmed, vendor folded to the stack entry).
The same vulnerability on two products yields two memberships, one per key.
A configuration change is R1 only (a course of action); it is never guessed.

### 4.2bis Fixed version and declared version (CTEM-11, #894, #946)

Affected and fixed versions are knowledge: they live in OpenCTI, XTM One
reads them (#946, which removed the range engine and the VulnCheck NVD 2.0
read of #895 and #932). The reader (`cases_source._read_opencti`) reads,
with the acting user's own OpenCTI credentials and nothing else:

- the stack's Software observables with their `version`
  (`_OCTI_STACK_SOFTWARE`);
- `Software has Vulnerability` from those nodes (`_OCTI_STACK_VULNS`);
- `Course-Of-Action remediates|mitigates Vulnerability` (`_OCTI_REMEDIATIONS`);
- `Software remediates Vulnerability` (`_OCTI_SOFTWARE_REMEDIATES`), the
  relation OpenCTI models between a Software version and the vulnerability
  it fixes.

`opencti_issues` then fills, per (vulnerability, stack product):

1. the fixed version: the smallest version of a Software of that product
   that `remediates` the vulnerability, above the declared version
   (`fixed_version.smallest_fix_above`);
2. else the version a course of action names when it is a plain upgrade
   ("Upgrade to 9.0.98", `version_from_course_of_action`): the case stays
   R1, its `fixed_version` is the named version;
3. else nothing: the member says "fixed version unknown" and the key stays
   `@latest`.

A tech stack entry takes an optional `version` (the version the organization
runs). The declared version is the Software node of that product whose
`version` equals it (`1.2` equals `1.2.0`) or whose CPE equals the entry's.
With it:

- a vulnerability that node has no `has` to is "not affected: version <v>
  has no 'has' relation to <CVE> in OpenCTI": it opens no case, is counted
  `not_affected` and listed in the recompute answer (`not_affected_issues`,
  at most 50), and an existing member that turns not affected is closed with
  that reason as evidence;
- when OpenCTI holds no Software of the declared version, nothing is marked
  not affected and every member says "version not known to OpenCTI: <v>";
  the case is kept with its members, priority and SLA (a KEV or CVSS >= 9
  member still sets P1) and is marked (#2004, #6705): the case row answers
  `version_unverified` true, `version_unverified_reason` (the agents' sentence),
  `version_unverified_code` (`not_known`: the versions OpenCTI does not know;
  `not_reported`: no running version was read) and `version_missing` (see "Which
  running version is missing" below), shown as one neutral chip, "Version not
  known" or "Version not read", its tooltip naming the versions or the devices,
  on the Cases list and the case page while the case is open (never on a
  closed case: mitigated and watching, resolved, accepted risk, #2731, while
  the API flag stays the fact about the version); the marker clears on the
  next read once OpenCTI places every running version. Only a case whose work
  depends on a version carries it (`upgrade` and `patch`,
  `remediation_decision.checks_versions`). The list and the case reads clear
  "no running version reported" by one function, from the inventory and the
  source findings, each case's answers kept per case version for 5 minutes and
  shared by concurrent reads, read in a session of its own (at most 3 at
  once per worker) within a 1.5 s page budget; a row whose read failed or
  is still running stays marked with `version_inventory_unread`
  (`failed`, `pending`) and the list names it in `versions_unread`
  (`version_match.reconcile_rows_unverified`). Validating comes first through the
  existing gate card wording (`BLIND_ACTION`, "Verify the running version,
  then upgrade") and the existing validation record; nothing is discarded or
  derived from versions. A conclusive validation (`evidence_type` exposure or
  remediation, `conclusive` true) that passes `running_versions`
  (`[{asset, product, version}]`, at most 20, kept on the entry and named in
  its history event) clears "no running version reported" (#2980,
  `validated_versions.validated_versions`); the case read serves those rows
  under `running_versions.validated`, and as `running_versions.versions`
  (`source` validation) when the inventory knows no version, so the upgrade
  `version_match` is no longer blind on the running side. A version OpenCTI
  cannot place stays to validate (OpenCTI's live outcome is the newer fact),
  and the `note` is never parsed: a version-looking note with no
  `running_versions` gets `note_not_parsed` in the answer, which names
  `running_versions_recorded` otherwise;
- platform applicability (#2152): a vulnerability whose every vulnerable
  Software (its `has` holders) is built for one operating system
  (`fixed_version.platform_of_software`: CPE `target_sw` / `target_hw`,
  else the one OS its name or version names) is "not affected: platform
  <OS> only; running on <platforms>" when every asset running the product
  reports a platform (`os_family`, `case_versions.inventory_platforms`)
  and none is shared; it is treated as any not-affected member above. A
  vulnerable Software naming no platform, or one asset with no platform,
  keeps the member as before: an unknown is never read as not affected;
- a signal member that names CVE ids (#2041; subject, label or evidence
  `cve` / `cves`, `scope_gate.signal_cve_ids`) is enriched from OpenCTI
  with the viewer's own read, like an OpenCTI issue: its first CVE, KEV, the
  highest CVSS and EPSS, and the version a course of action names
  (`cases_source.enrich_signal_issues`, at most `SIGNAL_CVE_CAP` CVEs a
  read); a CVE OpenCTI does not know keeps the member with those facts unknown.
  With no version outcome it marks the case "to validate" ("no running version
  reported") unless an OpenCTI issue of the same CVE is in the case, whose
  outcomes judge it; the KEV count counts such a CVE once, from the OpenCTI
  member. The signal reports its own versions as evidence facts (#2755,
  #2883): `running_version` or `installed_version` (a string or a list), and
  `fixes`, a list of `{product, fixed_version, running_versions}`
  (`signal_facts.signal_fixes_of`). `fixes` sets the CVE case's
  `fixed_versions` (`{product: version}`, and `fixed_version` when every
  product shares one); its running versions clear "to validate" only when every
  product it names carries them. Versions written in any other key stay text,
  never parsed; `record_ctem_signal` answers `facts_read`, the keys it read;
- the upgrade members of one product fold onto ONE key, the smallest version
  that fixes every member (the greatest of their fixed versions), titled
  "Upgrade <vendor product> to <version>";
- that folded key moves when a member with a higher fix appears, when the
  member that set it is patched, or the first time a version is declared on an
  `@latest` case: recompute never opens a second case then. The existing case
  of the same `upgrade:<vendor>/<product>@` that holds the most of the new
  key's members takes the new key (added to its `keys`, the old ones kept),
  its title and `fixed_version` follow, and a `retargeted` event records the
  key (`cases._holder_of`, `CasePlan.add_keys`).

What OpenCTI could not tell is listed in the recompute answer
(`version_notes`, at most 50), never guessed. Without a declared version
nothing changes (two fixed versions stay two cases, as section 2 says).
Versions compare part by part (numbers as numbers, `rc`/`beta`/`alpha`/`dev`
before the release, a post-release letter after it, an epoch `1:` and a `v`
prefix read); distribution backports are not visible.

### 4.2quater Version match on remediation and mobilize cards (#1472)

An upgrade proposal never asserts the hosts are vulnerable without a version
compared. `version_match.version_match` states three facts: the running
versions (from `running_versions` below, or `unknown: no asset reports
<product>`), the affected range (`unknown: OpenCTI holds no affected versions`
until a source gives one) and the fixed version (the case's, or `unknown`).
`blind` is true when the running version is unknown, or when the affected range
is unknown and the running versions do not decide against the fixed version
(#3245): an asset below the fixed release is vulnerable to the advisory it
fixes (`fixed_comparison` `below`, the card line "Vulnerable by version: N
asset(s) below the fixed version ..."), and every asset compared at or above it,
none uncompared, clears it (`none_below`, "Not below the fixed version"). A
conclusive exposure validation of the case is served as `exposure_proofs` and
named on the card ("Exposure proven: ..."); a card that carries one never says
the hosts are not known to be vulnerable, blind or not. The platform completion
(`match_for_case`) completes the inventory with the validated running versions
(#2980) and passes the case's validations.
`get_ctem_case` answers it as `version_match` on an upgrade case (`null`
otherwise), and the Remediation Coordinator's `actions` carry it.

The platform enforces the line where the card is written, not in a prompt:
`work_item.create_work_item` and `update_work_item` complete the ask of an item
keyed `ctem:remediation:`, `ctem:f1:case-mobilize:` or `ctem:f2:mobilize:`
and a case id, when the case is an upgrade and the ask has no `Version match:`
line: the line goes first in the context, then, when blind, "Proposed without
version matching: ..." and "Verify the running version before acting" (never
"then upgrade": the recommended option may be another treatment, #2174). A case
that cannot be read leaves the ask as given; the version is never guessed.

### 4.2ter Running versions from the asset inventory (#1252)

The version an organization runs is read from its assets, never typed in the
tech stack: the canonical asset store (`organization_asset_software`, #1178)
holds one row per asset, product and version, with the sources that report it
(Intune, Defender, an SBOM, OpenAEV). The case read (`GET
/api/v1/ctem-cases/{id}` and the `get_ctem_case` tool) carries
`running_versions` for an upgrade case (`case_versions.for_case`), `null`
for any other case or when no asset runs the product. An operating system is
stored on the asset, not as software: a case whose product label is a whole OS
name (`Microsoft Windows`, `Apple macOS`, `Google Android`...,
`case_versions.OS_FAMILY_LABELS`) also counts the assets whose `os_family`
matches, their `os_version` as the version (`unknown` when empty) and the
source of that field; an asset already counted by a software row of the product
is not counted twice (#1430). The affected assets of the case page join the
same way.

The inventory reads stay bounded on a large estate (#6303): the case's product
keys resolve to the organization's stored `product_key` values once
(`inventory_rows.stored_keys_of` over `software_store.stored_product_keys`,
one read per organization and cache window, #6248), and every software read
binds that exact list (`product_filter(column, stored)`, its only form since #6720), an `IN` the
`(organization_id, product_key, version)` index serves, never the unanchored
`LIKE` patterns that scanned every software row; a product no asset runs reads
nothing. The REST case read takes `running_versions` from the answer the cases
list shares (`version_match.shared_for_case`: kept per case version,
`updated_at`, one read in flight per case on the worker, in a session of its
own), never a second inventory read on the request's connection.

A patch case reads its products together (`services/ctem/assets/case_plan_reads.py`, #6303): the labels of one
operating system family, or of none, are one statement over the union of their stored keys, and the rows go
back to each label by the keys it stands for. The number of inventory statements does not follow the number of
products: a new read of the products takes the labels together too, never one statement per label. A group that
fails or reaches `MAX_INVENTORY_JOIN_ROWS` is read label by label. The page reads the running versions while it
reads the affected assets.

An asset's OS family is read once per asset, never once per installation (`services/inventory/asset_platforms.py`,
#6303). It is one key of `organization_assets.fields`, a record stored compressed out of the row, and every mention
of the column in a statement unpacks the whole record: a read that joins the installations to their asset joins
`asset_platforms`, and a read of the asset's own OS takes both fields from `os_fields`.

The findings of a case's signals (the asset table, `GET /ctem-cases/{id}/findings`, the
open-at-source read) are matched with `exposure_findings.of_signals`: the source ids are bound
by themselves beside the `(lower(provider), id)` pairs, so `ix_exposure_findings_org_external`
answers. On the pairs alone every open read each finding of the organization (3.5 to 14 s on
ctem.one, #6303). A case read logs its phases (`case page of`: the `Server-Timing` phases,
`inventory-names`, `inventory-versions`, `inventory-affected` and `inventory-table` inside
`details-inventory`; `source-products`, `source-signals`, `source-access` and `source-fold` inside
`source`), so a slow open names its phase in the logs. The decision cards, the decision route and
what the loop waits on are read beside the other details, never after them (#6303): a new read of
the page joins that gather, or an existing one's session, and never adds a step after it.

The case page shows the device list last read, dated, and reads it again behind
(`services/ctem/cases/kept_devices.py`, #6303). Reading the devices takes 40 to 60 statements one after the other,
whatever their number, so its time is the distance between the pod and the database. The page asks for it with
`GET /ctem-cases/{id}?kept_devices=true`; without the parameter the devices are read live, as every other reader does
(the agents' case read, gates, tickets, closes, `case_consistency`): none of them may read an entry.

- An entry is the whole answer of the device read (`_inventory_of`, the asset count, the assets given to the issues that
  name none, the "version not read" outcome), in Redis for 7 days, shared by every pod.
- Its key is the case and a digest of what the viewer's view gives the read: every field of every visible issue except
  the scores. An issue read with the viewer's own product credentials also binds it to the viewer. The view itself, the
  decision cards, the gates, the route and the waits are read live on each open.
- An entry older than 60 s, or read before the case last changed, is served and read again behind, on a page open only,
  one read per entry across the pods. An event a person wrote on the case after the read retires the entry.
- A list read while a product did not answer never replaces the last whole list as the one a changed view starts from.
- With no entry the page waits until 1.5 s after the request started, then answers without `asset_table`.
- `device_list` says it: `state` (`current`, `updating`, `pending`, `failed`), `as_of`, `failed_at`. A failed read is
  said, never shown as current, and is tried again after 30 s. The page reads the case again by itself until `current`.

The log line also gives the statements and the database time of each phase (`database: case=6 stmts/127ms`); the read
behind has its own line (`device list of`). Phases nest, and the times of concurrent sessions add up.

Everything else on the page is read live, and what several parts need is read once and passed on (#6303):

- the workspaces and groups of the viewer (`workspaces.viewer_scope`), for the decision cards, the gate records and the
  names;
- the case, its history and the case fleets, for the owner line, the catch-up (`case_routing.catch_up_of_case`) and the
  check;
- the names of every person, team and agent shown (`cases/case_names.py`);
- the settings shown, field by field (`organization.profile.fields_profile`), never the whole profile
  (`current_version`: 11 statements).

`test_ctem_case_page_round_trips_6303_postgres.py` adds 30 ms to every statement and fixes the number each phase sends, on
a case that holds what production holds around one (`tests/ctem_case_page_world.py`: profile, fleet, gate, decisions,
history). A new read of the page changes a figure there: first look for a phase that already has the answer.

An upgrade case counts its own assets (#4871): the totals read the assets its
signals name and the ones their gate decision proved (`inventory_scope` `case`;
`case_versions.case_members`, the list the page shows and the "version not
read" marker checks, #6705), the other assets running the product
are `same_product_elsewhere` (count, ids, names), never counted; when the
signals name no asset the read stays product-wide (`inventory_scope`
`product`) and the card says so. Per asset only its newest reading counts; each
row names its assets (`asset_names`), and an asset whose older reading by
another source lists another version is named in `disagreements` with both
sources and dates, shown on the card and never counted below the fix.
A decision keeps ten links at most (`scope_gate.PRIMARY_ASSET_HOPS_KEPT`)
and a signal lists 1,000 assets at most, so a case can reach more assets than it
lists (`signal_assets.case_signal_assets_cut`). Its totals keep the listed
assets, and it closes on the inventory only when every asset running the product
is on the fix (`product_on_fixed`, served for such a case alone).

One function says which assets a name of a case is, for the page, the totals of an
upgrade or patch case, the "version not read" marker and the closes
(`case_assets.matches_of_names`, #6705): the name an asset shows, then that
name without apostrophes, hyphens and spaces, then the names of its source records.
A decision keeps the name a computer had that day, so a renamed computer is still
counted, and a former name another computer shows today is that computer's. When
several assets carry the name and the case settles it on none of them
(`settle_ambiguous`), all are counted and the case never closes while the product is
read on some of them only (`shared_name_unread`). An inventory that cannot be read
closes nothing.

A package case whose signals carry Dependabot vulnerable ranges reads each
version against them (`fixed_ranges`, `signal_fix_ranges`): `below_fixed`
inside a range, `fixed` on or above `upgrade_target` (the highest fix of the
ranges), `not_affected` outside every range below it. A below-fix row names
the advisories it falls in (`advisories`, CVE id else GHSA id) and the smallest
fix no range still holds (`fixed_version`); a row outside every range names no
fix of its own and still carries the case's `manifests` (the ranges it left,
else all of them), so the card states the target once and every row names its
lockfile.

Each repository package row names its own manifest (#4827): the GitHub and
GitLab code syncs store the manifest or lockfile paths that pin a version on
`organization_asset_software.manifest_path` (one per line; GitHub from the
dependency graph manifests' pinned requirements, GitLab from
`dependency_file_path`), and the row's `manifests` are those, with the scope of
an advisory range of the same file. Its `advisories` are only the ranges it
falls in on its own manifests, so a version that one manifest's constraint
cannot resolve to is never attributed to it. A row synced before the column
names none: it carries the advisory manifests above marked
`manifests_inferred: true`, until the next sync fills the column (no
backfill).

#### Which running version is missing (#6705)

`version_missing` judges "no running version reported" per device, once for
the list, the case page and the agents:

- a device an open signal (one that names a CVE) or OpenCTI issue names with no
  running version is a mark; a signal that names no device is one too. An OpenCTI
  issue that names none is read on the devices the case's other open members give
  for its CVE, else on every device of the case;
- a reading answers a mark on the same device for the same product: another
  member (a closed one included), an OpenCTI outcome, a conclusive validation, a
  source finding, or the inventory (#4827; a reading whose sources are only
  `validation` or `signal` is not the inventory's; an OS build on no release line
  of the case is read, only its fix is not known: `with_builds_off_line`, #6721).
  One device read never clears another. A validation that names no machine answers only a one-device case;
- the same device and CVE is the same product; the names are compared
  (`case_products.is_case_product`) only when both sides give one;
- the inventory asset decides which device it is. A name several assets carry is
  the asset the case settles it on, by the source device id or by another name of
  the device; settled on none, it is read once every asset of that name is;
- a placeholder ("unknown", "Windows unknown", "N/A") is no version. The known
  version may be old or below the fix: the marker only says whether one was read;
- an open evidence request that asks for a version names the machine to read. It
  stands for the members that name a code repository or no device, and a
  conclusive check on that machine made since the request answers it. Requests
  carry no type: one about an owner or an approval is never used, and one whose
  words are unsure gives its machine and no text.

`version_missing` answers `{devices, device_count, no_device, versions, request,
restricted_issues}`: the first five devices and how many there are, from the
issues the viewer sees; the others are counted, never named. `request` passes
through `case_header_text.header_text` and is cut at a sentence or a word.

The page's marked rows read their findings and assets in one read
(`read_facts`), and a patch case with no known fix reads its inventory by
`case_versions.versions_without_fix`: `patch_products` stays empty for it,
since the close pass reads that function. The kept answers hold nothing that
depends on the viewer.

A patch case whose fix is known (#3885) reads its running versions too: each
product of its `fixed_versions` (`{product: version}`, #2883), or its
`product_label` with its single `fixed_version`, is read against its own fix
(`case_versions.patch_versions`), one fixed build whatever the platform
(`platform_neutral`); an asset running several of the products counts once with
its worst status, and each version row names its `product` and `fixed_version`
(`fix_per: product`). The recompute records the per-device history of a patch
case and resolves it once every asset runs its fix or later
(`fixed_in_inventory`), whatever the ticket status. Its affected assets carry
their status, the exposed ones first, with `exposed_count` and `fixed_count`
(`exposed_first`); an asset not read or not comparable stays exposed. Per asset
and product the newest inventory reading wins whatever source sent it
(`newest_readings`, on `last_seen` of the software row), and each asset row
names it in `version_reading` (`sources`, `synced_at`). An inventory asset the
issues do not name joins the affected assets when it runs a product below its
fix (`joined_from` `inventory`, counted in `joined_count`); one already on the
fix was never affected and is not added (`join_patch_assets`). The every-asset
read keeps the newest reading per asset and product in SQL (a window on
`last_seen_at`) and loads at most `MAX_INVENTORY_JOIN_ROWS` rows; the grouping
runs off the event loop (`patch_product_states`) and a joined asset shows its
`OrganizationAsset.name`. No inventory asset joins while the issues name more
assets than `MAX_ASSETS` (`more_assets` above 0): one past the cap would count
twice. The running versions of a patch case (so its per-device history,
`fixed_in_inventory` and the auto resolve) follow the same newest reading
(#3897, `read_running_versions(newest_reading=True)`, `_read_newest_versions`):
an older source still listing the version before the upgrade no longer keeps a
patched asset below the fix. A read cut at `MAX_INVENTORY_JOIN_ROWS` is partial
and falls back to the grouped read, so it never answers a case fixed.

An upgrade case keyed on one file or bundle (#4872: its title or a signal's
`component_path` / `file_path` names a path, such as a copy of `7z.exe` bundled
in another tool's folder, `component_path_of`) reads that copy only. Each
software row stores where it is installed (`install_path`, one path per line;
Defender's `diskPaths`); only the rows installed at the component (the file, or
a file inside the folder, `covers_component`) count, before the newest reading
is picked (`component_rows`). An asset running the product with no reading of
the component is `not_comparable` with `version of this component not read`
(`component_unread`), never fixed from the main install; the product's other
installs are context (`other_installs`). A failed or cut per-asset read answers
`None`, never the grouped read that folds every install. Rows synced before the
column existed carry no path, so the copy reads unread until the next sync.

- `versions`: one row per version of the case's product (its label, or vendor
  and product), the number of distinct assets running it and its sources, the
  most assets first, at most 50 (`more_versions` counts the rest);
  `asset_count` is the number of distinct assets running the product;
- with a fixed version known: each row's `status` (`below_fixed`, `fixed`,
  `not_comparable` for `unknown` or an unreadable version) and the totals
  `assets_below_fixed`, `assets_on_fixed`, `assets_not_comparable`. Each asset
  is counted once, by its worst version (below the fixed one, else not
  comparable, else fixed), so an asset running two versions or reported under
  two vendor and product spellings never inflates them and the three totals add
  up to `asset_count`;
- with no fixed version: `fixed_version_checked` names the sources looked in
  (section 4.2bis, steps 1 and 2); nothing asks the user to type a version.
- per platform (#1572): a row is one (version, `platform`), the platform
  being the asset's `fields.os_family` (Intune, Defender, OpenAEV fill it;
  `null` when unknown; read by a join on the software rows of the case's
  product keys, never an IN list of asset ids, so no estate size reaches the
  driver's bind cap), with its `asset_ids` (at most 20, `more_asset_ids`
  counts the rest). Each asset is compared with the fixed version of its own
  platform: `fixed_versions` `{platform: version}` when the remediation names
  one (the row then carries its `fixed_version`), else the case's generic
  `fixed_version`. A platform the per-platform map does not name, or a generic
  fix over assets of several platforms (`platform_unverified` true), is never
  read as fixed: an asset not below it is `not_comparable` with
  `status_reason` "fix not known for this platform" (counted in
  `assets_fix_not_known_for_platform`), so the case never leaves the scope on
  the inventory. One platform with a generic fix behaves as before. The answer
  also gives `platforms`, `assets_multi_version` (distinct assets running more
  than one version), `version_row_asset_sum` and `version_rows_note`: the rows
  may sum above `asset_count` because an asset running two versions is in each
  row, while the three status totals still add up to `asset_count`. The
  version match line names the platform (`36.0 (macOS) on 2 asset(s)`).
  A patch case (#4415) also serves `also_reported` `{asset id: ["<product>
  <version>", ...]}`: per asset, the versions one reading lists beside the one
  that decided its status (#4183), at most 20 per asset and 50 assets
  (`more_also_reported` counts the rest); each device row and each affected
  asset row carries its own `also_reported` list, empty when none.
- `history` (#1694): why the versions moved, newest first (at most 10). Each
  recompute (`cases_store.apply_recompute`) compares the per-device state
  the inventory answers (`for_case(with_devices=True)`: versions, status
  against the fix, sources per asset id) with the snapshot of the case's last
  `versions` event and, on a change, writes one `versions` event
  (`case_version_history.record`): `to_value` the summary (`3 device(s)
  changed: 3 below the fix -> 0`, or `baseline: ...` the first time), `reason`
  one line per device (before, after, why: upgraded, downgraded, version
  became unknown with the reporting source, no longer reported by the
  inventory, newly reported, status changed), `evidence` the snapshot and the
  changes as JSON. An inventory that cannot be read records nothing, never
  every device gone. Each entry: `{at, summary, changes: [{asset_id, before,
  after, reason}], more_changes}`. An entry written before scope tracking
  (#3971: its evidence has no `elsewhere`, which every event carries since,
  empty included) on a scoped case that names a device `no longer reported by
  the inventory` also carries `legacy_wording: true` and `note` (`written
  before scope tracking: an exit may be a scope exit`); stored events are never
  rewritten. When the latest event is such an entry and the assets outside the
  scope do not move, the next recompute writes one `scope baseline: N device(s)
  run the product outside this case's scope` event, so a later re-entry reads
  `entered this case's scope`. The `versions` events stay out of the
  served `history` of the case and out of its phase; this field serves them.
  No version-range engine.
- the Cases list `asset_count` (#1694): the assets the visible issues name, open or closed
  at source (#6596, `open_asset_count` for the open ones alone);
  when they name none (an OpenCTI-only case), the device count of the case's
  latest `versions` snapshot, with `asset_count_source` `issues`, `inventory`
  (and `asset_count_as_of`) or `unknown`: then `asset_count` is `null` with
  `asset_count_reason`, never a silent 0. The single case read
  (`GET /ctem/cases/{id}`, `get_ctem_case`) applies the same rule
  (`version_history.with_asset_count` on the hydrated case), so the list row
  and the case read answer the same `asset_count`, source and marker. The
  case reads that also serve `running_versions` (the page's details, both
  case tools) then apply `version_history.with_live_asset_count`: when the
  count is not from the issues and the live answer names assets, its
  `asset_count` wins (source `inventory`, `asset_count_as_of` the read time),
  so the aggregate never says "no asset" beside a `running_versions` that
  lists devices (#2225).
- the assets a signal member names (#2635, #4420): read from its gate
  decision at each view build by `decision_assets`
  (`primary_assets.py`): the hosts the reconcile resolved, then the
  chain hops that prove the exposure (`proven_hop`: a running version
  verified, or a `manual` / `opencrq` link). A `rule` hop with no version
  verified stays in the decision record as possible exposure, on every
  trigger path, so it is never an affected asset of the case nor of a case
  the member is merged into; a case built before #4420 is cleaned on its next
  read, with no backfill.
- unread signal facts (#2225): a signal member whose CVE OpenCTI was not
  read for (no access for the reader, OpenCTI failed, or the CVE is unknown
  to it) keeps it in `unknown_cves` with `kev` `null` (unless another of its
  CVEs is KEV). While one open signal member has an unread CVE, `kev_count`,
  `max_cvss` and `max_epss` are `null` with `members_facts_unread` and
  `facts_reason` (`cases_view.FACTS_UNREAD_REASON`), never "0 KEV" or
  "no CVSS"; `aggregates_restricted` keeps its scope meaning. The asset rows
  follow it (#7338, `case_versions.fold_kev`): yes when an issue naming the
  asset is known exploited, else `null` when one was not read ("Not known" on
  screen, in the file and in the filter), "No" only when every one was read.
  An OpenAEV finding reads no KEV: it takes the reading of its CVE, else `null`.
- CVSS version and source (#4442): one effective CVSS everywhere, v4, then
  v3, then v2, a score of 0 read as none
  (`app/integrations/providers/opencti/cvss.py`: `effective_cvss`,
  `opencti_cvss` over `x_opencti_cvss_v4_base_score`,
  `x_opencti_cvss_base_score`, `x_opencti_cvss_v2_base_score`). The case
  read, the scope gate's OpenCTI score read (`providers/opencti/cve_reads.highest_scores`,
  its `cvss_min` check records `version`), the OpenCTI signal evidence
  (`cvss_base_score`, `cvss_version`) and the OpenCTI tools' entity text (one
  `CVSS vN` line per version scored) use it. OpenCTI wins over the signal's
  own advisory score (`signal_own_facts`, v4 first). The member keeps
  `cvss_version` (`"4"` / `"3"` / `"2"`, `null` when
  the legacy advisory score names no vector) and `cvss_source` (`opencti` /
  `advisory`); the summary returns `max_cvss_version` and `max_cvss_source` of
  the member giving `max_cvss`. The daily Dependabot pass
  (`providers/github/dependabot_gone.py`, `refresh_scores`) writes the advisory scores of the
  open alerts it lists into the signal evidence, so a signal stored before
  #4370 / #4442 gets its CVSS, version and EPSS with no re-ingest.
- OpenCRQ scores of a signal member (#5323): the member reads its CVSS and
  EPSS in the scope gate's order, the evidence, then OpenCTI, then OpenCRQ.
  The OpenCRQ score is the one the gate already read and recorded in its
  `cvss_min` / `epss_min` check with `source: "opencrq"`
  (`signal_facts.decision_opencrq_scores`); the case never reads OpenCRQ
  again. The member keeps `epss_source` (`opencti` / `advisory` / `opencrq`)
  and `cvss_source` may read `opencrq`; the summary returns `max_epss_source`
  of the member giving `max_epss`. Read at each view build from the stored
  decision, so existing cases are filled with no backfill.
- primary assets of a member (#2563): a signal member carries the primary
  assets its gate decision recorded; an OpenCTI or OpenAEV member reaches them
  at each view build (`cases_source.with_primary_assets`, one
  `primary_assets.load_index` read per build) through the product it runs
  or the assets it was found on, with the same proven (manual, OpenCRQ link) /
  inferred (rule link) split. No backfill: an open case counts them at the next
  view build.
- scope-limited aggregates: `summary()` counts the open product members the
  viewer reads WITHOUT their details (outside their scope, or seen before from
  a product that does not answer now) as `members_without_details`. When it is
  above 0, `asset_count`, `primary_asset_count`, `kev_count`, `max_cvss` and
  `max_epss` are `null` with `aggregates_restricted: true` and
  `aggregates_reason` (`cases_view.AGGREGATES_RESTRICTED_REASON`), and
  `with_asset_count` never counts from the issues then (inventory count, else
  `unknown` with `NO_COUNT_RESTRICTED`). A 0 is a real 0 only when every open
  product member was read with its details. Chosen basis: the viewer's own
  read, marked; no link-based count is computed, because the ids of members a
  viewer cannot read are never served (ids-only rule of the case loop). Signal
  members carry no issue details for anyone and never restrict. The list
  answers (API top level; under `scope` in `list_ctem_cases`,
  `cases_view.list_visibility`, #2113) `hidden_cases`, the open cases the
  viewer is refused (every member judged by their view, none theirs), and
  `unjudged_cases`, the open cases their view could not judge now (a product
  that did not answer for a product reason such as timeout or too_large, a
  capped read, or a case opened after an older view was built: the view keeps
  the member ids its read was given, `judged`), each with its split by state
  (`hidden_by_state`, `unjudged_by_state`), `counts_partial` and `view`
  (`complete`, `capped`, `stale`, `age_seconds`, `products_missing` with
  reasons). For each state, the store's cases = `counts` + hidden + unjudged.
  A product that refuses the identity (`rejected`, `not_connected`) makes its
  members refused, hence hidden. Visibility stays per person for
  administrators too: an administrator sees a product member only through
  their own OpenCTI / OpenAEV credentials (signal members are read whole for
  them), so an administrator's `hidden_cases` means members their own product
  accounts do not return. A case deleted between the case read and the view
  read (a bulk delete releases its signals in its own transaction) is re-read
  by id and left out (`drop_gone`), never counted as hidden. Tests:
  `tests/test_ctem_case_scope_limited_aggregates.py`,
  `tests/test_ctem_case_list_unjudged.py`.
- where the per-platform fix comes from (slice 2 of #1572): the OpenCTI reader
  reads each Software that `remediates` the vulnerability with its `cpe`;
  `fixed_version.platform_of_software` takes the platform from the CPE
  `target_sw` (then `target_hw`), else from one operating system the name or
  the version names (two named: none; the bare word `ios` counts only in the
  CPE target fields, since `Cisco IOS` / `ios_xe` are not Apple's iOS). `fixes_by_platform` keeps the smallest
  fix above the declared version per platform; one remediating version above
  it with no platform keeps the fix generic (`{}`), since its reach is not
  known. The members of one product fold per platform like the generic target
  (`fold_by_platform`: greatest fix per platform; one member without a map
  makes it generic). The map travels on the remediation, the signal's
  `case_fix.fixed_versions` (bounded to 12 platforms) and is kept on
  `ctem_cases.fixed_versions` (JSON, `{}` by default, migration
  `c1572ctemfixplat1`): set at opening, at a retarget, and refreshed at each
  recompute from what the members' source names now. The case read and the
  affected assets pass it to the running versions; the case summary carries
  `fixed_versions`.

Two grouped reads and one platform read, in a savepoint: an unreadable store answers `null`, never a
failed case read. Versions compare with `fixed_version.compare_versions`.

### 4.2quater Affected assets on the case read

The case read also carries `affected_assets` (`case_versions.assets_for_case`; #4039: each row's
`in_inventory` says the inventory holds an asset of that name, resolved by name to exactly one asset with its
`asset_id`, whatever it runs, and `product_read` says the inventory reads the case's product on it; #4417: a
name several inventory assets carry gets `ambiguous: true` and `inventory_matches` (the count), no `asset_id`
and no guess, reads "Several matches" (the count in its tooltip), never "Not in the inventory", and is left off the
case-level `assets_not_in_inventory`, computed at read time; #6705: on an upgrade or patch case such a row keeps
the versions read on its assets, with the worst status: never `fixed` while one asset of that name is not read. A
name the case settles, by the device id of a signal or by another of its names, stays one row on that asset):
one row per asset the caller's visible issues name (restricted rows and signal
rows add none), names folded on case and spaces, with `issue_count`,
`open_issue_count`, `kev` and `max_cvss`, the most exposed first, at most 500
(`more_assets` counts the rest). `kev` and `max_cvss` fold the facts of the
same CVE across every visible source: an asset named by an OpenAEV finding of a
CVE that OpenCTI marks known exploited reads `kev` true. The page cuts the
version and status cells on one line with a tooltip, hides Status below a 56 rem
card (back from the Columns pill), and draws Sources with the same `SourceMark`
as the Running versions card (logo or glyph, name in the tooltip). On an upgrade case each row is joined to the
inventory by asset name (`organization_assets.name_key`) and adds
`in_inventory`, the `versions` of the case's product it runs, their `sources`
and, with a fixed version known, its worst `status`; `version_source` is then
`inventory`. Any other case, or an inventory that cannot be read, answers
`version_source` `none` and the page says "Version source: none yet", never a
version to type in the tech stack. A row with `in_inventory` and an `asset_id`
opens the asset overview (`/ctem/inventory/assets/:id`: its software with every
version and source, SBOM included, its source records and its cases); a row
outside the inventory is no link (CTEM-20-UI).

**The ticket lists the case's own assets.** The affected-assets line of a patch case's
ticket (`case_versions.ticket_scope`, called by `ticketing.ensure_ticket`) is
built as the case page builds `affected_assets`: `assets_for_case` over the case's members (the
assets its signals name when no rendered issue is at hand), then `set_apart_unaffected`. It
lists every member not read on the fix, a member with no product reading included (doubt counts
as exposure), never an inventory asset the version read joined (`joined_from` `inventory`):
the organization-wide `running_versions` read never feeds the ticket. When the read joined a
non-member or a member has no reading, one `note` event (reason `SCOPE_DISAGREEMENT_REASON`)
names them. `sync_ctem_case_ticket(create: true)` answers the `description` it wrote, so the
loop reads the line back against the case.

**Detail reads gathered.** The case read runs its independent detail reads
concurrently: the audit trail and the gate records on the request's session,
the inventory reads (`running_versions`, `affected_assets`) and the settings
reads (`ticketing`, `owner_fleet`) each on a session of their own. Its
`Server-Timing` header names each group (`details-trail`, `details-inventory`,
`details-settings`) beside the total `details` phase. The gate records and
the other open decisions read the viewer's work items by exact key
(`case_gate_records_view.read_cards`, at most 5 per key): one read for the
gate keys, and one for the open items of the other keys when there are any,
each with its own limit, never one `list_work_items` per gate key (#3164: ten
reads, each on a session of its own, were about 0.6 s of `details-trail` on
ctem.one).

**The case read after a generation bump (#3164).** An older generation's view
answers a case read when it judged every product member of the case: read,
marked unavailable, or refused to the viewer by a product that answered
(`ViewerView.judges`). A Restricted member no longer sends the read to a
scoped source read. When no view answers, the scoped view of the case
(`read_case_view`) is kept in Redis under
`ctem:cases:case-view:<user>:<vertical>:<generation>:<members digest>` for
`VIEW_TTL_SECONDS`, so the next read of the same case answers it
(`Server-Timing` phase `cache-case-hit`) while the whole view builds. It
answers that case read only: the list and the visibility reads never take it.
`cache-case-hit` shows only on that path: a read the cached view (`cache-hit`)
or an older view (`cache-stale`) answers never reaches it.

**The case read's signals and details (#3164).** A one-case read
(`viewer_view(members=...)`) reads only the signal members of that case
(`signal_members(only=...)`, `source_signal_members(only=...)`), never every
case-bound signal of the organization; a list read still reads them all. The
details of `GET /ctem-cases/{id}` run side by side, each on its own session:
the trail, the inventory, the ticketing target, the owner fleet and the
validation scopes (`Server-Timing` phase `details-scopes`). The validation
scopes and the fleet setup read the saved profile through `cached_profile`,
parsed once per saved version on a worker.

**Background work off the read (#3164).** The whole-view build a case read
starts (from a scoped, kept or older view) waits
`CASE_READ_BUILD_DELAY_SECONDS` before it begins, so it never holds the web
loop while that read's detail phases run (a cold case read took 10.9 s on a
7k-signal deployment, each details phase 4 to 6 s). A list read starts the
page-open recompute check (`cases_refresh.start_refresh_on_open`) on a
session of its own and does not wait on it: the check never changes the
answer, and the open list re-reads on the recompute frame.

**List cache-hit path (#3164).** The catch-up places a list or case read
names (`case_routing.catch_up_places`, phase `catch-up`) come from the
backlog order a worker keeps `BACKLOG_READ_TTL_SECONDS` (20 s): the order
moves on the hourly sweep and on an ask, so a place a few seconds late is
still the place; a pass with its own `now` reads it fresh. A list read whose
viewer holds every case-bound signal (`signal_members` not empty) skips the
source signal match (phase `signals`): a source signal member is a
case-bound signal already in that set.

**Posture timing (#3164).** `GET /ctem-metrics/posture` names its phases in
`Server-Timing`: `cache` (the Redis read), `cache-hit`, `cache-stale` or
`cache-miss`, `stamp` (the posture inputs stamp, memoized per worker: past
60 s the held stamp is served and recomputed in the background on its own
session, so only a worker's first read waits on it),
`build` (a cold build) and `context` (the organization context scores).

**Loop measures (#3164).** `GET /ctem-cases/measures` names its reads in
`Server-Timing` (`cases`, `visible`, `history`, `observed`, `summarize`). It
filters the cases by visibility alone (`visible_members`, no list row built)
and reads the history as four columns (`cases_store.measure_events_of`:
case, kind, value, time), never whole event rows.

**Leaving the scope.** At every recompute (`cases_store.apply_recompute`)
an upgrade case with a known fixed version, open or resolved, is checked
against the inventory (`case_versions.fixed_in_inventory`): when every
asset running the product runs the fixed version of its platform or later
(`all_on_fixed`: at least one asset on it, none below, none `unknown` or
unreadable, not `platform_unverified`), the case
leaves the scope. An open case resolves with the evidence "every asset running
the product runs the fixed version or later (asset inventory)" and resolution
kind `fixed`; a resolved case is not reopened by member issues that stay open
at source (OpenCTI still relates the CVE to a version nobody runs). The
members are left as the source reports them. A case with a validation plan
still closes only on its passing validation (#857); a case whose fixed version
is unknown never leaves the scope on the inventory; an asset that falls back
below the fix (or a new one running an old version) brings the case back
through the usual reopen rule.
A patch case also needs every member row checked (`patch_unverified`). The
container image of an Aikido finding whose repository is in the inventory is not
listed as missing, but stays a member with the reason `image_not_read` (#6672): it may
still ship the old package. It stops blocking when the inventory reads the image
or when Aikido closes the issue; an Aikido id or a bare repository name never
blocks.

**Support branches (#7569).** A code host answers the dependencies of a repository for its
default branch alone, so a repository read on the fix says nothing of its other branches.
When the newest `relevance` record of the case names branches (`branches`, or the `branch`
of a counted signal) and one of them is not the default branch of the repository (its
`default-branch:` tag), the repository row is unverified with the reason `branch_not_read`
and the `branches` left (`assets/repository_branches.py`). A newer sync does not lift it:
it reads the same branch. A repository with no known default branch counts as not read on
any branch; a signal its source closed asks for no read of its branch. An open patch case
whose scoping says `proven affected` also waits for a read of every member newer than that
verdict (`case_unaffected_close.inventory_close_hold`, the hold of `close_hold`). A finding
still open at its source does not hold this close by itself (#1252). The case still closes
on a passing validation, when its source closes the findings, or on a person's decision.
The closing line of the case page names these branches (`closing.branches_not_read`) and
what settles them. When they cannot be read, it says so and that the case stays open
(`closing.branches_unread`), as the recompute does. Names are compared whole: a
`default-branch:` tag as long as an asset keeps (200 characters) may be cut and names no
known branch. Without a relevance record that names them, the branches are not known and hold nothing.

**Re-scoping the open cases (#4181).** A case opened on a subject that
later stops being true stays open: the gate never moves a `case_opened`
signal. `POST /api/v1/ctem-cases/rescope` (administrators; the agent tool
`rescope_ctem_cases` for an acting administrator; `services/ctem/cases/case_rescope.py`)
decides again the member signals of the matched open, non-demo cases
(`trigger_path`, `states`, `case_ids`; `dry_run` default true) against
today's profile and inventory. The rule decided today is `stale_asset`: an
inventory `unseen` record whose `last_seen_at` is within
`attack_surface.stale_after_days` (seen again, or under a raised threshold),
an `orphaned` record whose sync exists again, and an attack-surface host
whose baseline `last_seen_at` is within the threshold no longer hold. The
`surface_drift` rule (#4201): an attack-surface `new_host` drift whose host
the inventory now declares (the pass's own matcher), that
`attack_surface.excluded_hosts` now names, or that the latest committed pass
saw outside the owned domains and ranges, and an OpenAEV `asset_created`
drift whose asset the inventory now declares (name, hostname, external
reference or address), no longer hold; a port drift or another source has
no rule. A record, host or asset it cannot read holds (no baseline row, no
committed pass, an unreadable inventory); so does a member of another
source. The `blind_spot` rule (#4216): an EDR pass `sensor_silent` gap
whose device's sensor sent activity within the threshold and after the gap's
first sighting (a silent sensor is one case, below), a
`no_sensor` gap whose device now has an EDR record, and an OpenAEV agent
gap (`blind_spot:openaev-agent:<host>`, or evidence naming an OpenAEV asset
id) whose inventory OpenAEV record was seen after the gap's sighting and
within the threshold, no longer hold; the record's `last_seen_at` decides,
not its copied `status`, which can lag one sync behind. An unreadable record
holds; OpenCRQ evidence health gaps keep their own path. The agent gap is
judged on the executor OpenAEV actually uses (#4391): the re-scope reads
`/api/executors` of a connected OpenAEV integration
(`case_rescope.executor_mode`), and when another executor (an EDR
executor) was updated within seven days while the `openaev_agent` executor was
not, the agent is not in use. Then a host whose EDR record (same host name)
reported within the threshold no longer holds (`executor_reaches`, closed
`not_relevant`), and a host it does not reach holds (`agent_not_in_use`): its
open agent-based decisions are noted and flagged (`payload.agent_not_in_use`,
`services/ctem/decisions/decision_executor.py`) and one loop run is requested per case to
file them again with executor options (restore the sensor, confirm the device
retired, accept the gap). One pass covers every sibling case; a decision
already flagged writes nothing. No answer from OpenAEV keeps the agent rule.
The loop's cancel of a flagged decision is the platform's ask, never a
person's cancel (#4435): `risk_facts.held_decision` and the stall sweep
leave a cancelled item carrying `agent_not_in_use` out, so the replacement is
filed; a person's cancel or answer still holds under #4312.
`get_openaev_asset` prints each agent's executor, active flag, last seen and
deployment mode, and `asset_last_seen_source`. The daily inventory
evaluation runs this rule (`daily_blind_spot_pass`, committed page by page)
once it has read the inventory whole, after the EDR coverage pass.
A case whose gate waits for a person (the sweep's rule) is never
closed: the close is proposed in its history and counted
`would_propose_close` / `close_proposed`. `case_ids` with one id is the
per-case form.
Every proposed close, the re-scope's, the vulnerability-policy backfill's
(`scope_gate_backfill.apply`, #4444) and the OpenAEV finding-class
repair's (#4557) included, goes through `case_asset_retire.propose_close`
(#4644): the history note once and the recommended "Close: ..." option on the
open decision with its `proposed_close` payload (#4194), so the person closes
the case in one answer (`apply_proposed_close`, resolution `not_relevant`, or
`fixed` when the re-scope saw the exposure gone). Both writes are idempotent.
The backfill and the finding-class repair bump their repair version with it,
so the next boot offers the option on the cases a pass before it only noted.
A case resolves only when every open member no longer holds, resolved with
`resolution_kind` `not_relevant` and the evidence of each member (threshold,
profile version, sighting), through the rollback close path: gates and
timers cancelled, decision groups pruned, open evidence requests answered,
`ctem_case.resolved` raised. A case with a validation plan is never closed
by it (#857). The closed case's signals keep `case_opened` with the decision
`rescoped_no_longer_holds` and are re-keyed, and the attack-surface baseline
forgets their key, so the next staleness of the same record or host opens a
new case. Kept inventory `unseen` signals get their label rewritten with the
current threshold. One call reads at most 200 cases within 60 seconds and
answers `matched`, `would_close` / `closed`, `would_close_members` /
`members_closed`, `kept_open`, `by_reason`, `kept_open_by_reason`, `by_path`,
the case ids (200 each) and `next_cursor`.

**An ended member of a case that stays open closes alone (#6854).** When a case
is kept with `other_member_holds`, each signal member whose verdict is source
evidence (`SOURCE_EVIDENCE`) closes by itself, on every re-scoped path and
within `record_sources` (`_close_ended_members`). The case is locked, and its
state and open members are read again first: a member closed or moved since is
left alone, and a case never loses its last open member this way (the next pass
resolves it). Each close writes one `issue_closed` history row with the
verdict's own reason (`no longer holds: silent_everywhere` is a device offline,
never one covered) and its evidence. The signal is released as with its case,
so a later loss of the sensor records a new finding, and its decision says that
another issue keeps the case open. The title follows the devices once per case
(`settle_coverage_case` on a coverage roll-up, `follow_devices` on any other).
The open decisions are neither answered nor cancelled. A judgement
(`exposure_gone`, `exposure_not_current`), an unreadable record and a case with a
validation plan close no member.

**A pair an administrator split (#6854).** A `merge_candidate` gap asks to merge
or split two records. Merged, its device has a sensor (`sensor_reporting`).
Split, the two assets are two devices and the gap ends with `pair_split`, read
from the stored split; the asset with no active sensor raises its own gap. A
match whose sensor went silent, or that cannot be read, keeps the gap.

**A device silent in every source is a staleness question, not a coverage
gap (#4803).** Before a `blind_spot` member holds `still_stale` (an EDR
`sensor_silent` gap, or an OpenAEV agent gap in agent mode) or
`agent_not_in_use` (executor mode with a dated EDR record of the host), the
rule reads the latest `last_seen_at` of every other inventory source of the
device (same canonical asset or host name key: device management, OpenCRQ,
OpenAEV, any source; `CoverageContext.device_seen`). When none is fresher than
the gap's sensor or agent by more than 24 hours, the device went offline
everywhere: under `stale_after_days` the member no longer holds
(`silent_everywhere`, evidence `asset <id>: sources <name: last seen>,
freshest <t>, <n> days, under the <N>-day threshold; signal <id>`); past it,
it no longer holds as a coverage gap (`handed_to_stale`) and the stale-asset
path owns the device, one case per device. Both are source evidence (#4381):
the case closes `not_relevant` through a gate held by a person too, and its
open evidence requests (a location or retirement question included) are
answered `obsolete`. A device another source saw more recently keeps its gap
unchanged. The same comparison runs at recording: a `blind_spot` signal an
agent or the API records whose premise fails is refused with the reason
(`signal_record.record_signal`, `SignalError`), and the EDR coverage pass
records no `sensor_silent` signal on such a device (counted
`silent_everywhere`). An unreadable inventory refuses and closes nothing.
In executor mode, a gap that names its device by host only (no OpenAEV
asset id in its evidence) finds the OpenAEV record by host name key, as
agent mode does, and reads the device's canonical asset; when the inventory
holds no EDR record of the device (the executor is read live, not synced),
the sensor date is the OpenAEV record's last report, else the gap's own
sighting, compared with every other source but OpenAEV (#4803 reopen).

**`kept_open_by_reason` codes.** What each code means and what closes it:

| Code | Meaning | What closes it |
|---|---|---|
| `still_stale` | The record, host, sensor or agent is still past the threshold (or the agent has not reported since the gap's sighting), and another source of the device saw it more recently. | A sighting within the threshold, a raised threshold, or every other source going silent too (#4803). |
| `still_uncovered` | A `no_sensor` gap: no EDR record of the device. | An EDR record of the device. |
| `agent_not_in_use` | Executor mode (#4391): the EDR executor does not reach the host within the threshold. | The host's EDR record reporting within the threshold, or the device silent everywhere (#4803). |
| `not_readable` | The record, host, sensor date or inventory cannot be read. | A readable source; never a close on missing evidence. |
| `no_rescope_rule` | A member of a path, source or detail no rule decides (runZero, a port drift, an OpenCRQ evidence gap), or outside `record_sources`. | Its own path. |
| `other_member_holds` | At least one member no longer holds but another one holds, or a member of another source is open. The members a fact of their source ended close one by one (#6854). | Every member no longer holding. |
| `validation_plan` | The case carries a validation plan (#857). | Its passing validation. |
| `still_drifting` | A `surface_drift` host or asset still undeclared, in scope and not excluded. | Declared, excluded or out of scope. |
| `declared_but_exposed` | Declared, but the latest evidence still records an open port, a service or a CVE (#4235, #4300), or the newest conclusive validation of the case failed (#7451). | Newer evidence without the exposure, or the exposure older than `drift_exposure_max_age_days`. |

**Re-scoping the stale_asset signals that opened no case (#4283).** A
`stale_asset` signal the gate left in `to_validate` or `watchlist` holds no
case, so the case re-scope never reached it: a raised
`attack_surface.stale_after_days` left it standing on the old threshold, and
its dedupe key silenced the next sighting of the same record or host.
`services/ctem/cases/stale_signal_rescope.py` decides those signals with the same
member rule, plus two a case-less signal takes: an inventory record deleted
since (`record_gone`) and a record that now carries a lifecycle tag
(`lifecycle_ended`) no longer hold. A signal that no longer holds is
`discarded` with the reason code `threshold_rescoped` and re-keyed
(`:rescoped:<ts>`), its attack-surface key forgotten, so a later crossing
records a new signal; a kept inventory `unseen` signal gets today's label (no
threshold, no day count). The re-scope route and tool walk them too when the
filter takes `stale_asset` and names no case (`include_caseless_signals`,
default true): the answer's `caseless_signals` carries `would_withdraw` /
`withdrawn`, `kept`, `by_reason`, `by_state`, the signal ids and its own
`next_cursor`, sent back as `signal_cursor` (500 signals, half the time
budget). A profile save (`PUT` or `PATCH /organization-context`) that changes
`stale_after_days` answers `stale_threshold_rescope`: the dry-run counts of
both walks against the new threshold, nothing written.

**Every resolved case says how it was closed (#2675).** `update_case` never
leaves `resolution_kind` null on a move to `resolved`: the kind given is kept;
with none, it is derived from the newest validation reference when that one
passed (`not_exposed` or `fixed`, `cases.derived_resolution_kind`), else
`closed_by_decision`, never `not_exposed` by default. An agent that closes a
case as out of scope passes `not_relevant` (`dismissed` stays a person's
decision, #2252). `bulk_update_ctem_cases` and `POST /ctem-cases/bulk` take the
same `resolution_kind` (#4200), passed to each case's update: an unknown kind
fails that case alone with the reason `update_ctem_case` gives, none keeps the
derived kind. The platform's own closes set a kind too (#3979): the source
recompute writes `fixed` on the inventory evidence and `closed_at_source` when
every member closed at source, the member retire path of a source re-key
(`remap_members`) writes `retired`, a retired asset `not_exposed`, a rollback
`not_relevant`. `ctem_case.resolved` carries the kind in its payload and lists
it among its filter keys, so a listener that only cares about fixed closes
subscribes with `{"filter": {"resolution_kind": "fixed"}}` and a bulk close
for another reason wakes none of its runs. Members keep the state the source reports (above): on a
closed case (`mitigated_watching`, `resolved`, `accepted_risk`) the read
answers `open_issue_count` 0 and counts the members still open at source in
`open_at_source_count`, shown on the case page as "Open at source" under a
case closed by decision. Rows closed before #2675 keep a null kind (no
back-fill: the history event says how they were closed).

**Issues fixed below every running version (#2047).** The same inventory read
hands the recompute every version the product runs (`case_versions.every_running_version`;
an asset with no version counts as `unknown`). A member whose own fixed version is
known and at or below every one of them (`cases.fixed_below_running`, every
per-platform fix included, every version comparable) leaves the active issues
with an `issue_closed` event carrying "fixed version at or below every version
the asset inventory shows running"; it stays in history. A new member settled
that way is not added, and a new upgrade group of the same product whose
members are all settled opens no case. The priority of the case is then
recomputed from the members left (`cases_store._rerank`, which may
relax). A case whose every member is settled resolves, kind `fixed`, evidence
"every issue of the case is fixed in a version at or below every version
running (asset inventory)": this is how an `@latest` case closes. A member
the read sees open with no known fixed version keeps the case open, to
validate, and also holds back the inventory resolution above: an unknown fix
or an unknown running version is never read as fixed.

**Nothing to upgrade (#2047).** A software signal whose fix would be
`upgrade:-/<product>@latest` and which names no CVE (subject or evidence), no
affected range and no fixed version (a vendor fix made service-side) opens no
case: `case_open.open_from_signal` parks it `to_validate` with outcome
`review` and the reason `NOTHING_TO_UPGRADE`.

**Assets per issue (#2047).** On the case page, an upgrade case issue whose
source names no host (an OpenCTI CVE on a product) lists the assets the
inventory shows running the product (`case_versions.attribute_assets`,
`assets_from: inventory`).
A filled list says where the product runs, not what the case is about (#6724):
once a visible issue names a device itself, `affected_assets` reads those issues
alone, so a filled one adds no device to the case and raises no `issue_count`,
`total`, `state_counts`, `to_act_on` or closing line. When no visible issue
names a device, the filled lists are the devices of the case (#2225). The page
and `agent_read` build their table from the same filled issues
(`with_running_assets`); the issues `get_ctem_case` serves are not filled. A
restricted issue is never filled and never read, so nothing is said of it.

**Read at opening, before the threat package.** The same check runs when
`case_open.open_from_signal` creates an upgrade case (no validation plan,
a known fixed version): the installed versions are read from the inventory
before any loop starts, so a case every asset already runs the fix of resolves
at once (`fixed`, reason "not affected at opening", the inventory evidence with
the asset count) and raises `ctem_case.resolved` instead of `ctem_case.opened`:
no threat package is drafted and no gate reaches a person. Below the fix,
unknown, uncomparable or `platform_unverified` keeps the case open and the
loop starts as before (doubt moves forward, #1606).

**On the case page.** An upgrade case draws a "Running versions" card
(`frontend/src/pages/xtm-one/ctem/CaseRunningVersions.tsx`) from
`running_versions`: one sentence with the distinct assets and versions, the
assets still below the fixed version and those on it or later (ICU plurals with
an `=0` branch), then a table of versions with their asset count, their status
against the fixed version and their sources as logos (an integration or a
product by its `ProviderLogo`; `sbom`, `csv`, `manual`, `api` and `agent:*`,
which carry no brand, by a glyph; the name in the tooltip and for screen
readers). With no fixed version the card says it is unknown and what was
checked; with no asset running the product it says the versions come from the
assets. Nothing on the page asks the user to type a version in the tech stack.
Per platform (slice 3 of #1572): when a row names a `platform` the table adds a
Platform column, and when the case carries `fixed_versions` a Fixed version
column (the row's own platform fix) and the line "Fixed version per platform:
Windows: 36.0 and macOS: 37.0"; the totals then read "below / on the fixed
version of their platform". A row whose `status_reason` is "fix not known for
this platform" reads that status, never "Cannot be compared" alone; a
`platform_unverified` answer says the generic fix names no platform while the
assets run several, and `assets_fix_not_known_for_platform` is counted in its
own line. `assets_multi_version` above 0 adds the line that those assets are
counted in each of their rows, so the row sum above the asset count reads as
explained. A single-platform answer draws the card as before.

### 4.3 Recompute

- Cases are inferred, never refreshed by hand: the UI has no Recompute button
  (Sam, 22 Nov 2026). The recompute stays automatic, and a person may ask for a
  check of one open case (Sam, 30 Dec 2026, section 4.3.1). The recompute runs by itself on three paths
  (`services/ctem/cases/cases_refresh.py`), rules only, no model call, no run, no quota:
  - the scheduler tick, once per `cases_recompute.interval_minutes` of the
    organization profile (default 15, minimum 5, a Redis slot
    `ctem:cases:recompute-pass:<vertical>`), as the run-as users of the CTEM loop
    fleet's enabled automations, else each user who opened Cases in the last 14
    days (newest 20), each with their own stored credentials; one identity
    failing never stops the others;
  - the page open: `GET /ctem-cases` starts a background recompute for a viewer
    whose last one is older than the interval (the same one-per-minute slot);
    the list re-reads on the `ctem_case_update` frame, in place, no toast; a
    burst of frames (a case-opening drain) is coalesced: the first frame after
    a quiet window re-reads at once, the rest of the window ends with one
    re-read of the list and of the open case pages it named, so a tab reads
    the list at most once per 5 s window (`frontend/src/lib/case-refresh-coalescer.ts`, #2092);
  - events: an OpenAEV or OpenCTI delivery that already moves a case (s.9bis,
    `openaev_events`) keeps doing so between passes.
  Every recompute records its freshness (`freshness` on the list answer:
  `updated_at`, and `missing` with `missing_at` while a product did not answer);
  the list header shows "Updated 4 min ago" (exact time on hover) and, after an
  outage, a muted line "OpenAEV did not answer at 13:40, cases unchanged." with
  a link to the integrations. An outage is a product failure only (#1852): a
  recompute identity whose token a product rejected (`rejected`) or that has no
  credentials for it (`not_connected`) writes nothing on that shared line, so a
  scheduled-pass identity never shows an outage to a viewer whose own read
  answered.
  A module that is not connected on the platform is no failure at all (#7338,
  `module_account.module_connected`): the read names it in `SourceRead.absent`,
  never in `missing`, and the recompute applies the modules present and answers
  `not_connected`. The members of an absent module are neither read nor closed,
  and a case holding an open one never relaxes its severity, so a module
  disconnected by accident closes nothing. The list view is `complete` and names
  it in `products_not_connected`; the case names it in `sources_disconnected`.
- One recompute at a time per organization and vertical, across pods (#1953):
  every path takes the Redis lock `ctem:cases:recompute-lock:<org>:<vertical>`
  (10 min TTL, released by its holder only) in `recompute_as`; a recompute that
  finds it held reads and writes nothing and answers `busy` (the scheduled pass
  counts it skipped, the page open retries at the next open, `POST /recompute`
  answers 409). Its write phase reads nothing remote: the scope gate's OpenCRQ
  scenarios, fallback reader and inventory links are read before the first
  signal row is written (`scope_gate_store.prepare_system_reads`), and a
  transaction-local `lock_timeout` of 5 s makes a row another writer holds (a
  case delete) fail the pass fast; the next pass retries.
- Every failed source read (#1852) records why per product
  (`SourceRead.reasons`): `rejected` (401, 403, AUTH_REQUIRED, Forbidden),
  `too_large` (too_many_clauses, DATABASE_ERROR), `timeout`, `not_connected`
  (no credentials for the reader), `unavailable` (anything else). The viewer
  view caches it (an older cache reads `unavailable`); its log lines name the
  user id, and the read binds `ctem_read_user_id` / `ctem_read_provider` and
  drops the integration fields an earlier token resolution left on the log
  context.
- A recompute never builds a case (#1529). The two ways into a case are a signal
  the scope gate kept (`case_open.open_from_signal`) and a split by a
  person or an agent (`create_manual_case`, `create_ctem_case`);
  `tests/test_ctem_case_creation_paths.py` holds it. Two named exceptions sit
  outside them: the demo copy (`case_demo.clone_case`, #3475) and the
  subject case of a PIR desk draft or rule that names no threat
  (`pir_desk_case_fold.open_subject_case`, #5122), which has no signal to gate. Each source issue whose fix
  no case holds is recorded as one signal (`services/ctem/cases/source_signals.py`,
  intake `listener`, recorder `system`), idempotent on source, external id and
  fix key: an OpenCTI vulnerability on inventory software is `new_vulnerability`,
  an OpenAEV CVE finding on an asset is `proven_exploitable`. The signal carries
  the fix in `evidence.case_fix`, so `open_from_signal` opens or joins the case
  of that remediation key (one fix, one case, as before). The issue is a member
  of that case and so is its signal. An issue joining an existing case records
  its signal too, joined to the case (`join_case`). A signal the gate keeps out
  (watchlist, to validate, discarded) stays a signal on the Signals page and
  opens no case. The recompute keeps member upkeep only: add, resolve and reopen
  members, the inventory-fixed and not-affected rules. A source signal is as
  visible as its issue (`cases_view.source_signal_members`). A merge moves
  the merged case's signals to the survivor.
- A person opens a case by hand (#7337), with no model and no source needed, so it works in Community Edition.
  `POST /api/v1/ctem-cases` (decide right, a reason required) takes either `signal_ids` (100 at most) or a `title`
  with `severity`, `asset_ids` (50 at most) and an owner. Both go through `open_from_signal(by=PersonChoice)`
  (`services/ctem/cases/manual_opening.py`): one case per fix, an open case of the same fix is joined. A title is
  first recorded as a manual signal (`source_provider: manual`, fix key `manual:person/<digest>` of the title and
  assets), since a case with no signal is visible to nobody; the same title on the same assets is one case, and a new
  one once that case is closed.
  - The choice wins over what holds a sighting back on a judgement: a declared drift, nothing to upgrade, a fix
    already resolved, settled or decided, the opening budget. Three stops stay, each with its code: a paused opening
    (409 `case_opening_paused`), an accepted risk (`accepted_risk`), assets that do not run the case's product
    (`asset_not_running_product`). A signal already in a case answers `already_in_case`. From signals, each is listed
    in `refused` and the others still open.
  - The decision record keeps the gate's outcome under `opened_by_person` (who, when, why, the previous state and
    reason) with `reason_code: opened_by_person`, or `joined_by_person` when the case was already open
    (`person_choice.opened_by_person` covers both); the history rows carry the person and the reason. With no owner
    chosen, the routing rules give one, else the person who opened the case owns it.
  - No later pass takes the choice back. A sighting never decides a `case_opened` signal again, and the passes that
    close on a judgement (the daily rescope, a drift declared since, the unaffected sweep, a retired asset, the policy
    backfill) propose the close of a case holding such a signal instead of closing it
    (`person_choice.any_opened_by_person`).
  - `POST /api/v1/ctem-cases/preview` runs the same opening and rolls it back, so what it announces is what the
    opening does: the cases created (no id) or joined, and the refused signals.
- `POST /api/v1/ctem-cases/recompute` stays as an INTERNAL route for agents and
  administrators (no screen calls it): any user, one per minute per user
  (`services/ctem/cases/cases_source.py`). Every path reads OpenCTI and OpenAEV with the
  identity's own credentials and MERGES into the shared cases (#11613): what the
  caller sees open is added or reopened; a member is closed only when the
  caller can still read it by id and it is no longer open; a member the
  caller cannot see is left as it is, so a narrower view never closes or
  shrinks a case. A read that hit its cap closes nothing. A product
  that cannot answer makes it write nothing (`applied: false`, the product in
  `missing`): an outage never resolves a case.
- Accepted risk expiry runs on the scheduler tick (`expire_acceptances`),
  no model call, not gated on AI. A case with nothing left open resolves then
  (#6841).
- For each key: an existing case gets the new members the caller sees (history
  `issue_added`, the member id only); a new key creates a case in "needs
  attention"; a case whose members are all closed is moved to "resolved" with
  the system evidence "every member issue closed at source" (history line). One
  in "accepted risk" moves too, and its accepted risk ends, once all that risk
  covers is proven fixed (#6841,
  [ctem-accepted-risks.md](ctem-accepted-risks.md#when-the-flaw-is-fixed-6841)).
- A resolved case whose issues return is reopened ("needs attention") with a
  history line "reopened: issues open again at source". A case a person, an
  agent or a gate resolved (its newest `resolved` transition carries evidence
  other than the two recompute writes, a gate answered not exploitable for
  example) holds while its issues stay as they were (#1646): recompute reopens
  it only on a changed issue (a new member, a member that closed and came
  back, a moved fixed version), with the history line "reopened: issues
  changed since the closure decision (<the closure evidence>)".
- State, owner, a chosen due date and notes are never written by recompute. A
  due date nobody chose follows the SLA (section 6, "Due date").
- Every case a recompute writes is worked by the loop (#1206): a new case
  raises `ctem_case.opened`, a reopen `ctem_case.reopened`, a resolve
  `ctem_case.resolved`, collected in `pending_events.PendingEvents` and
  published after the commit with the loop's stable event ids, so the fleets'
  case listeners start a run on a reader case exactly as on a signal case. A
  recompute that changes nothing raises nothing. The opening writes an
  `announced` case event; a manual split announces its new case the same way.
- Severity and SLA of a reader case (#1206): an open case takes the scope gate
  severity of the priority of the issues the read sees (critical P1 24 h, high
  P2 72 h, medium and low P3 30 days, `DEFAULT_SLA_HOURS`); a more urgent read
  escalates it and pulls the SLA earlier, a less urgent one never relaxes it.
- Backfill (#1206): the scheduled case sweep (`announce_unannounced`) raises
  `ctem_case.opened` once for every open case that holds neither an
  `announced` event nor a `created` event from a signal (the cases written
  before #1206), at most 200 per pass, and records `announced`, so it never
  repeats. No migration.
- Patch case title (#5640): after a merge, a joining signal or a per-device
  fold, a CVE patch case whose title a rule wrote (`Patch CVE-...`,
  `Patch <N> CVEs`) is retitled from what it holds
  (`patch_case_title.retitle_patch_case`): up to three CVEs listed
  (`Patch CVE-A and CVE-B`), past that counted with the product, then
  `on <host>` for one device or `on <N> devices`; one `title` event by
  `system`, and its open decisions follow
  (`decision_titles.refresh_open_decisions`). `update_ctem_case` `title`
  (with a `reason`) sets a title: a `title` event, old to new, and the open
  decisions retitled. Its words are kept.
- New-asset title (#6700, `exposure_title`): a new asset is a reason to look,
  never an exposure by itself. A `surface_drift` case opened on one (OpenAEV
  `asset_created`, a `new_host` answering on nothing, an unknown runZero asset) is
  titled on the asset name and on what was read:

  | Read | Title |
  |---|---|
  | nothing open (`awaits_open_port` or `records_no_exposure`) | `Check new host <name>: no open port seen yet` |
  | a port an active check read open | `Close the exposure of <name>: 443/tcp open` |
  | an exposure a conclusive check proved, passive or not (`proves_exposure`, the rule of the case page), no port an active check read | `Close the exposure of <name>` |
  | a port only a passive source reported, or an exposure only an inconclusive check reported | `Check new host <name>: 443/tcp reported, not confirmed by an active check` |

  A host a source saw answering, a new port and a TLS change keep the general title.
  `record_validation` retitles on a `failed` check (`open_ports` on the entry: the
  port `control.ports` names, when it names one); the sweep's last step `titles`
  (`retitle_open_drift_cases`, count `exposures_retitled`) retitles the open cases of
  before and those a port finding reached. Only a platform title is replaced: built
  again from the signal, or written by this module's own `title` event. A title
  someone set, and those of `case_drift_declared`, are kept.
- Device count of any title (#6683, `case_title_count`): a final
  `on <N> devices` follows the case, whoever wrote the title and whatever the
  remediation kind: `asset_count`, or `open_asset_count` on a coverage case.
  `follow_devices` runs on a join, a merge and a split; the sweep's last step
  `titles` (`recount_open_titles`, 200 cases per pass, resumed by a cursor)
  picks up what the inventory changed since. Only the number is written
  (`on 1 device`, `on 2 devices`), with one `title` event by `system`. Kept: a
  title that ends another way (`on 11 laptops` may name a part of the case), a
  case with no device, and any title while the inventory or the assets of a
  product's member could not be read (`CaseDevices.countable`).
- `update_ctem_case` refuses a `title` that counts more devices than the case can
  hold (#6683, `too_many_devices`): a number right after `on`, `across` or `for`
  with a device noun within three words. The case is given every device an
  ambiguous name may stand for and the hosts its evidence names outside the
  inventory; nothing is refused when it lists no device or could not all be read.
  The answer of an accepted title says what the case holds (`case_devices`).
- Manual merge: the surviving case lists the merged keys; recompute maps all
  of them to it. Merges that share a case run one after the other (section 5,
  #7243). An accepted survivor takes only what its acceptance covers
  (`ctem-accepted-risks.md`, #6726). The merged-away case's work ends with it (#4379): its open
  work items (decision cards included), the items waiting on them and its
  armed timers are cancelled through `case_delete.cancel_case_work`
  with a result naming the survivor, whose own loop decides again; no
  decision is counted, and the gate each waited on ends as `cancelled` (#7441). A person's merge (`actor_kind="user"`, the API)
  cancels an item a run holds too; an agent's or the loop's merge leaves it
  to its run. A card waiting for a person
  that names the merged-away case in its payload only (a PIR desk draft or
  rule card, `ctem_case_ids` / `ctem_case_id`) is handed to the survivor
  instead: re-pointed, kept open, a note naming the merge (#5672). The
  survivor takes the most urgent severity of itself and the merged cases,
  with the earliest `sla_due_at` among the cases holding it, and the earliest
  due date of the merged cases when it has none; it never relaxes, and one
  `note` event records what it took (#5690). A merged case scoped
  `proven not affected` gives none of them (#6450, `merge_cases` and
  `_fold_keeping_urgency`): its P1 is only the default of its trigger; one
  scoped `proven affected`, `unproven` or not at all still raises. The scoping
  events a merge moves (verdict note, `relevance`, `exposure_read`) are marked
  `merged:<case id>` in `from_value`, and `case_scoping_origin` holds the
  one rule every verdict read uses: the survivor's own newest verdict, whatever
  the merged cases said and when; a survivor with none takes the newest verdict
  of a merged case, never a `proven not affected` one (it then has no verdict
  until its loop scopes it). The history shows a moved verdict as `From a case
  merged into this one: ...` with its `merged_from`. The boot repair
  `merge_urgency_repair` puts back, once, the priority, SLA and due date
  the merge note says an open case had, only when the values are still the ones
  the merge gave, no later merge, split or more urgent signal happened, and the
  stored tool calls show every merged case was `proven not affected`; any other
  case is left and counted. Manual
  split: the user picks member issues; the new case pins those issue ids;
  recompute keeps them there while they stay open. The signals of the moved
  issues move with them (`CtemSignal.case_id` and their `signal:<id>`
  members), and the new case takes the fix keys those signals name that no
  member left behind carries; the source keeps only the keys its remaining
  members carry (#5672). A source left with no open member is folded into the
  new case in the same transaction (the merge path, a `merge` event with the
  reason `SPLIT_FOLD_REASON`), so an emptied case never stays open with a
  P1, an SLA or decisions, and never takes a new signal. The boot repair
  `run_split_fold_repair` folds, once, the open cases a split emptied before
  the fix (no open member, or only signals that joined after the split).
  The new case takes a severity (#5690): the priority of the moved members
  as the splitter reads them, else the most urgent severity of the origin
  cases, with the earliest origin SLA of that severity (else now plus its
  default SLA hours) and a due date; a source that keeps open members is
  re-ranked from what it keeps. The boot repair `run_priority_fill_repair`
  gives, once, every open case with no severity the one of its open signal
  members or of the cases whose `split` events name it, with an SLA counted
  from its creation and a `note` event (idempotent).
- Split inheritance (#3111, `services/ctem/cases/case_split_inherit.py`): unless the
  caller passes `inherit=false` (`create_ctem_case`, `POST /ctem-cases/split`),
  the new case inherits the loop context of the cases its issues leave, read as
  the case page reads it: the threat package (its newest `threat_package` event
  with the newest `ctem.analyst_review` gate, so an approved package stays
  approved and `verify_package` accepts its live Grouping page on the new case),
  the validation scenario, the treatment plan, the `risk` history, the `tickets`
  (the ticket sync finds them) and the `validations` with `validation_plan`. One
  source case: every part it holds is copied. Several: a part is copied only
  when every source holds the same value, else it is listed under
  `not_inherited`. The copies are new events of the new case written by the
  splitter in the order of the originals, then one `note` naming the source
  cases and the parts; the source cases are left unchanged. When a source
  folds into the new case (#5672), its own events move with the merge, so the
  event parts (package, gate, scenario, plan, risk) are not copied a second
  time; tickets and validations still are. The tool answer
  carries `inheritance` {`inherit`, `from_cases`, `inherited`, `not_inherited`}.

#### 4.3.1 A check a person asks for (#7377)

"Check now", beside the next check on the page of an open case, starts a check of that one case
(`POST /ctem-cases/{id}/check`, the right of any other case change). It is the loop's own ask
(`loop_requests.request_loop(check=True)`: a `loop_requested` row to `check`, whose actor is the person)
with its own event, `ctem_case.check_requested`, heard by the "Case check requested" automation of the
fleet that owns the case.

- **When it is refused.** A closed case, a check still running, any request within 10 minutes, no active
  fleet, or a fleet with no enabled automation on the event (a fork made before it): 409, and the button is
  disabled with that reason (`check.unavailable` of the case read).
- **What it may do** is held at the dispatch of every tool call (`services/run_limits.py`,
  `ctem/cases/case_check_limit.py`), never by the prompt. The limit is bound from the event that started the
  run and stored in the payload of each background task it spawns. Reads run. Writes are refused except: the
  result, notes, side findings and close of its own case, one new decision card, the hand-over to the loop.
  No simulation, ticket, message, production change or timer. An MCP or custom tool that writes is refused.
- **What it reads.** On a control case the platform reads the control live when the run starts, past the kept
  answer (`source_control_reads.read_source(fresh=True)`). The run then reads the open devices and records
  them with `update_ctem_case` `check_result`, whose `read_at` must be after the ask; a failed read carries no
  device. A close is refused until that read covers every open device of the case and finds none open.
- **The planned next check** is never written by a check, since it arms and cancels no timer: it stands when the
  run fails or is cut. Closing the case cancels it (`close_cancel.cancel_on_close`).
- **What comes next.** `request_loop` from a check is exempt from the 10-minute window, once per check: the
  normal loop goes on under its usual approvals.
- **What the page shows** (`check.last`): running, read or failed. A run that ends without a result is recorded
  failed, and one that never answers reads as failed after 30 minutes. The platform's facts come first (date,
  source, compact counts with the exact numbers on hover), then the summary of the agent through the header guard
  (`case-header-text.ts`: no id, no tool name). Two lines at most, one from 1440 px, where the header keeps
  to 140 px from the back link to the first block (`tests_e2e/entity-header-budget.spec.ts`): the facts run under
  the buttons at full width and the result ends their second row when it has room. The next check beside the
  button keeps to two lines and shrinks to 320 px before it takes a row of its own, its "after SLA" cue outside
  the cut; the Validation card draws its whole sentence. "Read more" opens the rest of either.
  The History shows the sentence of a `case_check` row through the same guard, never its stored record.

## 5. Model (additive, reversible migration)

| Table | Columns |
|---|---|
| `ctem_cases` | id, organization_id, vertical, title, remediation_kind (`upgrade` / `patch` / `config` / `course_of_action` / `manual`), remediation_label, product_label, fixed_version, keys (list), pinned_issues, state, owner_user_id, due_at, accepted_reason, accepted_until, state_since, created_at, updated_at |
| `ctem_case_issues` | case_id, source (`opencti` / `openaev`), external_id, open |
| `ctem_case_events` | case_id, at, actor (user id or agent id, or `system`), kind (`created`, `state`, `owner`, `due`, `issue_added`, `issue_closed`, `issue_reopened`, `merge`, `split`, `note`, `versions` (#1694)), issue (member id, else null), from, to, reason, evidence |

No source content is stored (#11613): priority, counts, scores, assets, primary
assets and names are computed per viewer at read time (principle 8).

Merges are serialised (#7243). `keys`, `pinned_issues` and `tickets` are written
back whole, so a writer that read them before another one committed would erase
what that one added. `merge_cases` therefore locks the survivor and the merged
cases first and reads them under the lock (`case_locks.locked_cases`:
`FOR UPDATE` in id order, so two merges never wait for each other in a circle):

- two merges into one survivor: the second waits, then adds to what the first
  committed; both sets of keys, tickets and pinned issues are kept;
- one case merged into two survivors: the first takes it, the second is refused
  (the case is unknown by then);
- a lock not obtained within `CASE_LOCK_TIMEOUT` changes nothing: the tool and
  `POST /ctem-cases/merge` (409) answer the same `Busy ... Retry` as any other
  case write. A sweep's fold is skipped, in its savepoint, and taken by the next
  sweep. The bound covers that read alone: the later waits of the transaction
  keep the limit they had.

The other writes of `keys` follow the same rule: a signal joining a case
(`open_cases.add_keys`), a sweep re-keying a case with nothing folded into it
(`case_locks.held_for_rekey`) and a split, which locks its source cases. A signal whose case
was merged away while it waited joins the survivor; one whose case was closed
meanwhile is looked up again and never linked to the closed case.

The downgrade drops the three tables; nothing else changes.

Migration `ctemscope11613` (#11613) deletes the cases written before it
(built from one user's view and readable by all; the next recompute rebuilds
them), drops the content columns and adds `ctem_case_events.issue`. Its
downgrade deletes the shared rows and restores the columns.

## 6. States

```
           +--------------------+
  new ---> |  needs attention   | <--------------------------+
           +--------------------+                            |
              |  start (owner set)          expiry passed /  |
              v                             issues reappear  |
           +--------------------+                            |
           |    in progress     |                            |
           +--------------------+                            |
              |  resolve (evidence)        |  accept risk    |
              v                            v                 |
           +----------+          +-----------------------+   |
           | resolved |          |     accepted risk     |---+
           +----------+          +-----------------------+
```

| Transition | Requires | Who |
|---|---|---|
| any -> in progress | an owner | user, agent |
| any -> resolved | evidence: every member closed at source (system) or a reason with a reference (ticket, change, validation run) | system, user; an agent only with a reference |
| any -> accepted risk | owner, reason, end date (90 days by default, a later one or none when a person says so, #6744) | user; an agent or the platform only applying a gate decision of the case a person answered with an accept (#6001), written as that person with the person's words, the decision named in the history |
| accepted risk -> accepted risk | a person's answered accept that changes the reason or the expiry date (#6001, #5966); `state_since` kept | user; an agent applying that answered decision |
| accepted risk -> needs attention | expiry passed with something still open (system) or a user | system, user |
| accepted risk -> resolved | all the accepted risk covers proven fixed; the entry ends with it (#6841) | system |
| resolved -> accepted risk | the flaw is back before the end date, with no new fact, on an entry the system ended as fixed (#6841) | system |
| resolved -> needs attention | member issues open again (system) or a user | system, user |

Priority comes from the prioritization policy of #11543 (KEV always in, CVSS and
EPSS thresholds, internet exposure, primary asset criticality). Without a policy
the priority is computed from KEV, max CVSS and max EPSS with the platform
defaults, labelled "default policy" in the case.

Due date (#6869, `case_due`): the date a person or an agent chose, else the
SLA (`DEFAULT_SLA_HOURS`: P1 24 h, P2 72 h, P3 30 days, or the hours of the
decision record). `due_set_by` holds who chose it, null while it follows the
SLA: the history cannot say it, since a merge brings in the `due` events of
another case and a split takes the date without its event. Confirming the date
shown chooses it too.

- `move_sla` is the only writer of an SLA that moves (a more urgent read, a
  re-rank after issues leave, a split, a merge, a fold, a joining signal, more
  ports read open). The due date goes with it unless it was
  chosen, a `sla_breached_at` older than the new SLA is cleared so the new SLA
  can breach, and one `sla` history line holds the old and new dates (a merge
  says it in its priority note). That line is not activity: a stalled case
  stays stalled.
- Every reader shows `due_at` as served (`due_of`), with `due_source` `chosen`
  or `sla`. An open case is overdue once the earlier of its SLA and a chosen
  date has passed (`deadline_of`, `caseDeadline` in the frontend): a later
  chosen date is shown and never hides an SLA breach. A provisional SLA (#4312)
  never counts.
- A split never takes an SLA already past at its creation (#6024): it gets its
  own, also when its emptied source folds into it.
- One sweep raises at most `SLA_BREACHES_PER_SWEEP` (25) breaches, the most
  urgent first, each with an event id of its SLA date.

"Overdue" and "Accepted risk expiring in 14 days" are computed, never stored.

### By hand, from the case page (#7345)

A person with the decide right takes a case to its end on its page, with no fleet, model or module. The forms
(`CaseByHandDialogs.tsx`) use the routes and the state rules above; `case-actions.ts` says which one a state takes.

- **Case update.** `PATCH /ctem-cases/{id}` and `POST /ctem-cases/bulk` refuse a field they do not know (422, the
  field named), never drop it behind a 200.
- **Fixed version.** `fixed_version`, `fixed_version_source` (required with it) and `fixed_version_product` (the case's
  own when absent), on one case only (`services/ctem/cases/person_fix.py`). It is written where a source's fix is, so
  every reading compares the devices with it, and open decisions filed on the former version are flagged as on any
  retarget. A version a source named is never replaced; recording again corrects the person's own. The case read
  carries `fixed_version_entry`: `refusal` (`not_by_version`, `closed`, `named_by_source`, or null), the person's
  record from its `fixed_version` history event, and `named_by_sources`. A refused version answers 422 with `detail`
  `{code, message, fix}` (`person_fix.refused_detail`): the form words the `code` on the version field.
- **Validation.** The form sends `evidence_type` `remediation` for "The fix is installed" and `validation` for "The test
  passed". A passing test on a patch or upgrade case stays not conclusive and the reference keeps
  `not_conclusive_reason`, with the field to send next; the history event says only why.
- **Without a fleet.** Where AI is off for everyone or not licensed (`useLoopOff`), no line says that a fleet or a check is
  missing: "Waits on" gives the person's next step.
- **History.** A reason the platform wrote under a person's name is never shown as their words
  (`ctem-case-audit.personReason`, `case-events.validationReasonText`). `cases_view.plain_reason` removes the issue numbers the platform wrote in its own sentences.

## 7. Screens

### 7.0 Shared visual language (UX round 1 B4, B5, B7; round 2 B1)

- **One colour per state and per priority, everywhere** (board, list badge,
  case page, widget, signal state of the loop trace), through the shared
  `ToneBadge` (`components/ui/tone-badge.tsx`), the hot hues of Work items and
  Tasks, drawn in the single chip style of the DS `Chip` since design system
  1.13.0 (30% fill, default label, 1px inset hairline in the hue; #1595) (Sam,
  22 Nov 2026, #1267): states needs attention orange, in progress blue,
  mitigated, watching yellow with the DS `eye` icon inside the badge, resolved
  green, accepted risk neutral; priorities critical red, high orange, medium
  yellow, low green; loop severity P1 red, P2 orange, P3 yellow. Each tone is a
  /10 wash of the hue, an edge and a label in its `-tertiary` token (4.5:1 text,
  3:1 edge on every elevation surface in both themes, guard
  `tests_unit/tone-badge-contrast.test.ts`). No CTEM page draws a state,
  priority, severity or signal state with the DS `Chip`, a tone map typed other
  than `HotTone`, or a `Badge` coloured from the feedback tokens (guard
  `tests_unit/ctem-tone-badge-guard.test.ts`; the stage assessment "Out of
  date" badge is an orange `ToneBadge`). Counts bar segments take the same
  hue (needs attention `feedback-warning-primary`, in progress
  `feedback-info-primary`, mitigated `feedback-alert-primary`, resolved
  `feedback-success-primary`, accepted risk `feedback-neutral-primary`). AI purple is never used on Cases (it is the AI
  colour only): primary assets are a `neutral` Chip with the shield icon.
- **Owners** are the DS `Avatar` (initials, name in its tooltip); unassigned
  reads "Unassigned" in secondary text, never a warning colour.
- **Period switch**: the shared `SegmentedFilter` (`size="sm"`, radio). One
  period per page: the board's switch drives every period figure of the page.
- **Ageing bar** carries age bands only, one blue ramp from the DS palette,
  each band >= 3:1 against the surface it is drawn on, the board column, in
  both themes, 2 px surface gaps between bands so neighbours need no
  contrast with each other. The column surface is fixed per theme (round 2
  B1): dark, the column is layer 2 `#13213e` inside the layer 1 card; light,
  the column is `#ffffff` (layer 1) with the `border-subtle` outline, never
  the `#f4f4f6` layer 2 tint, on which the lightest band fell to 2.77:1.
  Ratios measured on those surfaces:

  | Band | Dark token (ratio on column #13213e) | Light token (ratio on column #ffffff) |
  |---|---|---|
  | 0-7 d | `--blue-700` #0079a8 (3.27:1) | `--blue-600` #009edb (3.04:1) |
  | 8-30 d | `--blue-600` #009edb (5.26:1) | `--blue-700` #0079a8 (4.88:1) |
  | 31-90 d | `--blue-400` #42caff (8.46:1) | `--blue-800` #005575 (8.22:1) |
  | > 90 d | `--blue-200` #a8e7ff (11.82:1) | `--darkblue-700` #0015a8 (12.55:1) |

  Older reads stronger in both themes. **Overdue is not a band**: it is a
  separate line under the bar (error icon in `feedback-error-primary` +
  "<n> overdue" in `text-feedback-error-tertiary`, which holds 4.5:1 on the
  dark column where the error primary measures 4.26:1, LIBRARY-FEEDBACK F48),
  because an overdue case can sit in any age band. The column surface and both
  line colours are held by `frontend/tests_unit/ctem-cases-board-contrast.test.ts`.
- **Counts**: compact in prose and headers (`formatCompactNumber`: "1.3K open
  issues in 61 cases"), the exact figure in the tooltip and in table cells;
  state counts under 10,000 are exact.
- **Focus**: every row, card and link takes the DS focus ring (`ring-focus`),
  never a coloured left bar.
- **Control heights (round 2 B2)**: one height per toolbar row. Table
  toolbars (search, Filters, clear, TotalChip, Columns, page size, CSV) and
  the bulk action row are all 32 px (DS `size="sm"`); page header actions
  (list and case page) are the DS `Button` default, 36 px, `IconButton`
  default for More.
- **Sorting (round 2 B3)**: every data table here is sortable on its value
  columns through the `DataTable` header (`aria-sort`, arrow on the active
  column, a neutral sort glyph on the others); the sort is kept in the URL
  (`?sort=priority&dir=desc`) with the filters, so a shared link and Back
  restore it. Default sorts are named per table in 7.2 and 7.3.
- **Locale (round 2 B6)**: every string of these screens, table headers,
  Chips, dates (`Intl.DateTimeFormat`, day and short month), totals, page
  size and pager included, comes from the i18n catalogs; the width proofs of
  7.2 are rendered fully translated in fr and ja, not over English labels.
- **Actors**: a person is the DS `Avatar` (initials); the system and the
  agents are an icon in the same 24 px circle (system: monitor, agent: robot)
  with their name in the tooltip, never initials such as "SY" (round 2 A4).
  Notices carry the DS info `Icon`, never a typed "i" (round 2 A3).

### 7.1 Mobilization stage page: the Cases board (signature viz)

Built in S5c of #11545 (`frontend/src/pages/xtm-one/ctem/CasesBoard.tsx`,
figures in `ctem/cases-board.ts`). As built: the inflow line counts the cases
now in a state that entered it in the period (`state_since`), since the API
returns no transition counts yet; the resolved-column median and the footer
links wait for that read. Bulk actions go through `POST /ctem-cases/bulk`
(each case checked alone, refused ones named with their rule), Merge through
`POST /ctem-cases/merge` (survivor keeps state, owner and due date, takes the
keys, members and history), Split from the case page's issue selection
through `POST /ctem-cases/split`.

Placed inside the real `CtemStageDetail` page (B8): `EntityPageHeader`
(back link, posture gauge, "Mobilization", methodology, badges, owner
agent), `ScorePair`, `CompanyContextNotice`, then the Cases board full width,
then the existing AI assessment and facts grid unchanged.

- **Flow strip** (UX decision Q2: a flow strip, not a Kanban; a Kanban
  duplicates the list and drag would bypass the owner, evidence and expiry
  rules): one column per case state (five since #857), on one row from xl
  (`BOARD_GRID`, held equal to the state count by
  `tests_unit/ctem-cases-board-grid.test.ts`), stacked below, never an
  orphan column; each a header with the state Chip, the exact
  count and, for the two open states, the ageing bar with its legend and the
  overdue line.
- **Transitions** of the period ("+14 started", "+22 resolved", "+3 risk
  accepted", "+2 reopened") are never lost (B6, round 3 B1): at every width
  each transition is the first line of the column it flows into ("+14 started
  in 30 d" heads In progress, "+3 risk accepted in 30 d" heads Accepted
  risk); at >= 1440 the arrows between the open columns repeat the two flows
  of the main path; from 1280 the five columns share one row, below it they
  stack in one column (#857 UX round 1 B2: the 2 x 2 left Accepted risk
  alone on a row).
  Every column carries that inflow line, Needs
  attention included ("+18 new in 30 d, +2 reopened"), at a fixed one-line
  height, so the state Chips sit on the same baseline across the row
  (round 2 B7); a period with no inflow reads "No new case in
  30 d", never an empty gap.
- **Top cases** under each open column: the three highest-priority cases
  (title on one line with ellipsis and its full text in the tooltip, priority
  Chip, issue count, primary asset Chip, owner Avatar or "Unassigned", age),
  each a link to its page.
- **Resolved** column: cases resolved in the period, the median time to
  resolve, and the issues they closed ("22 cases, 412 issues closed"; the
  list's Resolved tab says "All time" next to its count, so the two figures
  never read as one, A1). The column header carries no period label: the
  inflow line already names it (round 2 A5).
- **Accepted risk** column: the next expiries with their date; one expiring
  within 14 days carries the `medium` "Expires in 6 d" Chip, and the column
  header says "<n> expire in 14 days" (A2).
- Card header: "Cases", "1.3K open issues in 61 cases" (exact in tooltip),
  period `SegmentedFilter` 7 / 30 / 90 d, "View all cases" (filled primary,
  right end). Footer: last grouping time and sources, "No known fix: 96
  issues" link, "Recommended actions" link.
- States of the card: loading (skeleton of the strip at its final height),
  section read error (inline error with Retry, the rest of the page loads),
  no source configured (setup row: "Add your tech stack" to Settings >
  Organization and "Connect OpenAEV" to Integrations, A9), data but no open
  case ("No open case", then what keeps the signals out of a case, #7336: see
  the list's empty state; the green mark only when signals were received and
  none is held or waiting). It is drawn only when every product
  answered: when the list carries `details_unavailable`, the line names the
  products instead ("OpenAEV could not be read, so open exposures there may
  be missing.") with a warning icon (#12139). The API sends product ids
  ("openaev"); the line shows their display names (CTEM_PRODUCT_INFO) and
  agrees the verb through an ICU plural on the product count. With
  `details_unavailable_reasons` (#1852) each product says why in plain words,
  never as a missing right: "OpenCTI rejected your sign-in token", "could not
  answer because the query was too large", "did not answer in time", "No
  OpenCTI connection could be used for this read"; a product with no known
  reason keeps the plural sentence.

### 7.2 Cases list `/ctem/cases`

- Page header (`CtemPageHeader`): title "Cases" alone, like Agents, Fleets
  or Work items (no eyebrow: the left menu group already says CTEM; no back
  link); its action slot holds only the quiet freshness line of s.4.3, never a
  refresh button. Export CSV is in the table toolbar. The totals live in the
  table toolbar's `TotalChip`, not in the title row.
- One full list, no state tabs and no "Act on this first" band (#1503):
  quick filter chips above the table (`QuickFilterChips`), each with its
  count and in the URL: the scope (`?state=`: Open by default, Waiting for
  decision, Closed, All) and the toggles (`?c_quick=`: Mine, Unassigned, Overdue,
  Critical and high; never `c_q`, the table's own search key under its `c_`
  prefix, #3319: a link that still carries the toggles in `c_q` is moved to
  `c_quick` once). Every open case says what it waits on, never "-" (the "Waits
  on" column, #7226): `waits_on` on each list row, on the case page and on
  `get_ctem_case`, `{kind, facet, at, by?, gate?, ticket?}`, one reading on the
  server (`services/ctem/reporting/case_waits.py`) that the list, the Kanban card, the
  filter, the sort and the case page draw without deriving anything. First match
  wins: `decision` (a gate or an open decision card, in any open state: the
  person, else "A decision"), `read` (an agent read), `loop` (a loop run or a
  background task it spawned: "Loop at work"), `check` (the armed reminder),
  `ticket` (an open ticket by its key), `stalled`, `queued` or `spent` (the
  catch-up place), then `none` ("No next check", warning tone), or `unknown` when
  the store could not be read. The date of a `ticket` is the end of its follow-up
  window, not an armed check: the wording says that no check is scheduled. The
  cards and the runs are read by the stall sweep's own conditions
  (`case_stall.open_cards`, `working_runs`), plus the cards the case page
  lists under another key (#5740), in a fixed number of statements for a page of
  rows, never one per case. A card is counted without the viewer's visibility: the
  row says that a decision is waiting, never its title. `facet` is the filter's one
  value per case: `person`, `agent`, `time`, `ticket` or `nobody`.
  `waiting_on` stays the newest unanswered waiting gate
  (`case_audit.open_wait`), who and since when. One derivation
  of who (#2452): `waiting_on.by` is the person the gate names (a user id),
  else the case owner, the person accountable for the case (the gate's decision
  item goes to the CTEM deciders, `access.gate_recipient`, who the owner
  may not be); owned and unowned cases read alike, and "A decision" is left only for a case with no owner, which the case
  sweep no longer leaves open (`case_owner.backfill_owners`).
  A case the loop deferred on a reminder says when the loop looks again and for
  what (#4309): `next_check` on each list row and on the case read,
  `{kind: "time", due_at, action, after_sla}` from its earliest armed loop
  reminder (`ctem-loop-reminder:<case>` and the legacy prefixes,
  `case_stall.with_next_check`; `action` is the payload's `waiting_for`,
  the sentence written for the person (#6700), else the agent's own `action`,
  else `note` or `reason`: the first one that reads as plain words, capped at
  200 characters at the end of a sentence, else of a word). Every prompt that arms
  the timer asks for `waiting_for`, written again at each re-arm
  (`builtin_agents.CTEM_WAITING_FOR_RULE`). The Kanban card, the board
  and the case page draw "Next check {date}: {action}" with a clock on any open
  state (one line on a card, wrapped whole on the case page), in warning tone when `after_sla` (due after `sla_due_at`), with an
  "after SLA" marker outside the truncation so the cue never relies on colour
  alone. The list's "Waits on" column reads "Next check {day month}" in the
  column's own style (8 rem cap), the time, step and after-SLA wording in its
  tooltip. `action` is agent-written data: it stays in the language the agent
  wrote it in on every locale. The "Waits on" filter offers time next to a
  person and nobody: it keeps exactly the open cases with an armed reminder, and
  such a case is never "nobody". A case with no reminder and no gate is
  unchanged.
- **Owner routing (#2560, #5148)**: `case_owner.route_case` routes a case on the owner references of the
  inventory (`organization_asset_owners`, #5150; an owner is an XTM One user or a platform group, never text). Each
  affected asset resolves to its effective owner (`effective_owners`: the owner set on the asset, else the owner of
  the smallest owned asset group holding it, else the instance default); the owner holding the most of the case's
  assets takes it (`pick_case_owner`), the others recorded as contributors. A tie goes to the owner of the most
  critical asset (record `criticality`, `criticality_rank`); a tie left after that goes to the default case owner.
  Primary assets never give an owner (business context only, #5147). A record of a kind its group's other members
  are not never inherits that group's owner (#5114, `_case_assets` passes it as `exclude`). Else the default case
  owner (#4963: `case_default_owner` of the organization profile, set in the CTEM settings, seeded by
  `CTEM_CASE_DEFAULT_OWNER`; an email or a platform group name resolved by `organization_asset_owners.lookup`, a
  group routed as a team, its change audited and part of the owner fingerprint); else the CTEM decider, as a team
  when exactly one group grants `decide` with notify on. Settings > Organization context, Risk tab, card "Case owner
  routing" (#4963) lists the steps in order with where each is set and the open cases each routed (`GET
  /ctem-cases/routing`, administrators: `{default_owner, seed, decide_groups, open, counts}`, the newest `owner`
  event of each open case read by `case_owner.count_bases`; an `asset` basis counts as `asset_group`,
  `primary_asset` counts only cases routed before routing version 7), and edits the default case owner through
  PATCH. The asset record's `owner` (the device user an endpoint source fills) is never a candidate. The `owner` case
  event carries the reason (`asset group: All MacOS x86_64 (12 of 15 devices of the case)`,
  `fallback: CTEM decider (administrator)`) and, as JSON evidence, the routing version, whether it is a fallback
  and the contributors; the case read answers them as `owner_reason` and `owner_contributors`. The sweep's owner
  pass (`route_open_cases`) re-routes at most `ROUTE_BATCH` open cases per sweep whose routing mark
  (`ctem_cases.owner_routed`, `routed_mark`) is stale: not routed by this version, or routed to a fallback before
  its organization's owners changed (`owner_fingerprint`: the `organization_asset_owners` rows with a reference,
  the instance default; a sync that suggests the same owners keeps it). Routing version 7 (#5148) re-routes every
  open system-routed case once on the owner references; the reason of an owner set on the asset itself reads
  `asset owner (3 of 4 devices of the case)` (basis `{"kind": "asset", "assets", "affected"}`). An `owner` event is written only when the owner
  or the owning team changes, or when the same owner is found for another reason, or with other unreconciled names,
  than the case's newest system `owner` event (#5125: routing version 5, so a case re-routed on its own assets never keeps the basis it was opened
  on); never for a routing that lands on the same owner for the same reason or on a kept owner (#3892); no platform event, no agent
  run; a case where a person ever set or cleared the owner is never touched. The affected assets a route reads
  are the case's own, as the case page shows them (`case_signal_asset_names`, #5145, routing version 6): each
  signal's asset subject, its scope's asset sources and the inventory assets its gate decision matched
  (`decision_assets`: a Defender signal names its host only there), over every signal of the case, as the title reads
  them (#6596); the assets running the product (`running_asset_names`) only when the signals name no asset at all
  (#5114).
- **The devices a check proved exposed (#7484)**: on a case no version closes (`case_check_evidence.CHECK_KINDS`), a
  device that a conclusive failed exposure check names is a device of the case, as those its members name.
  `case_check_evidence.proven_devices` is the one rule: the asset table, the counts of the page and of the list, the
  closing line, what a pass left open, the ticket, the title count, the owner ratio and the accept card ask it, each
  through `added_devices` for the ones no member names. It stays a device of the case once a later pass clears it, so the
  total does not drop as servers are fixed; the newest conclusive check says whether it is still open. A host a check only
  ran on, or that an inconclusive check or a failed test names, is not one, and a patch or upgrade case has none. Two
  inventory assets of one name are two devices. A device its source names by id keeps the name its signal gives (#6688)
  and lists the name of the check among its aliases. A source declares the events whose signal is keyed on the id it
  gives the device (`device_keyed_events` of `register_signal_sources`), so such a signal is read as the inventory asset
  that carries that id.
- **One device count (#5924, #6596, #6724)**: the devices of a case are those its members name, open or closed at
  source, and those of #7484 above. A patch title (`on N devices`), the owner ratio (`owner_basis.affected`), `asset_count` (source `issues`),
  `asset_table.total` and `member_count` count them; `open_asset_count` is the devices an open member still names (0 on
  a closed case, null when `aggregates_restricted`), and a coverage title counts open devices (#6682). The Assets column of the
  list shows and sorts by the open ones of an open case no version closes, "2 of 29" (#7240, `case-open-assets.ts` and
  `cases_list_query.assets_shown`, one rule); its export gives both numbers. `to_act_on` is
  how many of them nothing settles yet, the ones past the read's cap included unless the risk of the case is accepted:
  the acceptance covers them, and `closing.text` says so. The rows no member names carry `on_case` false and are counted in
  `asset_table.added` (`total`, `to_act_on`, `affected_count`, `open_at_source`, `state_counts`, and `unread` when the
  case is past one inventory read), per reason in `joined_count` (the inventory runs them below the fix),
  `finding_only_count` (row `added_by` `finding`: the finding of a member's signal sits on an inventory record no
  member names, another device or another record of the same one, never merged on a guess) and `validation_only_count`
  (`added_by` `validation`: a check ran on it and did not prove it exposed); `count_note` says it in words, null when every row is a member. They are on none of the
  case's issues, not on its ticket and not covered by a risk accepted on it. `affected_count`, `state_counts` and
  `closing.counts` are the case's alone; `open_at_source` counts both groups, since it says what contradicts a closed
  case. A case whose members name no device is about its rows (`_mark_case_rows`: the hosts its validations ran on,
  else the devices its findings sit on, else the ones the inventory adds), never 0 above a filled table. On an upgrade
  case it is about every device running the product, on the page and in `get_ctem_case` alike ("Assets per issue (#2047)"); once
  one issue names a device, those are only listed on the rows of the issues that name none. There alone
  `asset_count` can differ from `total`: with source `inventory` it counts every device running the product, the ones
  on the fix included, as `running_versions` does (#2225). An owner
  reason says "N of M devices of the case": the fixed ones count, so they are not called affected; a reason stored
  before #6724 is read in today's words (`case_owner.worded`). `asset_count` reads what the viewer
  sees; the title and the owner ratio read every signal. One lookup says which inventory assets a name matches
  (`case_assets.name_candidates`: the inventory matcher, else the source records of that name, else the name
  without apostrophes, hyphens and spaces), whatever the number of names, and one rule joins names
  (`settle_ambiguous`, used by `signal_assets.affected_hosts` and by the fold `fold_issues`): two names are one host
  when they match the same single asset, or when an ambiguous name has exactly one candidate its own case names on its
  own. Any other ambiguous name stays one row flagged `ambiguous`: it never joins two devices, and two spellings of
  one device whose records were never reconciled count as two, on purpose. The scope is the case, on the list too
  (`cases_store.member_cases`). An ambiguous host counts for an owner only when all its owned candidates have
  that owner; else it stays in the denominator alone. The basis names the ambiguous names (`unreconciled`) and says
  what they are (`unreconciled_note`, always in today's words): several devices that share one ambiguous name are one
  row, so they count as one. A device its signal names by id is its inventory asset (#6688, section 4.1), so two
  devices of one name count as two. A new routing version (11 with #6688) re-routes and re-titles the open cases
  once.
- **An OpenAEV reference is never a device (#6699)**: the signal of an OpenAEV object keeps `openaev <kind> <id>` as its
  subject, its dedupe key and its case key. `object_references` is the one rule that tells such a reference from a
  name (`object_reference`) and what it adds to the assets of a case (`subject_assets`): nothing when the gate decision
  matched the inventory; else, for an asset, one name of its evidence (hostname, else name, else address) or the
  sentence `UNNAMED_ASSET`; for a degraded scenario, the hosts its injects target (#5318); for a simulation, nothing.
  Use it in any reader that takes an asset subject for a host name. The case key (`fix_of`) and the finding repair keep
  `finding_ref_id`: they key on the reference. The other names of the asset's evidence are not listed as "not in the
  inventory", and the asset table reads its finding under the name the case lists (`with_subject_names`). Routing
  version 10 routes the open cases once more; `object_reference_views` retires the cached views once.
- **A coverage title gives `open_asset_count` (#6682)**: `case_devices.case_devices` reads every member of a case
  and folds its names as the page does, whoever looks, and `CaseDevices.open_count` counts the open ones. Use it for any
  stored text that carries the devices of a case. `read` is false when the inventory did not answer (`name_candidates`
  with `strict`): keep what is stored, since names counted as given would go up and back. A roll-up of
  `restore_coverage:cause/...` reads `Restore EDR coverage: no sensor reports on N devices` while its open members share
  one cause, `Restore coverage on N devices` when they have several (a control never measured included). Only a title in
  those words is rewritten (`is_coverage_title`), with one `title` event by `system`; any other was set by someone and
  keeps its words, its final device count following the same number (#6683). A member of another product counts with
  the assets its source reader recorded on its signal (`evidence.source_issue`, `evidence.assets`).
- **An earlier coverage reading closes on a certain match only (#6682)**: `replace_earlier_readings` keeps one open
  member per device and cause. The device is the source's own asset ids, else the inventory asset the signal is about
  (`CaseDevices.asset_of`: the asset it was raised on while the inventory holds it, else the only one its name matches);
  the cause is `coverage_cause`. An ambiguous name closes nothing, and a server with two causes keeps two members.
- **Who closes a coverage roll-up decides how far the close reaches (#5600, #7548)**: closed as not relevant or
  dismissed by a person, or by an agent applying a person's answer (`decision_item_id`, or the close option answered on
  a card for a dismissal), it also sets aside the signals of its cause that wait for a case
  (`settle_waiting_of_closed_cause`), and a `signals_set_aside` event gives the cause and how many;
  `update_ctem_case` answers the same number. An agent's own close, one the autonomy level allows included, settles the
  signals of the case alone: the others keep their state, and a confirmed one gets a case at the next sweep.
- **The owners step keeps what it did (#6596)**: under the sweep's deadline `route_open_cases` commits each case as
  it is routed and stops before the next one past the deadline, one case at least, so a stop or a cancellation
  loses the case in hand alone. Each case is read again under its row lock (`SKIP LOCKED`): one another writer
  holds, a person took or somebody closed since the batch was read is left alone. When the step runs last and out
  of time, the sweep answers `stopped_at_step` and gives its slot back, so the next cycle goes on with the cases
  left instead of one cadence later. The reads that scan every group of the organization (group sizes, the
  categories each group holds) and the default owner are made once per pass (`asset_owners.OwnerReads`).
- **Response tab and decision routing (#5151)**: CTEM > Cases > Configuration has three tabs: Exposure policy,
  Validation & Risk (`/ctem/cases/configuration/validation-risk` since #5511: the validation sample groups first,
  moved from CTEM > Inventory > Configuration, then risk appetite and costs, whose card header holds the profile form's Edit,
  and reference rates; no Organization profile header) and Response (`/ctem/cases/configuration/response`): Ownership
  (the "Case owner routing" card above), Decision routing (`DecisionRoutingCard`) and Ticket behaviour (the profile
  form's `ticketing` card, moved from Risk and response; the old `?card=ticketing` link lands on Response). The
  ticketing targets and ticket routing of #5153 mount below Ticket behaviour (`TicketingTargetsSection`, anchor
  `ticketing-targets`). `decision_route.route_decision` answers who a case's decision cards go to, first match
  wins: a group owner (`owner_group_id`, its lead may decide): every member gets the card (`group:<id>`), the first
  answer decides; an owner who may decide (`access.may_decide`, the capability `ctem.cases.decide`); an owner who
  cannot: the owning group's active members who decide (one person, or the group when several); else the Decision
  fallback (`case_decision_fallback` of the organization profile: `user:<uuid>` or `group:<uuid>`, patch-only,
  audited, kept by a profile form save, skipped once it lost decide); else the CTEM Operators
  (`access.gate_recipient`); else nobody, and the remediation gate keeps the routing of #1748. From the third
  step on the case reads `owner_cannot_decide: true` ("Owner can't decide" chip on the case page) and its
  `decision_route` (`{via, recipient}`). A person who set the owner pins it (`owner_pinned`, an `owner` event by a
  person): the sweep never re-routes it, and its cards follow it. An owner change (by a person in
  `cases_store`, or by the sweep in `route_open_cases`) calls `move_pending_cards`: each open case gate
  (`decision_route.CASE_GATE_PREFIXES` then the case id, #6033) is re-addressed to the new route unless it
  moved less than `DAMPING` (30 minutes) ago (payload `decision_routed_at`), with a note on the card. The card's open `decisions` row follows it
  (`work_item_group_reroute.sync_open_decision`, in its own savepoint): the "Waiting for you" inbox reads that row, and
  the flush hook never re-addresses it for an item that keeps `needs_human`. Every case gate an agent files
  (`ctem:production-change:`, `ctem:accept-risk:`, `ctem:close-without-retest:`, `ctem:review:`, `ctem:validation:`,
  `ctem:scoping-not-relevant:` and the loops' own gates, followed by a case id) follows the route too (#6033):
  `create_work_item` and `update_work_item` take the recipient from `decision_routing.gate_route`, whatever
  person the agent named; a named person that differs from the route is kept as context on the card ("Named by the
  agent: X"), logged, and the tool answer carries the line. An unknown case or an empty route keeps the recipient the
  write resolved. The boot repair `case_gate_route_repair` (once per version, in `upgrade_repairs`) moves the
  open gates filed before the fix that wait for one person while the case's route is a group; an answered card is
  never read.
- **Team owner (#2577)**: a group owner reference (since #5148; an owner text naming a platform group before it)
  with an active member routes the case to that team: `ctem_cases.owner_group_id` (nullable,
  `ON DELETE SET NULL`) holds the group, `owner_user_id` its lead (first active manager, else first active member
  by account creation; `case_owner.teams_by_id`, `team_owners` for the decide group). The `owner` event's `basis` carries `team: {id, name}`;
  the case read and list rows answer `owner_group_id`. The list's `owner_user_id` filter (the "Mine" chip) also
  keeps the cases a team of that person owns. An email owner wins as before; a team with no active member is
  passed over. A person set or cleared by hand clears the team. Routing version 3 re-routes the open cases once.
- **Why this owner (#2571)**: the `owner` event's evidence also carries `basis`, the routing reason as data
  (`case_owner.basis_of`): `{kind: asset_group, name, assets, affected}`, `{kind: primary_asset, name}`,
  `{kind: default}`, `{kind: decider, source: decide_group | administrator, candidates}` or `{kind: kept}`; an
  event written before it is read from its reason, and a person's change answers `{kind: person}`. The case read
  answers it as `owner_basis` and each contributor's asset group as `group`. The case header draws an info button
  next to the owner (`ctem/CaseOwnerWhy.tsx`) that words the basis in the reader's language, never the stored
  sentence, lists the other asset group owners by name, and on a fallback says to set owners on the asset groups
  in Inventory.
- **List and Kanban (#1503)**: the toolbar's view switch draws the same rows
  (quick filters, search and filters applied) at `/ctem/cases` or as columns
  at `/ctem/cases/kanban`, a path never a query (#10203), the query kept.
  Columns are the eight statuses in lifecycle order, or the five CTEM phases
  when grouped by CTEM phase (`phase` on each list row:
  `case_audit.current_phase` of the history the viewer is served; a
  case with no event yet sits in a last "Phase not known yet" column). Cards:
  title, urgency, owner, due, what a waiting case waits on, the loop line. In
  the status layout a card is dragged to another column to change its status
  (`PATCH /ctem-cases/{id}`); New, Analyzing, Remediating and Validating are
  set by a drop (an unowned case moved to Remediating takes the person
  dropping it as owner), Waiting for decision, Mitigated watching, Resolved
  and Accepted risk are refused with their reason (each needs what a drop
  cannot carry: the case page sets them), and the API's own refusal is shown
  the same way. The Mobilization stage page's flow strip (7.1) stays a strip.
- Group by (`?c_group=`, both views in the list): owner, status, CTEM phase,
  priority, fix family.
- **The shared `DataTable`, its own toolbar anatomy (B2)**, one row at 1080
  and 1728 in en, fr, es and ja: search ("Search fix, product or CVE"), ONE
  `FiltersPill` holding the facets (owner: me / unassigned / a person,
  priority, primary asset, source, product, overdue, accepted risk expiring in
  14 days) with its count badge, "Clear all filters" (an icon with its
  tooltip in compact mode), then right: `TotalChip`, Columns, page size, CSV
  export. Active filters show as the pill's count and the panel's checked
  options, never as a second row of pills. Pagination in the footer.
- **Columns at 1080 (B1)**, no horizontal scroll (table scrollWidth =
  clientWidth, measured in the four locales with the longest fix title):
  selection, Priority (Chip), Fix (one line, `max-w` + ellipsis, full title
  and "14 CVEs from OpenCTI and OpenAEV" in its tooltip; the sub line is
  gone, so every row is one line), Issues, Owner (Avatar + name, truncate),
  Due ("6 Nov" with the error-tone "Overdue" Chip), State (Chip). Hidden below
  `xl` and offered in Columns: Primary assets, Assets, KEV, In state. At 1728
  every column shows.
- **Sort (round 2 B3)**: Priority, Fix, Issues, Primary assets, Assets, KEV,
  Owner, Due, Last change and In state are sortable. Default (#4192, replaces
  the Priority default of #1503): Last change descending (`updated_at ??
  state_since`, the case that just moved on top), over every row the filters
  keep, so every page and the CSV export follow it; `CASES_DEFAULT_SORT` in
  `ctem/cases-quick-filters.ts`. The default writes no `c_sort`, so a saved
  view or a link made under the former default opens on the new one; a sort
  the user picked is kept in the URL (`?c_sort=priority:desc`). Priority,
  critical first, is one click away; a click on the active column flips the
  direction, another column takes over the sort.
- **Saved views (#1176)**: a "Views" pill beside Group by. Its panel lists the
  views saved in this browser (`localStorage` key `xtm.ctem-cases.views`, 20 at
  most, the oldest dropped) and saves the list as shown under a name: the state
  tab `?state=` and the table parameters `?c_*` (filters, search, sort, page
  size, grouping; never the page number; columns stay the table's own stored
  choice). A click opens a view on page 1 (other URL parameters kept), the
  trash deletes it, a name already used is replaced. One query, one view:
  saving a list that a view already opens renames that view, so the pill,
  accented, always names the view the list matches (`cases-saved-views.ts`).
- **Grouping (#1176)**: a "Group by" pill at the right of the toolbar, the
  anatomy of Columns (a toolbar select is refused by the data-table gates):
  No grouping, Owner, State, Priority, Fix family; accented and named while
  a grouping is on ("Group by: Owner"), kept in the URL as
  `?c_group=`. The shared `DataTable` `groupBy` (`lib/table-rows.ts`
  `groupRows`) keeps the rows of one group together, the sort kept inside each
  group, with one header row per group on the page naming it and its row count
  over every page. Order: states in their life order, priorities critical
  first, owners by id with unowned cases last, fix families by kind
  (`pages/xtm-one/ctem/cases-grouping.ts`).
- **Selection**: `SelectionBox` rows and header (indeterminate when part of
  the page is selected, A4), "N selected" and "Select all 34 matching" in the
  toolbar, bulk actions as the shared `ListBulkAction` buttons (32 px, the
  height of the toolbar row): Start (filled primary, last), Assign owner, Set
  due date, Accept risk, Merge (2 or more, disabled with its reason
  otherwise), Export selection. Below 1440 only Assign owner and Start stay
  visible; the others move into a More `IconButton` menu, so the row never
  wraps or overflows in fr or ja. Escape clears.
- **Bulk dialogs** (centred, shared `Dialog`, fields per section 2 of the
  form rules: label above, required mark, helper line, error under the
  field; DS `Dialog` size `md`, 640 px, labels at body size 14 px, fields
  36 px, round 2 B5): Assign owner (person `Combobox`, required); Set due
  date (DS `DatePicker`, the policy SLA suggested as helper text); Accept
  risk (owner `Combobox`, required; reason, required, 500 characters with
  counter; expiry DS `DatePicker`, required, max from the policy, default
  today + 90 d, round 2 A1; "Applies to 2 cases" summary; primary
  "Accept risk"); Merge (target case radio list, the merged keys listed,
  primary "Merge 2 cases").
- **Keyboard**: the table's row focus uses the DS focus ring (A5); Up and Down
  move it, Space selects, Enter opens; the `a` shortcut assigns only while
  the table has focus and a selection exists, and is announced in the Assign
  button's tooltip (A7). Every action is reachable by Tab.
- States: loading (table skeleton, toolbar mounted), read error (table error
  with Retry), empty (no source: the setup row of 7.1; sources but no case:
  "No open case", or the products that could not be read
  when `details_unavailable` is not empty, #12139; under "No open case" one
  neutral line, #7336 (`CasesEmptyState.tsx`, `held-signals.ts`): the reason
  that holds the most watchlist signals, its count (compact from 1,000, the
  exact one on hover) and one link, to the assets
  of unknown criticality, the exposure policy or the watchlist; the unmatched
  signals when none is on the watchlist; "No signal received yet" and the
  signal sources when there is none. It reads
  `GET /ctem-signals/counts?group_by=state&group_by=reason_code` only while the
  empty state is drawn, without polling; not drawn while case opening is off or
  on a scope other than Open and All), no results (filters match nothing, with
  "Clear all filters").
- **Filters panel and Signal type** (#2556): the Filters pill opens the
  DataTable's faceted panel (`facetGrid`): the groups in columns of at least
  12 rem within 56 rem (fits 1080p with no inner scroller), each value with
  the count of rows it would keep given the other filters and the search
  (`lib/data-table-facets.ts`, on the rows loaded: no request), and the
  active filters as removable chips under the toolbar, beside "Clear all
  filters"; the state stays in the URL (`c_f_<key>`). The **Signal type**
  facet (`c_f_signal_type`) lists the 12 trigger paths and "No signal"
  (a split or legacy case, or one whose signals the reader does not see).
  Each row of `GET /ctem-cases` carries `signal_types`, the trigger paths of
  the signal members the reader sees (`cases_view.signal_types`, read
  from the view's `signal_details`, no query); the body carries
  `signal_types`, the label of each path. The repeatable `signal_type` query
  parameter (a trigger path or `none`, 422 otherwise) narrows the page as
  `state` does, never the counts by state.

### 7.2bis Attention score and its points (#1176)

The list's former default sort (until #1503), its "Act on this first" band and the case page's
"Why this case needs attention now" read one explained score
(`frontend/src/pages/xtm-one/ctem/case-attention.ts`): the points of each
reason are added, and each reason is named in the why line. A reason whose
points are set to 0 adds nothing and is not named (the age when its points per
day or its cap is 0). Resolved cases and accepted risks score 0.

The points are the organization's, profile field `case_attention`
(`CaseAttentionWeights` in `services/organization/profile.py`, an exposure
field: never in the agent block or the legacy dump), set by an administrator
with "Ranking points" on the band (a dialog, "Reset to defaults", saved with
`PUT /organization-context`). Defaults, each from 0 to 100:

| Reason | Field | Default |
|---|---|---|
| Priority critical / high / medium / low | `priority_*` | 40 / 25 / 10 / 0 |
| At least one KEV issue | `kev` | 15 |
| At least one primary asset touched | `primary_asset` | 15 |
| SLA breached or due date passed | `overdue` | 20 |
| Due within `due_soon_days` (1 to 90, default 3) | `due_soon` | 10 |
| No owner | `no_owner` | 5 |
| Per day open, capped at `age_max` (default 10) | `age_per_day` | 1 |

A profile saved before the field reads the defaults; every profile save of
the Settings form carries it whole.

List reads after a case-opening drain (#2092): the list, the overview and the
loop measures read the caller's view with `stale_ok`. A generation bump (a case
opened) retires every cached view; the caller's own newest view of the previous
generation answers while the new one builds in the background
(`Server-Timing` `cache-stale`); the cases opened since it was built are
answered as `unjudged_cases` with `view.stale` true, never as hidden (#2113).
That previous view is kept `STALE_VIEW_TTL_SECONDS` (7 days, #2232) under
`ctem:cases:view-previous:<user>:<vertical>`, so a build longer than the view TTL
(8-9 min after a 500-case drain on ctem.one) never leaves the list a 503; a case
read takes it only within `VIEW_TTL_SECONDS` of its build. Kept is not served
(#5984): a list read answers from it only up to `STALE_VIEW_SERVE_SECONDS` (1 h)
after its build. Past that the read waits `LIST_BUILD_WAIT_SECONDS` for the build,
then answers partial: every product member unjudged (`counts_partial`),
`view.complete` false, `view.partial_reason` `expired` and
`view.unserved_age_seconds` the age it refused; never `view.stale` with an age
above the bound. A failed background build is logged at WARNING with the viewer
and the cause and counted under `ctem:cases:view-build-failures:<user>:<vertical>`
(`{failures, cause, since}`, cleared by the next build that lands); while it is
set, `view.reason` is `rebuild_failing` and `view.rebuild_failing` carries the
record. `view.products_missing_meaning` explains each reason of
`products_missing` (`rejected`: the product refused this viewer's identity). One pod builds a view
of a generation: the build takes `ctem:cases:view-build:<user>:<vertical>:<generation>`
(Redis `SET NX`, `BUILD_LOCK_SECONDS`, 15 min) and another pod that finds it held
stands down. The OpenCTI issue construction runs in a worker thread, off the event
loop, and the read logs the time of each phase (stack and relations, split into
stack and relations, remediations, issues). The remediation batches of that read go to
OpenCTI at once (`_REMEDIATION_CONCURRENCY`, #4152), and so do the stack lookup batches
(`_STACK_READ_CONCURRENCY`, a finished batch starting the next instead of fixed waves) and
the `fromId` chunks of the relations (`_STACK_VULNS_CONCURRENCY`); a stack that matches fewer
Software than one chunk holds is spread over that many smaller chunks (`_relation_chunks`), so
its relation pages no longer follow one another; the answers keep the
batch order, so the issue cap keeps the same relations. The list read logs its phases too
(`list read of`: cases, view, gone, rows, visibility; `list page of`: the `Server-Timing`
phases of one page, #4152), so a slow `/ctem-cases` names its phase in the logs. The primary asset index of a view
build (`_primary_asset_reach`) is read in a database session of its own while the products
answer (`_primary_asset_reach_apart`, #4152), and the reach awaits that read instead of a
second one. The scoped view of one case (`read_case_view`) takes the same shared index
(`_case_primary_asset_reach`, #6303), never a read of every link on the request; the index reads
the installed software of its assets, then the running versions their open endpoint findings
recorded (`_endpoint_finding_versions`, on the partial `ix_exposure_findings_open_versions`, its
cap shared between the batches; a sync rewrites every open row, so until VACUUM passes that index
still reads the table and the batches are what bound the read), by batches of
`SOFTWARE_ASSET_BATCH` (no `DISTINCT`), and an
index that could not be read is an error log and `primary_assets_unread` on the case answer, as on
the list. The signal members of a view build (`_signal_members`, their OpenCTI CVE lookup
included) are read the same way (`_signal_members_apart`, #4152): beside the products, and
cancelled with the index when the product read fails. So is the inventory's identifier index
the asset identity fold reads (`identifier_index.identifier_index_apart`, #4152): the fold uses it, and an
unreadable one leaves the fold to read it itself. A read of one case (`read_case_view`,
`signal_member_issues`) folds from the index the worker holds (`held_identifier_index`, #6303):
warmed at the start after the primary asset index, read again in the background past 60 s, served
up to 900 s, one read in flight per organization. Looking a few names up as asked
(`match_assets_by_identifier`) reads every source record of the organization, about 3 s on
ctem.one, so no request of a case page does it while an index is held; the reference forms the
index leaves aside are looked up on their own index (`assets_by_reference`). Two requests that
ask the same scoped view at once (the page and its chat) share one read of it.
The organization's matcher stack is shared
through Redis (`ctem:cases:matcher-stack:v3:<org>:<software store generation>`, #6276: keyed on
what it is built from, the software store and the device inventory, never on the organization
profile; `software_store.store_generation` moves at every committed store write, the inventory
rebuild's software sync included; the organization id is read from the organizations table and
the background build hands its connection back between reads): fresh for
`MATCHER_STACK_TTL_SECONDS` (5 min, the `:fresh` marker), then still served up to
`MATCHER_STACK_STALE_SECONDS` (1 h) while one pod computes the next one in the
background (#4152), so only a cold cache computes it on the build. The CTEM passes keep it
warm (`matcher stack warm-up`, `cases_source.warm_matcher_stack`, #4152): each cycle starts
that background refresh when the `:fresh` marker is gone, so a cold pod or a new store generation
no longer computes the stack on a view build (4 to 15 s on ctem.one). The stack and each
viewer's cached OpenCTI read are written with a `:gen` marker beside the value (#4152): a worker
keeps the decoded value (`_DECODED`, at most `_DECODED_MAX` keys) until the marker changes and
decodes off the event loop, so a cached read no longer decodes 7,686 stack entries or 1,379
issues on the loop at every view build (0.9 to 2.8 s on ctem.one). The marker is the value's
content digest, so a refresh that writes an unchanged stack or read keeps it and no worker
decodes it again (2.1 to 2.8 s stack steps after each 300 s refresh on ctem.one 45f4821). With none, the read waits
`LIST_BUILD_WAIT_SECONDS` (2 s, #2139: a 503 held 10 s was no fail-fast answer) for that build, then answers 503 with
`Retry-After` (`LIST_RETRY_AFTER_SECONDS`, 30 s): never a whole view build on
the request (400 s on a large tenant). When another pod holds the build, the wait
looks for the view that pod writes every `LIST_POLL_SECONDS` (#2232), so the
overview no longer answers 503 while the view lands. Event visibility (`user_sees_case`)
reads the case's own members, like the case page.

List latency on a warm view (#2232): a kept view is decoded once per worker
(`_decoded`, keyed by the digest of its stored JSON, `DECODED_VIEWS_MAX` entries)
and each read gets its own copy; the signal details read only the columns a row
names, never the ORM objects. The list and the overview answer `Server-Timing`
phases: `refresh`, `cases`, `view` (`redis`, `decode` or `decode-memo`, `copy`),
`signals` (`signal-details`), `gone`, `rows`, `history`, `position`,
`visibility`, `extras` for the list; `cases`, `view`, `signals`, `history`,
`build` for the overview.

### 7.3 Case page `/ctem/cases/:id`

- First paint (#1986): opened from the Cases list, the page draws its header
  (title, state, urgency, owner, loop line) from the list row already in the
  query cache while `GET /ctem-cases/{id}` runs, the sections as a card
  skeleton below it; opened by URL with no cached list, the page skeleton. The
  200-case list itself is read only when Merge into another case opens (the
  picker says Loading while it runs), never on open. The "Open in <Module>"
  pivots take the module base URLs from `GET /platform/registrations` (the
  active registration, the canonical identifier first), never from
  `/ctem-metrics/posture`, so the page does not wait on a posture build.
- Header: the CTEM header band (`CtemPageHeader`) with the shared
  `LocationBackButton` "Back to Cases" first, above the band and outside its
  border, exactly as on an entity page (Sam, 22 Nov 2026: no CTEM-only back
  link inside the band), the fix as title, badges on the breadcrumb line
  (state Chip, priority Chip, owner Avatar, due date), actions
  in the platform order: Accept risk (while the state takes it), the next
  state as the filled primary ("Start", "Resolve", "Reopen"), then the
  "More actions" kebab (`EntityHeaderMoreActions` `menuOnly`, every width)
  with every other case action (#1751): Assign owner, Set due date, the other
  valid transitions (Resolve before remediation, Start), and Merge into another
  case (a searchable picker of the other open cases, `POST /ctem-cases/merge`,
  then the page of the case merged into). An action the state refuses stays
  listed, disabled with its reason ("Accepted risk: reopen first"). One action
  set for the bulk bar and the page: `ctem/case-actions.ts` (scope `both`,
  `bulk` or `single`), the dialogs in `useCaseActionDialogs`
  (`ctem/CasesBulkActions.tsx`); `case-actions.test.ts` fails when the two
  drift apart. Split stays in the Issues table selection.
- Summary: the shared `StatCard` row (issues, KEV, max CVSS, max EPSS, assets,
  primary assets, first seen), wrapping to two rows at 1080; each value's
  tooltip names its source and read time.
- "Why this case" sentence: the key rule that grouped it (R1 / R2 / R3) and
  the policy rules that set its priority.
- Layout (UX decision Q3: issues first, always): at >= 1440 two columns,
  Issues (2/3) and Assets + History (1/3); at 1080 to 1439 one column,
  Issues, then Assets, then History, so no column overlaps another (B3).
- Issues: the shared `DataTable` with the same anatomy as the list (round 2
  B4): search ("Search CVE"), ONE `FiltersPill` (Source, KEV, CVSS band),
  clear-all icon, then right `TotalChip`, Columns, page size (10 / 25 / 50,
  default 10), CSV, all 32 px; pagination in the footer, no "Show 10 more";
  columns CVE (link), Source (Chip), CVSS, EPSS, KEV, Assets, Open since, and
  the external link `IconButton` to OpenCTI or OpenAEV with its accessible
  name "Open in OpenCTI". Sortable on every value column; default CVSS
  descending, then EPSS descending, kept in the URL (round 2 B3); the rows
  are drawn in that order (round 3 B2). Column hiding (round 3 B3): a column
  hides only when the table would otherwise overflow its card (scrollWidth >
  clientWidth), lowest value first (Open since, then Assets); the columns of
  the active and default sort (CVSS, EPSS) never hide. At 1080 one column the
  table fits, so every column shows.
- Restricted members (#11613): a member issue the viewer cannot see is a row
  of the same Issues table, at the same height, its first cell the lock icon
  and "Restricted", every other cell empty (no id, source, score, asset or
  link); the Source filter offers "Restricted". A case the viewer sees
  nothing of is the not-found page, never an empty case.
- Who works the case (#1266, replaces the per-section sentence of #1206
  slice D): one card at the top of the case body (`ctem/CaseWorkCard.tsx`),
  read from live state (`ctem/case-workers.ts`), never assumed. The reader
  lists every assignment that can start on THIS case, whatever fleet or agent
  owns it (the built-in CTEM loop fleet is one way, never the default): its
  platform event trigger names `ctem_case.opened` or `ctem_case.reopened` (an
  automation on `ctem_case.resolved` or the SLA event alone continues a case,
  never starts it), and its `trigger_config.filter` takes the case event
  payload, evaluated with the backend's filter grammar
  (`integration_event_filters.payload_filter_reason`) on the fields the page
  knows (`case_id`, `object_id`, `object_type`, `trigger_path`). The two
  seeded case automations route by `trigger_path` (`in` and `not_in` the
  threat paths), so a case lists exactly one of them. A key the page cannot
  read (`vertical`, the state at the next event) or an operator it does not
  evaluate (`matches`) never drops an automation: the page refutes only what
  it proves (UX round 1 on #1275, B1). The reader also reads the runs the
  case events started on this case
  (`GET /fleets/case-runs/{id}`). First match wins: a run active on the case
  shows "Worked by <agent> (<fleet>)", queued or running since, and "Open
  the run"; the newest run failed shows the same line in the error colour
  with the run; an enabled automation shows "Worked by" and "Waits for the
  next case event"; automations that are all off are named with their agent
  and fleet and a "Switch on" button; nothing at all is one elevated empty
  state (icon, title, explanation, centred) with three choices on equal
  footing: Use the built-in CTEM loop (the guided setup for an administrator
  of XTM One, else the fleet page), Use your own fleet or agent (pick an
  agent; its page opens the assignment panel preset on `ctem_case.opened`
  and `ctem_case.reopened`, `?add-assignment=ctem-case`), Work it yourself
  (Start). The card is not shown on a resolved or accepted-risk case. Without
  agentic AI or on a read error nothing is claimed and the card is hidden.
  Calls to action are design system buttons; no inline link in the secondary
  colour.
- Loop sections, not started (#1266, #2786): How it would be exploited,
  Attack path and blast radius, Analyst review, Validation, Remediation
  decision, Treatment plan and Mobilization are left out of the page while
  they hold nothing processed or filled (Sam, 28 Nov 2026: the page shows
  what was done, never a list of what will come). Each section computes its
  own "empty" from the data it reads and `useHideEmptySection` applies one
  rule: a section shows as soon as it holds a gate event or record, an open
  decision, a package, a scenario, a validation, an option line, a reading
  (a reading with no hop included), a plan, a ticket or an applied change.
  The one exception is a section whose product is not registered (OpenCRQ
  for the exploitation reading, the attack path and the treatment plan,
  OpenCTI for the analyst review, OpenAEV for validation): it stays with its
  sentence, the "<product> is not connected" line and a "Connect <product>"
  button (`CaseSectionReason`), since that is an action a person takes.
  Order and card design are unchanged; the page's vertical gap closes over a
  section left out. No section repeats who works the case. A case is
  opened only by a signal or split into its own case by a person or an agent (#1529): "Opened by"
  lists the signals, and on a case with none says "Split into its own case
  by a person or an agent" (a `created` event to `manual`) or, for a case a
  source read built before the readers recorded signals, "Opened by a source
  read before signals (legacy)". Legacy cases are labelled, not backfilled:
  their members carry no reference that maps one signal per case for every
  viewer.
- Assets and primary assets (from #11543 when present; otherwise "Link assets
  in Settings > Organization").
- One row per asset (#6307, backend slice A): `GET /ctem-cases/{id}` also
  answers `asset_table` and `provenance`, built by
  `services/ctem/cases/case_asset_table.py` from the affected assets the inventory
  read already built (`case_versions.assets_for_case`) and the findings
  whose signal joined the case, so the page draws one table instead of Issues,
  Findings, Affected assets and Named in evidence. A row is an asset (its
  inventory id, else its name or alias): `running_versions`, `fixed_version`,
  `version_status`, `sources` (one entry per provider, `open` when any of its
  findings on the asset is open, else `fixed`, with `last_seen` and
  `finding_id`), `last_seen`, `severity`, `cvss`, `epss`, `kev`, `affected`
  and `apart_reason` (an open finding at a source keeps the asset affected,
  whatever the inventory read). A host known only by a raw device id is never
  a row: `ids_only` counts it per provider. `sources_unread` names the
  products the read could not reach and `findings_unread` says the findings
  store did not answer: nothing is dropped silently. `state_conflict` is true
  when a resolved case still has a source reporting an open finding (the close
  rule and its repair pass belong to #6302; this flag only shows it).
  `provenance` counts the case's signals per source, largest first
  (`{by_source: [{provider, count}], total}`). The read runs a fixed number of
  statements whatever the case holds: the signals (1), their findings (1 per
  500 keys), the asset names (1, none without a linked finding), the last
  contacts (1) and, for an EDR's findings, the replaced records among them (1,
  then a fixed number when there is one); never one per signal or asset.
- One state per row (#6338): each row carries `state`, `state_reason` (the
  sentence the page shows) and `state_at` (the date of the reading it rests
  on), set by the one pure rule `case_asset_table.row_state`, worst first:
  `exposed` (a source reports the case product open and no newer reading
  proves it fixed, the newest reading is below the fix, or another product on
  the device is still reported open), `not_proven` (#6632: a source no longer
  lists the finding while the device sent it no newer data, a held finding of
  `exposure-findings.md`: its source entry reads `not_proven` with
  `silent_since` or `returned_at`, never open nor fixed; only a version at or
  above the fix read since its last listing settles it, and the case is not
  closable; also a finding on a record its EDR replaced while the new record is
  not assessed yet, `not_assessed` on the source entry, #6688; a version below
  the fix read since the old record went silent makes that row `exposed`),
  `old_reading` (#6723: the newest reading is below the fix, and it is no longer
  current; see the next point),
  `fix_unknown` (a version is read, no fix is known for that product or
  platform), `no_data` (no source reads the product on the device: not in the
  inventory, only a signal of the case reports a version there (`signal_version`,
  #7056: the reason names it), silent past `SILENT_DAYS`, no software listed on it
  (`unread_reason` `no_software_listed`, #6772), or no source reports it), `accepted` (a valid per-device acceptance of the case's
  CVE, or the case itself accepted), `fixed`, `not_affected`. The latest dated
  reading wins: a conclusive retest (`validations[].running_versions`) newer
  than an open finding makes the row `fixed`; a source's `fixed` newer than the
  inventory reading wins over `below_fixed`. Rows are per product: a finding of
  another product than the case's (`is_case_product`) is kept apart
  (`other_products[]`: `product`, `sources`, `installed_version`,
  `fixed_version`, `state`), never folded into the case product's version or
  fix. The page draws one line per asset (#6477, `case-asset-rows.ts`
  `assetLine`): Running version leads with the product that explains the state
  and lists the others after it, Fixed version is the leading product's fix or
  empty, and the badge's tooltip and panel hold each product. A source's fix is
  shown on the row only when it is a version (a KB is never the fix of
  Node.js); every running version names its product. A
  manual case with no fix on the case takes the newest `fixed_version` a
  validation recorded (`known_fix`). Each source entry carries what the
  drill-down shows: `source_link`, `title`, `product`, `installed_version`,
  `fixed_version`, `first_seen`, `last_seen`, `fixed_at`. A finding of a
  replaced EDR record is read on the computer's current record
  (`exposure-findings.md`, #6688): its state and its running version are
  today's. When our rule settles it, `settled_by` (`version` or `assessment`)
  and `proven_at` say on what evidence, `last_seen` stays the finding's own last
  listing and `fixed_at` is null: the source never reported it fixed. The row's
  `last_seen` is the asset's last contact over its inventory records, a replaced
  one left out, never a source's last listing; with no contact known (a code repository) `last_listed` holds that listing's date and
  the page shows it under its own label. The table adds
  `state_counts` and `closing` (`counts`, `closable`, `text`: "Closes when ...",
  `blockers`, `decision`: what a person decides when no path closes it).
  `open_at_source` counts the rows a source still reports open (accepted rows
  apart), and `with_head_counts` makes it the head's `open_at_source_count` on
  every case, open or resolved, on the page and in both `get_ctem_case`
  handlers (`ctem_cases.case_answer`, once per answer); the member issues' own
  count stays served as `open_at_source_issue_count`. A row whose
  state is fixed, not affected or accepted is never counted affected, a retest
  newer than an open source included; the live read gives the silent-device
  rule its clock.
- An old reading below the fix (#6723, `services/ctem/assets/old_reading.py`, one rule
  for this table and for the close pass `case_unaffected_close`). An
  operating system build is dated by the last contact of the source record that
  gave it (`inventory_rows.build_record`: the field's source and external id,
  never another record of the same source). The reading is old when that record is
  marked as no longer returned by its source
  (`organization_asset_records.missing_since`, `asset-model.md`) or when it is
  past `attack_surface.stale_after_days`. The row then carries
  `old_reading`: `at`, `sources`, `missing_since`, `seen_since` (the newest source
  that saw the device on a later day), `holds_close` and `stale_after_days`. Its
  sentence says whether the case waits for the device. It is never settled: it
  stays in the default view, is counted apart (`state_counts.old_reading`), and a
  finding still open at a source keeps the row `exposed`. It holds the close,
  whatever its age: the stale rule never closes a case on a last reading below the
  fix. `holds_close` is false in one case only: no issue of the case and none of
  its signals names the device (a source that forgot it may no longer list it on
  the live issue) and no validation ran on it (the inventory added it), its record is
  marked, no source saw it on a later day, it is silent past the threshold, and no
  other record of the device is live. The close pass sets such a device aside
  (`left_aside`): it neither holds the close nor settles anything, so a case left
  with those devices alone stays open, and its rows then say `holds_close`
  (`hold_when_alone`). `closing.old_reading` serves the two counts (`holding`,
  `released`) and the threshold.
- Per-product fix (#6338 S5): a case whose map products carry different fixes
  (a multi-product advisory: Edge and Chrome) resolves each row's
  `fixed_version` from the product its running version names
  (`product_fix_keys`, `fix_of_reading`: the plain name of a qualified
  advisory product included; longest name wins; `patch_read_plan` reads a product the case
  names against the one fixed product whose name it carries), and a conclusive retest
  is compared with the fix of the product it read; a row whose product carries
  no fix is `fix_unknown`, never compared with another product's fix. A member
  the inventory holds no reading of, but whose source names the version it runs
  (an open finding's `installed_version`), is compared with that fix. A case in
  `accepted_risk` gets a `closing` with `accepted` true and `accepted_until`:
  the sentence says until when the acceptance holds and that the case reopens
  then, never "closes at its next check". A row `joined` from the inventory below
  the fix (`joined_from` inventory, `joined_count`) is not on the case (#6724): the
  acceptance does not cover it, and the sentence says so.
- What the close waits for beside the case (#6724, `holds_close`): a device the
  inventory adds below the fix, unless its old reading set it aside (#6723), and a
  device only a finding of the case names, while that finding is open. A host a check
  only ran on holds nothing; one a check proved exposed is on the case (#7484).
  `closing` counts them in `added_holding` (`added_joined`, `added_finding`), the ones that
  do not hold it in `added_free`, and every one still to act on in `added_left`. A
  closed case waits for nothing: `closed` is true, the sentence says the case is
  closed, then what is left to act on, on the case (`case_left`) and beside it. The
  decision never advises to accept the risk on a device beside the case, which no
  screen offers, nor to read again one whose fix is not known (`added_fix_unknown`).
  The pass that closes a case waits for the same devices: `case_unaffected_close`
  reads the open findings from this table (`_open_beside`) once nothing else holds the
  case, and findings it cannot read hold it.
- One version comparison for every product (#6750, `services/ctem/assets/version_verdict.py`):
  the gate and the case ask `verdict`, which is given versions and ranges and never
  a product to recognise. The affected ranges the sources state decide first, each on
  the product it is stated for. Without one, a version is compared with the fix of its
  own release line, and the fixes of the flaw show where the lines part (`15.8.4`
  beside `26.7.2` part at the first number, `10.0.26100.x` beside `10.0.26200.x` at the
  third). A release number and a build number (`4.8.1.0` and `4.8.9366.0`) are not on
  one scale, and a version that leaves out the number that decides (`Tahoe 26.7`
  against `26.7.2`, `22H2` against a build) is unknown: `not_comparable`, neither fixed
  nor below. One fix and no range says nothing of a later version that differs before
  its last number (`24.23.0` beside `24.22.1`), except on an `upgrade` case, whose fix
  is the version asked for. Where the data places a version nowhere (`KEPT`), each
  place reads the fixes alone: `gate_reading`, `case_reading`, `system_reading`.
- The ranges a case reads (#6750, `case_versions.flaw_of_case`): those its signals'
  decisions keep (`reconcile.affected_ranges`), else their `evidence.software_versions`,
  in one read and never an OpenCTI call. A case with a CVE that states no range reads
  its fixes alone.
- Release lines on the table (#3954, #6694, #6721): a product fixed on several release
  lines keeps one fix per line, never a joined text, and the row's `fixed_version` is
  the fix of its own line, empty when none is known. A version holding a number from
  1000 on is on the line of that build (`build_line`). The version compared is the one
  the source gave, not the displayed label. An issue settles on a fix below the running
  versions (`cases.fixed_below_running`) under the same rule. Every fix of one
  `update_ctem_case(cves=[...])` call is kept: one `cve_record` entry per CVE.
- Names of an operating system (#6694, #6721, #6750): `services/inventory/systems.py` holds
  the one table of the names a source writes an `os_family` under, and every system
  follows one rule. `macOS`, `mac_os` and `Apple Mac OS X` are one product (`bare`), a
  label naming a release (`macOS 26`) keeps to the devices on it, and any other word
  names another product (`macOS Server`, `Windows Defender`, `macOS Tahoe` with no
  number). A name two publishers use (`iOS`) is read behind its own publisher or in a CPE.
  The fix of a device numbered by builds is found by its build under any name of the same
  release (`same`: `Windows` is every release, a server is never a client).
- A closed finding is no reading of today (#7280): the version of a finding its source
  closed stays on the source entry (`installed_version`, state `fixed`) and is compared
  with the fix, but `running_versions` and `version_status` leave it out unless the
  inventory, or a finding still open or held, gives the same version. One exception: a
  row whose `exposed` state rests on that version alone still shows it.
- A recorded fix is never said to be unknown (#7280): `unconfirmed_fix` says what keeps a
  `fix_unknown` row from being confirmed. `build`: a system read with no build
  (`Windows 23H2`). `range`: a version later than the product's one fix, with no affected
  range stated. `reading`: only a closed finding names a version. The reason, the closing
  line (`fix_unconfirmed`, counted per kind) and the decision ask for that, on the page and
  for the agents.
- No fix for the line (#6721): a finding its source closed settles the device only when
  it runs a higher build of the same line than the one the finding names (`moved_past`),
  on the table and in the close pass; devices that share a name are each read on their
  own findings (#6688). Else the row stays `fix_unknown`, its `missing_fix_lines` names
  its lines, `closing.missing_fix_lines` lists them all and
  `closing.fix_unknown_without_line` counts the devices those fixes do not settle.
- The newest reading decides (#6721, #6749, `_current_retest`): a retest and the
  inventory's reading of the same product are compared by date, whether the retest
  read the product below the fix or at it. A newer reading replaces the retest
  (`validated` null): the row is `fixed`, `exposed` or, on a Windows build line
  with no fix, `fix_unknown`. The retest holds when it is newer, when the reading
  agrees with it, and when the device's last contact is before it (the reading's
  date is then its sync's). A retest below the fix also gives way to a source
  that reported the finding fixed later. A retest of one product never hides
  another product of the case read below its own fix. Order comes from the date
  every product of the row was read since (`products_read_at`), or from a Windows
  build above the retest's; a lower build needs the date.
- Two readings no date orders (#6749): when the retest and the inventory differ
  and nothing says which is newer, the row is `not_proven`, its reason gives both
  readings, `validated.unsettled_by` lists what the inventory reads and the close
  is held. A source's open finding still speaks first.
- The close pass compares the same dates: `Verdict.read_at` is never later than
  the device's last contact, and a member a check read a version of is answered
  only by a dated reading, a higher Windows build or a source's later fixed
  finding. `case_consistency.rests_on_old_check` flags a row whose state
  rests on a check that a newer reading of the same product contradicts.
- A check with no version to give (#6839, `case_check_evidence.clearing_check`):
  on a patch or upgrade case, a conclusive pass that proves the software was removed
  reads no version. It counts as a retest at the fix on the devices it proves: the
  ones it names, or every device of the case when it ran on the whole case and its
  `asset_count` covers it (on a case of one device, a check of `case_assets` that
  names nothing needs no count). `conclusive` must be true, so a source that closed
  its finding changes no row, and a detection or behaviour test never counts, passed
  or failed. The observation date (`observed_at`, else `at`) orders it against the
  versions the checks read; a later failed check, a later inventory reading below the
  fix or a finding still open at a source wins, and an undated inventory reading
  below the fix gives `not_proven`. The row then carries `check` and `by_check`, as
  below; a pass on a mitigation reads `mitigated` and `closing.checks` counts it. A
  row already settled is never changed by it. `running_versions` no longer lists the
  versions such a pass proved gone. `validated_versions` itself is unchanged: the
  "To validate" marks and the close hold still read every version a check read.
- One program, several spellings (#6720): an installed program's name is compared
  without its separators (`services/ctem/core/program_names.py`: a space, `_`, `-`,
  `.`), so `nodejs` is Node.js and `visual_studio_code` Visual Studio Code. A dot
  between two digits stays (`Python 3.12`), and so does one that opens a word
  (`.NET`). `inventory_rows.keys_match` holds the rule for every reader: the
  case page, the gate, the close pass, the replaced records, the cases list and
  the inventory search; `covered_keys` loads the rows by the same rule, in Python
  over the stored keys, so no `LIKE` is added. A package of a registry keeps its
  name as written, since `crossenv` is not `cross-env`: a row with a purl or a
  manifest path, a row read for a case about a package (`package_flag`), and a
  finding with a purl or an ecosystem (`names_package`). A finding named by one
  word of the label (`chrome`) is tested on the label as written, so `node` is
  not `node-fetch`.
- Several copies of one product (#6720): every copy must be on its fix.
  `second_copy` names the oldest one that is not when another copy is; the row
  then reads "also has Node.js 18.15.0 in Visual Studio Build Tools"
  (`bundled_in`, else the first install path) and carries `second_copy`
  (`{name, where}`). Below its fix the device is `exposed`; on a release line
  with no known fix it is `fix_unknown` and keeps the case open. A retest that
  read the copy on the fix does not settle the other one, dated or not; a source
  that closed its finding on that copy's version after the inventory's reading
  does.
- Fixes a case keeps (#6721): 64 products (`MAX_FIXED_PLATFORMS`) and 32 lines per
  product (`MAX_FIX_LINES`), so a full Windows advisory fits. Past a bound, the
  Windows releases the organization's devices run (`builds_past_bound`) come
  first, then what the case holds; what is left out is logged. The OpenCTI fixes
  of a CVE are read page by page (`PRODUCT_FIX_PAGES`). `update_ctem_case` answers
  `fixes_not_stored` (`{product, fixed_version, reason}`) for each fix it did not
  store. Several Windows releases are said once, `Windows`, in the label and the
  title. A history note whose two maps do not fit the column counts the fixes
  instead of cutting the JSON (`fixes_change`).
- Title and fix (#6694): when the title names a version right after the case's
  product and no recorded fix is that version, the case read carries
  `title_version_gap` (`{product, named, fixes}`), `update_ctem_case` answers a
  `title_note`, and an open case's asset card says both values and names the
  product, since a case of several products may hold the title's version as the
  fix of another one. The title is never refused nor rewritten. In doubt
  nothing is said: several versions in the title, a version that begins a known
  fix, or one the devices run. With no recorded fix only the read and the
  answer say so.
- No device is never "fixed" (#6414): a table with no row, no device known by
  id only and none past the cap gets `closable` false, the blocker "no device
  on the case" and a `decision`; it never says "Every device is fixed". When
  the case's issues, validations and findings name no device (a software
  subject), `affected_for_case` reads the scope gate's decision of each of the
  case's signals (`gate_assets`: `reconcile.assets` and every hop's asset,
  name matches included) into `inferred_assets`, resolved in the same lookups;
  `fold` carries them only into an otherwise empty table, each row `inferred`
  and `no_data` ("matched by name by the scope gate, not confirmed by an
  owner") until a source reads it, counted in `inferred_count`.
  `with_head_counts` then serves an unknown `asset_count` as the table's total
  with `asset_count_source` `gate_inferred`.
- The devices the case asks about come before those matches (#7276): when no
  issue and no validation names a device, the hosts of its pending evidence
  requests (`decision_hosts`) are the rows of the table, on the page, in
  `get_ctem_case` and in the consistency report. Each row is `asked` and
  `no_data`, never exposed nor counted affected unless a source or a check that
  names it says so; `asked_count` counts them, the ones past
  `MAX_DECISION_HOSTS` included (`asked_more`, `more_assets_asked` on the read).
  An open case is never `closable` while one is pending (`closing.asked`), and
  `asset_count_source` is `evidence_request` when they are its only devices.
  Pending is one rule, `ctem/core/evidence_requests.py`: an answer
  clears the request naming the same thing, and asking again opens it again.
- A sample of the scope gate's matches says so (#7276): a decision keeps its
  first links, so `matched_at_least` gives the highest number of distinct
  devices one decision counted (`primary_asset_totals`, never
  `primary_assets_total`, which counts links), and never adds two signals. It is
  null when every match is listed; the head repeats it as
  `asset_count_matched_at_least`.
- A case no version closes (#6581, `case_check_evidence`): on the
  remediation kinds of `CHECK_KINDS` (`close_exposure`, `restore_control`,
  `restore_coverage`, `migrate_cryptography`, `rotate_credential`,
  `decommission`, `supplier_action`), whatever product label the case carries,
  and on `manual`, `config` or `course_of_action` with no fix, version or
  finding on any asset,
  each row is read from the checks recorded on the case (`validations`); the
  table says so in `led_by_checks`. `patch`, `upgrade` and a case of unknown
  kind keep the rules above. The row carries `check` (`result`, `provider`,
  `ref`, `at`, `recorded_at`, `source_mode`, `test`) and `by_check` (its state
  rests on it), and `to_check` (no check settles the asset) exists only there;
  `mitigated` (a pass with `mitigation_only`) and `not_exposed` come from a check
  alone. What counts is what moved the case: a pass counts unless
  `conclusive` is false, a missing value included; pending and inconclusive
  entries never do; a failed detection or behaviour test proves the exposure
  only on `restore_control` and `restore_coverage`, elsewhere the row is
  `to_check`. Which assets: the ones the entry names (`assets`, `run_order`,
  `unresolved`, `running_versions`), else every row when it ran on the case's
  assets and `asset_count` is not lower than the case's; a sample, a group or a
  lower count says nothing about a row, and a failure over several assets that
  names none leaves them `to_check`, never exposed. Which is newest: the
  observation (`observed_at`, else `at`), so an old scan recorded late never
  hides a newer one; at the same time the entry written last wins. An accepted
  risk, a source still reporting open after the check and another product open
  on the device keep their rule. `closing.checks` counts the rows per what
  closes them (`checked`, `tested`, `unnamed`, `to_check`, `mitigated`), with
  `closed` and `unproven` once the case is resolved: the page writes its line
  from it, and no proven-exposed device is offered to be set apart. The page
  leaves out the version, severity, CVSS, EPSS and KEV columns no row fills.
  The table never moves a case.
- A device the case closed (#7240, `closed_on_case`): on an open case no version
  closes, a device whose issues are all closed is `closed`, a settled state. It is
  never said fixed: a device leaves a coverage case when it is offline everywhere
  too. The row carries `issue_count`, `open_issue_count` and `closed_on_case` (`at`
  and `reason` of its last `issue_closed` event). A source that reports it open or
  no longer lists it, and a check not older than the close, win. A reader who
  cannot see every issue (`issues_hidden`) is told no device is closed. Past the
  read's cap only the devices with an open issue wait (`more_open_assets`).
- What ends the open issues (#7240, `case_rescope.member_end`, `ends_by` on the
  row): `validation` on a case with a validation plan, `control_read` on a
  `control_decay` member its control's read measures (never the last open one: a
  validation confirms), `evaluation` on a coverage gap the daily inventory
  evaluation decides. It reads the predicates the closes use, so the line follows
  them. `closing.checks` counts the devices no check speaks for under it, else under
  `to_check`; only a case the evaluation alone ends says it closes by itself.
- What the page opens on (#6693, `case-asset-rows.ts` `assetRowsView`): every
  row whose state is not settled (`SETTLED_STATES`: `fixed`, `closed`, `not_exposed`,
  `not_affected`, `accepted`), so `to_check` and `mitigated` are in view and a
  state added later is too until it is listed as settled. One switch, "Show
  settled (N)", its tooltip naming the five states, adds the settled rows; it
  keeps the URL key `at_apart` of the switch it replaces, and N is read from
  `state_counts`, so rows past the cap count. Every row is given when none is left to act on, when
  a search or a State filter is on, and when the Source filter names a source
  only settled rows have: the switch is then on and locked, and says why. The
  closing line and the total read every device of the case, whatever is shown. The
  devices that are not on the case (`on_case` false, #6724) are a second table in a
  group under the first, "Not on this case (N)", each with what added it. The group
  is open while one of them is still to act on, folded when all are settled, and
  not drawn when there is none. The closing line also names the devices of the case
  past the read's cap (`closing.not_listed`), so its counts add up to the "to act on"
  figure. Past the read's cap (`added.unread`) a line says
  they were not looked for, never "0". The numbers of the switch, of the total and
  of the group are compact from 1,000 (`formatCount`), the exact ones in a tooltip.
- The KEV tile and the "exploited" reason (`case-why.ts` `caseKevCount`, #5284,
  #6693) take the larger of `kev_count` and the distinct CVEs of the visible
  open KEV issues (`kev_cves` when the issue has them, else its `cve`), never
  the number of issues; a KEV issue with no CVE counts for one.
- Consistency report (#6338): `case_consistency` checks each folded table
  against its own inputs, independently of the rule that built it: per row
  `unknown_state`, `no_reason`, `exposed_without_input`,
  `closed_over_open_source` (a fixed or not-affected row over a source open
  after the reading it rests on), `counted_affected_when_not`,
  `not_read_beside_version`, `fix_not_a_version`, and `contradicts_check`
  (#6581: a row that contradicts the newest check of the case, read again from
  its `validations`), `closed_over_open_issue` and `to_check_over_closed` (#7240: a
  closed row with an issue or a source open, a row that asks for a check while the
  open case closed its every issue); per case
  `open_count_mismatch`, `state_counts_mismatch`,
  `closing_says_fixed_over_open`, `resolved_over_open` (a resolved case a
  source still reports open) and `fixed_over_exposed` (#6839: a patch or upgrade
  case resolved as fixed whose own device reads exposed on evidence no newer than
  its last pass). `GET /ctem/cases/consistency` (administrators,
  read only, `limit` up to 2000 newest cases, of every remediation kind since
  #6581; a case that is not `patch` or `upgrade`, or one resolved as fixed
  (#6839), is read with the assets its signals name) answers the counts
  per contradiction, the resolved-over-open breakdown by `resolution_kind` and
  up to 5 case ids each; a case whose read fails is counted `cases_unread`.
  Run it before and after a deploy. The end-to-end scenarios of
  `test_ctem_case_consistency_e2e_6338_postgres.py` drive the real paths
  (asset records, `exposure_findings.record` open, fixed and reopened, signals,
  retests, accepted copies) and assert the report finds nothing on them.
- History: vertical event list with actor (person Avatar, or the system or
  agent icon of 7.0), time
  (relative with the locale date in its tooltip), reason, evidence link.
- Accepted risk state: a `DashboardNotice` (neutral) with owner, reason and
  expiry at the top; "Expires in 6 d" Chip when within 14 days. Resolved
  state: a success notice with the evidence (system: "every member issue
  closed at source", or the user's reference) and "Reopen".

### 7.4 Command center widget `cases`

UX decision Q1: in the default layout right after Act now, as a compact
full-width row (one line at 1440, two at 1080): the state Chips (every
state of `CASE_STATES`, counted by the list API since #857) with
their exact counts on one segmented bar (the state colours of 7.0), then
"5 overdue" and "2 accepted risks expire in 14 days", each a link to the
filtered list. Not configured (no tech stack and no OpenAEV): one dismissible
setup row ("Build cases from your tech stack", actions "Add tech stack" and
"Connect OpenAEV"), per the dashboard notice rule. The id `cases` is added to
`CTEM_WIDGETS`, `CTEM_DASHBOARD_WIDGETS` and the backend allowlist
(`dashboard_layouts.py`) in the same PR; the default layout gains it, saved
layouts load unchanged (test).

Shipped in S5a (#11545): `frontend/src/pages/xtm-one/ctem/CasesCountsCard.tsx`
(the row; counts from `GET /ctem-cases`), `ctem/cases-due.ts` (overdue: an
open case past its deadline, section 6; expiring: an accepted risk ending within 14
days; one definition for the row and the list's "Due" filter). The Cases list
reads its tab from `?state=` and its Due filter from `c_f_due`. Not configured
= no case, no organization context and no OpenAEV. The setup row closes for
the session. Tests: `ctem/cases-counts-card.test.tsx`,
`ctem/command-center-v2-default.test.ts`, `tests/test_ctem_dashboard_layout.py`.

### 7.5 Funnel last layer (proposal A)

The last layer of the funnel is "Cases" (layer key `open_issues`, source
`ctem_cases`, #11545 S5b): the exact count of the open cases the viewer sees
(needs attention plus in progress), read from `GET /ctem-cases` counts, so it
never counts a case the list would hide. It links to `/ctem/cases`. Cases are
another unit than the vulnerability layers above: the layer keeps the width
above it, names no drop and is left out of the monotonic check. It is "not
configured" (call to action: Settings > Organization) when no case exists and
none can be built (no tech stack and no OpenAEV), never an invented 0; until
the Cases API answers, the layer shows no count. The sample funnel keeps it
"not available yet". The open issue count and the grouping ratio need a
viewer-scoped total of open member issues the Cases API does not answer yet;
they are not drawn rather than estimated from one page of the list.

### 7.6 Cases in motion on the command center and the stage pages (#1621)

The overview and `GET /ctem-cases/measures` read every case of the organization. The
requests of one viewer that overlap (a page reloaded before it answered) share one build
(`services/ctem/core/shared_reads.py`), and at most `WHOLE_READS_AT_ONCE` of these builds
and of the list's shared reads run at once on a worker (#7315). Nothing is kept once a
build ends: a request that arrives after it reads again.

`GET /ctem-cases/overview` (`services/ctem/reporting/cases_overview.py`) rolls up the
cases the caller sees, with the list's visibility rule, so each count equals
the list it links to: `counts` by status, `open`, per CTEM phase (`phases`,
keyed by `case_audit.PHASES`) the open and waiting cases, the counts by
status and the five open cases that need attention first (waiting for a
decision, then priority, then the oldest status; each with the primary asset it
touches among the issues the caller sees), `no_phase_open` (open cases with no
event yet: in the band, in no stage card), `waiting` (the open cases waiting
for a decision with their gate, the oldest one and its age in hours) and
`funnel` (`in_case`: distinct OpenCTI vulnerabilities, the funnel's unit,
carried by an open case; `resolved_recent`: cases resolved in the last
`resolved_window_days`). Three reads whatever the number of phases: the
cases, the viewer's view, the history of every visible case. No organization
context: every figure 0.

### Chat about a case

The case header carries a **Chat** button (sparkles icon) whenever an active
fleet runs the case, whatever its state. `GET /ctem-cases/{case_id}/chat`
answers who the chat opens with for the caller: the owning fleet's
orchestrator (`available`, `agent_id`, `agent_name`, `fleet_id`,
`fleet_name`), or `reason`: `no_owner` (button hidden), `no_orchestrator`,
`agent_unavailable` (not enabled or not visible to the caller) or
`chat_disabled` (built for automations); the page shows the reason on the
disabled button, and "AI is turned off" when agentic AI is off.
`POST /ctem-cases/{case_id}/chat` starts the caller's own conversation with
that agent, bound to the case by `conversations.ctem_case_id` (the twin of
the studios' bindings, no foreign key, no index): 404 on a case the caller
does not see, 409 with the reason, the chat gate's own refusal. The page then
primes the conversation's first message with auto-send
(`primeChatDraft(prompt, { conversationId, autoSend: true })`, #4773) and opens
`/chat?c=<id>`: the chat page sends it as the caller once the panel is ready
(`usePrimedConversationDraft`), so the caller lands on the answer streaming,
as Explain on a work item. The message ("Explain in plain words where case ...
stands: what is done, what it waits for and what I can do now. Read the case
first.") is on the button's tooltip; with chat sending off it goes to the
composer instead.
Every turn of a bound conversation carries a `[CTEM case]` block
(`services/ctem/reporting/case_chat.py`): the case as the caller sees it then (title,
state, priority, due, open issues, assets, last change) and the pointer to
`get_ctem_case`, and tells the agent to answer in the chat turn, never through
a background task, a sub-agent task or a work item (#4773); a case gone or no
longer visible to the caller drops the
block and the conversation goes on as an ordinary chat. No tool is added.

## 8. Agent tools (new, no existing contract changed)

| Tool | Does |
|---|---|
| `list_ctem_cases` | filters (state, owner, priority, asset, `signal_type`: trigger paths or `none`, OR inside, as the REST list's, #4208; `asset` is a name, tried first, or an inventory id, matched as the REST list's `asset_id`; an id a visible case still holds is found once its asset has left the inventory, until the viewer's view is built again and reads the ids anew (the name finds the case after that); an id in neither, a malformed owner id and an unknown priority are refused, never answered as 0 cases or unfiltered, #6873; a case kept only because one of its checks names the asset says so in `listed_by_check`, with the result, `compact` rows included, #7472), paging (max 50) over the filtered rows; returns the API's case rows, `matched` (the filtered total before paging) and the counts by state; after a generation bump it answers the caller's older view while the new one builds, or "Not available yet ... retry in N s" (#2092) |
| `get_ctem_case` | one case with members (source, id), the latest 20 history events; at most 100 issues (ranked, Restricted last) with `issues_total` and `issues_truncated`; reads the case's own members, never a whole view build (#2092). With `history_offset`, `history_limit`, `history_kind` or `history_id` it answers the history alone (#6473, below) |
| `create_ctem_case` | splits open issues (`source:external_id`) out of their cases into a manual case that pins them (`cases_store.create_manual_case`; a `split` event on each case they leave); the new case inherits the loop context its source cases agree on unless `inherit` is false, the answer's `inheritance` naming what was and was not inherited (#3111, section 4) |
| `find_ctem_case_owner` | the teams (platform groups, by name, under `groups`) and active people (under `people`, by name or email) a case can be given to, 20 of each, for `query` of 2+ characters (#5399): the reach of the case page's owner picker (`GET /groups`, `GET /users/directory?q=`), which any signed-in operator reads, admin or not; answers `owner_group_id` / `owner_user_id` for the updates. |
| `list_ctem_accepted_risks`, `get_ctem_accepted_risk`, `update_ctem_accepted_risk` | the accepted-risk ledger (#6744): [ctem-accepted-risks.md](ctem-accepted-risks.md#the-agents-tools) |
| `update_ctem_case` | owner (a person `owner_user_id` or a team `owner_group_id`, never both, #5399: the API's one-owner rule of #5271, a team with an active member who sees the case's issues, checked as `check_team_sees` for a non-admin operator too, owning the case alone and raising `ctem_case.owner_changed`; a group id passed as a person, or a user id as a team, is named so before any visibility check), due date, note, state with `reason`; `resolved` needs `evidence`; `accepted_risk` refused for an agent (a person accepts risk). Answers a compact result (#2092): id, title, state, owner, due date, `changed`, `unchanged` and `history_written`, never the whole case; a gate decision identical to the newest one of its key is not recorded again (`unchanged: ["gate"]`); a committed write never answers an error; a move from an open state into `accepted_risk`, `resolved` or `mitigated_watching` (this tool, the single PATCH or the bulk endpoint) cancels every open work item and armed timer of the case, `needs_human` cleared, the result naming the transition and who made it, through `case_delete.cancel_case_work`, the helper a delete and a retired-asset resolve use (an agent's close keeps the item its run holds); a gate `answered` on a closed case is refused, nothing written (#2494). The case's work is its own items (key, `payload.ctem_case_id`, a simulation it records) and the open items that wait on them through `blocked_on`, up to `WAITING_DEPTH` (3) levels, an item whose every blocker is in that work (#4202): a fleet health `past_due` card keyed on the loop item, a gate-release item keyed on the gate, a card about that release; they are cancelled with the same result and `needs_human` cleared, so the `blocked_on` release of a cancelled blocker never reopens them; an item that also waits on something outside the case, or on another case's item, stays. The fleet health `past_due` cards about any item the close cancels (`fleet-health:*:past_due:<item id>`) end too, whether or not they wait on it, in the same session with the same result, `needs_human` and the ask cleared, their status events raised after the commit (`fleet_health_cards.cancel_past_due_cards_about`, #4383); a card in hand (answered, or claimed by a run) stays with its run. A one-off repair at boot (`past_due_repair.run_upgrade_repair`, once per repair version under an advisory lock and a Redis marker) ends the cards left open before #4383 on a done or cancelled item, and the open items whose key holds the id of a closed case (any prefix, an agent's `sla-brief:<case id>` included) filed at or before the close, held items and later work kept; a second run cancels nothing. A writer of an item about a case that cannot name it in its key still sets `payload.ctem_case_id`: the `blocked_on` walk is the net, never the link. The loop's own close does the same (#3337): a passing validation that moves an open case into `resolved` or `mitigated_watching` (`validation_record.record_validation`, so a rescan closed at source and a first measurement booked too) and a case resolved at opening on its inventory call `close_cancel.cancel_on_close` (actor `system`, the result naming the platform); a failed re-test that reopens files fresh items; `pending_decisions` answers `[]` for a case in a closed state. The issues recompute's own closes do the same (#3560): `apply_recompute` resolving an open case (asset inventory, fixed below the running versions, closed at source) and `remap_members` retiring every member. A system close also answers each open evidence request of the case (`evidence_request` event `answered`, evidence `obsolete: case closed by the platform`, `close_cancel.answer_open_evidence_requests`), so `open_evidence_requests` lists none; a person's close leaves them; a retired-asset resolve answers them too. A system close also keeps an item an active flow run holds (its work-item trigger names no run on the item). The case sweep heals the closes made before #3337 and #3563 (`cases_store.cancel_orphaned_close_work`, at most 200 cases a pass, count `orphans_closed`): a closed case with an open `ctem:` item created at or before its close gets `cancel_on_close` as the system actor with that close time: only the items, timers and evidence requests filed at or before it end, what came after stays open; an item filed after the close and an item a run or an active flow holds never select it, so a second pass is a no-op. A case closed after #3337 and before #3567 kept no open item and its evidence requests open: the same sweep then runs `cases_store.answer_orphaned_evidence_requests` (#3589, at most 200 cases a pass, count `evidence_requests_closed`), which selects a closed case whose newest `state` event is the system actor's close (a person's or an agent's close keeps its requests open) by a request whose newest event is `open` and at or before `state_since` and answers it as obsolete with the system actor; a request opened after the close stays open and never selects the case |
| `record_ctem_case_validation` | a validation or re-test reference (provider, ref, result, kind, mitigation_only) through `validation_record.record_validation`: passed or not_exposed resolves (mitigated, watching when mitigation only), failed reopens, the events raised after the commit; a pass that names devices and leaves out one still exposed closes nothing, and `left_open` names the devices left out (#7279, section 9bis); evidence older than the last reopening closes nothing, and `before_reopening` says so (#7343, section 9bis); answers compactly (#2473): id, title, state after the write, `state_changed` (with `previous_state` and `resolution_kind` when it moved), the `validation` entry recorded with its index and the `history_written` events, never the case re-read |
| `record_ctem_case_ticket` | a ticket reference (integration, key, url, status) through `ticket_record.record_ticket`: one entry per `(integration, key)` updated in place, a `ticket` event on change, never a state move; answers compactly (#2473): id, title, state, `state_changed`, the `ticket` recorded and the `history_written` events |
| `decide_ctem_case_remediation` | the remediation decision (CTEM-17, gate B, key `ctem.remediation.decision`): options with figures and the recommendation; rules in `services/ctem/decisions/remediation_decision.py` (see 9ter) |
| `merge_ctem_cases` | #2037: folds duplicate cases of one fix (`case_ids`) into `target_id` through `case_merge.merge_cases`, the rules of `POST /ctem-cases/merge`: every case named must be one the acting person sees and acts on (a view right is refused), the agent is the actor of each `merge` event; the survivor keeps its state, owner and scoping verdict and takes the keys, members, history and signals, and the most urgent priority with its earliest SLA except from a case scoped `proven not affected` (#5690, #6450), so a recompute maps them to it and no case reopens. The seeded loop orchestrators merge a duplicate into the case a person holds, else the oldest, and never delete it: `delete_ctem_cases` frees the fix key, so a case whose signals still match reopens at the next reconcile with a new SLA |
| `list_ctem_case_header_texts` | #5284: the texts each case header draws, for every case the acting person sees, open and closed: `product_label`, `threat_package_name` (newest `threat_package` event), `evidence_read` (the open agent read) and `next_check_action` (the armed loop reminder's step), with `needs_rewrite` (the fields holding a UUID, an 8+ hex id, a `CTEM <id>:` or `CTEM threat package -` lead, a tool name or an internal loop step such as "collect the task result"); `only_needing` (default true), paging by `offset` / `next_offset` (max 50) (`services/ctem/cases/case_header_rewrite.py`) |
| `rewrite_ctem_case_header_texts` | #5284: rewrites those four texts on ONE case, nothing else; each value is clean header text of at most 200 characters (`case_header_text.rewrite_refusal`, else refused, nothing written). Each change is a `note` event "Header text rewritten: <field>" (old value in `from`, new in `to`), the audit. The label is the case column; the package name a new `threat_package` event repeating the newest one; the agent read is answered `reworded (#5284)` and reopened with the new text, its reader kept; the next-check text is the reminder payload's `waiting_for`, its `action` (the step the agent carries out) untouched (#6700). Refused on a case the person sees through a view right only |

Header texts are clean where they are served too (#5284, `services/ctem/core/case_header_text.py`): `threat_package_of` serves the package name without an id or internal lead, `case_position` serves `evidence_read.what` and `.agent` cleaned (an internal step reads `what: null`), `case_stall.with_next_check` serves `next_check.action` cleaned (an internal step reads `null`). A stored value (`VALUE_WORDS`: `not_exposed`, `waiting_decision`) is written in words; any other snake_case word is a tool or a field, and its sentence is dropped whole with what follows it, never cut inside, since the rest could say the opposite (#6700). One list of texts holds both guards: `frontend/tests_e2e/fixtures/case-header-texts.json`. The frontend draws them through the same guard (`case-header-text.ts`), cuts a list of more than three names to two and "N more", and the why card always says why now (`case-why.ts` `caseWhyNowReasons`: exploited from KEV, likely exploited from EPSS 10% or more, exposure proven, relevant above the bar, primary assets, SLA past or within 3 days, never an indicative SLA; with none, the reason the case type stands for, and for a misconfiguration the reason of its trigger path: only `control_decay` and `mitigation_regression` say a control drifted, #6700. On `surface_drift` the sentence follows `surface_change`, served on each signal issue by `cases_view.surface_change`: `internet_facing_asset`, `public_address_asset`, `unknown_asset`, `new_host`, `new_port`, `tls_change`, null when the signal does not say). Existing cases are fixed by the CTEM orchestrator with the two tools above, never by a data migration.

Product spelling (#2037): an upgrade key of the same version whose product matches an open case's key once the vendor is set apart (`upgrade:-/minio@latest` and `upgrade:minio/minio@latest`, `upgrade:-/microsoft windows@latest` and `upgrade:microsoft/windows@latest`) joins that open case and adds its key there, in the recompute (`same_upgrade.same_product_key`, `_alias_owner`) and when a signal looks for its case (`open_cases.open_case_for_key`). Two known vendors that differ, two vendor-less names that differ, or another version never match; a closed case never takes an alias.

Dependency upgrades of one package (#3197): a signal whose fix is `upgrade:<repository>/<package>@<version>` (a Dependabot alert) or `upgrade:-/<package>@<version>` (a source naming the package and its fix) also carries the key's prefix (`CaseFix.family`). When no open case holds its exact key, `case_open._open_case_for_family` joins the open upgrade case holding a key of the same prefix whatever its version, under the prefix's advisory lock: the case keeps every key, its `fixed_version` and title move to the highest comparable version with a system `retargeted` event (from the old version, to the new key), never lower; a version that cannot be compared moves nothing (a readable one replaces an unreadable one). The earliest SLA and the most urgent severity win, as for any join. Two repositories or two packages stay two cases. Open duplicates written before this rule are not merged by the sweep (`duplicate_groups` pairs equal canonical keys only): they are folded with `merge_ctem_cases`, and every later alert joins the oldest open one.

Upgrade-case membership (#6328): an open `upgrade:` case found by the fix key (`_open_case_for_key`, or `covering_case` for a held signal) is joined only when one of the signal's assets (`case_join.signal_member_assets`: the assets its decision proved, a one-word `name` hop never among them, and the assets its evidence names) runs the case's product, as `case_versions.running_asset_names` reads it (software rows or the OS family). Otherwise the signal is parked `to_validate`, reason code `upgrade_asset_not_running_product`, the case key and id in `reason_params`. Doubt never refuses: a dependency signal (`affected_package`, `repository` or `case_fix.language_package`), a signal naming no asset, or a case whose running assets cannot be read joins as before.



A dependency upgrade names its product (#3485): a Dependabot alert's evidence carries `affected_package` and no `products` / `software` / `case_fix`, so `product_labels.product_label` falls back to `affected_package` (an npm scope such as `@scope/name` kept) when the source label and the signal's product name nothing. An open upgrade case opened before the fix with `product_label` null is labelled by the sweep (`backfill_product_labels`, at most `LABEL_BACKFILL_BATCH` cases per pass) from its signals' package; until then `case_versions.for_case` and `signal_versions_for_case` read the label off the signals (`signal_product_label`), so the version match reads the repository's package rows instead of reporting the running side blind.

Open decisions of a retargeted case (#3484): a `ctem:<x>:<case id>` decision records in its payload the case's `fixed_version` when it is filed (`filed_for_version`, `decision_retarget.with_filed_for_version` in `work_item.create_work_item`). When the target moves, through `_open_case_for_family` or the recompute's `add_keys` move in `cases_store.apply_recompute`, every open decision of the case filed for another version (one filed before #3484 counts as filed for the old version) gets a stamped note naming both versions and saying to cancel it with a note naming its replacement and file it again for the new version (a gate's question is never edited in place, #1606), and its payload `stale_target` true and `retargeted_to` (`decision_recheck.flag_open_decisions`, once per target). `get_ctem_case` `pending_decisions` answers `filed_for_version` and `stale` per decision (stale when flagged, or filed for a version the case no longer holds).

A flagged decision is never applied (#3496, `decision_retarget.stale_retarget`, read against the case's live `fixed_version`, the flag's `retargeted_to` when the case is unreadable): answered on its own card (`work_item.answer_work_item`), the answer is stored with `payload.answer.not_applied` = `stale_target` and a stamped note naming the retarget, the item keeps waiting with its ask and no transition is published, so the gate-answered listener never reopens the case's blocked step. At the retarget a flagged decision waiting on a group card leaves it with its own card back and a note (`decision_group_cards.release_stale_members`): a group left with no member is cancelled (`needs_human` cleared, result `RETARGETED_GROUP_RESULT`), a mixed group keeps its current members and its card is rewritten from them. `fan_out` also gives a flagged member its own card back instead of the group's answer, for a decision flagged before #3496.

A signal that joins a case outdates its open decisions (#5169, #6580). `flag_decisions_on_join` marks each decision filed before the join (`payload.stale_evidence`, `joined_signals`, `joined_at`) and asks the loop to run at once (`stale_decisions.request_recheck`, `ctem_case.rescope_requested`): one request per burst (`JOIN_BURST_WINDOW`, one minute), with no state change, so every signal of the burst is named on the decision. Every path that joins asks: a caller that publishes no events (the scope gate joining a hunt hit or a held signal at its recording, `_decide_rows`, `triage`, a repair) leaves the request on the session (`scoping/commit_events.py`), published once by `case_publish` after the root commit and dropped with a savepoint or a transaction that rolls back. The gate gets no event list there, so none of these paths raises `ctem_signal.triaged`. A signal that folded into an open member brings no new fact and flags nothing. A decision filed by a run that started before a signal joined, and that does not name it, is flagged at its filing (`flag_joined_during_run`). The stall sweep reads a `stale_evidence` decision like a `stale_target` one: it does not count as waiting on a person.

**Only a new fact outdates a decision (#7328, `scoping/join_facts.py`).** A joining signal that repeats what the members already say is attached and kept in the history; the decisions stand and no loop run is asked. New is a finding on another device or place, an affected version, a fix, a severity, a CVSS or EPSS rise (`new_facts`), a proof, a KEV or PIR match, an exposed service, a first active read, or a join that moved the case's severity or SLA. Members that cannot be read count as a new fact.

**The due date of a decision (#7328, `cases/decision_due.py`).** A `ctem:<x>:<case id>` decision filed with no date, or with one past the case deadline, is due at that deadline (`payload.due_from_case`). It moves with it: at once when a due date is chosen, a priority set, a signal joins or cases fold, and at each case sweep for the bulk writers and the decisions filed earlier (`decisions_dated`). An agent's earlier date is kept. A date a person wrote is never moved (`payload.due_set_by_person`). When the case deadline has passed, a decision with no date takes the hours of the case severity from now, so none is filed overdue. A grouped card is due at its earliest member.

**Work items of an open case (#7328).** `reap_work_items` never cancels an item a person is asked on, nor one about an open case by its `ctem:` key or `payload.ctem_case_id`; its context then shows no `auto_cancel_at`.

**Runs of a case (#7328, `fleet_views.case_run_clause`).** `GET /fleets/case-runs/{id}` lists every run that worked on the case: started by a case event, a loop reminder, an answered or released decision or an inbox item, or that filed a work item under a key of the case.

**Active PIRs (#7328, `scoping/active_pirs.py`).** A relevance verdict counts only the PIRs enabled in the Intelligence policy and still in OpenCTI. The finalize step scores the `pir` factor 0 for any other PIR, sets it not applicable when none is active, and refuses relevance by the PIR floor; `update_case` refuses `rule` `pir_bar` on such a PIR and drops its figures. A profile that cannot be read rules nothing out. Existing cases keep their record until the next analysis.

A close answered on such a decision is held, never applied: `payload.answer.not_applied` = `stale_evidence`, the item keeps waiting, the case goes back to `analyzing` and its loop runs. A held answer is always said. The answer route returns `answer_warning` (`stale_evidence`, `stale_target` or `rescope_requested`) and `answer_warning_count`; `decision_router.answer_decision` passes both on, so the Teams, Slack, Google Chat and WhatsApp cards, the answer link, the inbox and `record_decision_answer` word it as recorded, not applied. The inbox and the answer link also serve `held_answer`, and the card shows that answer and why in place of the options, which stay folded behind "Change the answer". On the case page, the Decisions block, its status chip and the Worked by card read the same held state (`gate-applying.ts` `useHeldGates`, `caseLoopWait` `held`), and name another gate or decision card first when one still waits for a person; `rescope_requested` still waits for its person there. The same close sent again on a `stale_evidence` hold writes nothing. A grouped member keeps the held answer on its own card, and its case runs again.

**A held answer waits for nobody while an agent can settle it (#7417, `services/work_item_held_answer.py`).** An item whose answer is held as `stale_evidence` or `stale_target` leaves the bell, the home notice, the "Waiting for me" filter and its counts, the "Waiting for you" inbox and the marks of the list and the graph; `case_waits` names the loop, not the person, unless another card of the case still waits for one (`case_stall.held_cards`). A new ask drops the stored answer, so the item comes back by itself. `rescope_requested` stays in every list: the person picks the scope. While no agent may run (AI off or no Enterprise Edition, `decision_ai_gate.platform_refusal`), nothing would settle the answer, so the item stays the person's in every list. The card, the toast and the chat notice then never say that the case is being checked again (`held_answer.ai_off`, `answer_warning_ai_off`): the card sends the person to the case, where Dismiss as not relevant closes the case and its open card. The stall sweep and the backstop of kept answers still read `answered_keeps_waiting_clause` alone.

**A held not-relevant close applies when the re-check changed nothing (#6580, `services/ctem/decisions/held_close.py`).** Once `update_ctem_case` commits a relevance record, `apply_held_answers` reads each held close of the case and sends it through `work_item.answer_work_item` again as the person who gave it (`payload.answer.by_user_id`), so the access rules, the `decisions` row and the "Gate answered" run are those of any answer. All of these are required:

- a person gave the answer, no component on their behalf, and the option is the not-relevant close (`is_not_relevant_close`): never an accepted risk, a resolve or a typed answer;
- the newest relevance record is later than the last join, names every joined signal in `signals` (`[{id, branch}]`) and scores under its bar;
- `signal_changes` finds no new advisory, package or installed version, asset or file, and `new_facts.new_relevance_fact` no new fact (KEV, PIR, proof of exploitation, a CVSS or EPSS rise), against the signals the decision was filed on;
- no exploitation report or CVE was recorded on the case since the first join, and its scoping did not turn to proven affected;
- the branch is known: the signal's `source_entry` is one an earlier signal carries, or the record names its branch and the last score before the join covered it (`branches` and `signals` of both records).

A clean hunt triage (`signals.clean_triage`, [ctem-fleets.md](ctem-fleets.md)) has no advisory, package, asset, file or branch: those checks are not asked of it, every other condition is. Any other hunt result, the rule's own hits signal included, keeps the close held when it joined or was recorded again since the decision was filed, even one that repeats a member and flagged nothing (#7328).

What is not known counts as changed. Any other signal naming no package version therefore always asks again, and so does one of another source entry when the last score recorded no `branches`. The applied answer keeps the time the person gave it, with `applied_after_recheck`; one case history note names the person, that time, the re-check and that the platform applied it. The tool answers `held_answers` (`applied`, else `changed` and `signals_not_counted`). A close answered after such a re-check applies directly.

Until that re-check, an agent cannot cancel a decision whose held close could still apply (`refuse_withdrawal`); a person can. When something changed, the decision filed instead opens its context with "Previous answer: ..." and what changed (`with_previous_answer`, `payload.previous_answer`).

An answer stored with `not_applied` is no answer for the lift guard (`work_item._refuse_lifting_decision_without_answer`): an agent write that reopens or completes the decision is refused until a person answers it again. `decision_group_cards.release_stale_members` runs its writes under one savepoint (`begin_nested`), so a database error there rolls back the release alone and the retarget commits.

Manual exposure (#2700): a `relevant_threat` signal (remediation `manual`) on a CVE keys on its exposure, `manual:vulnerability/<cve>:<products>:<assets>` from `evidence.cve`, `evidence.products` / `software` and `evidence.assets` (and the other asset keys), so two subject spellings of one exposure meet; its former subject key stays an alias. Before it opens a case, `case_open._exposure_case` joins the open patch case of the CVE (`patch:vulnerability/<cve>`), else an open upgrade case of one of its products (label or upgrade key, version and publisher set aside) whose running assets include every asset the signal names, and adds its key there; the usual join rule then keeps the most urgent severity and the earliest SLA. An asset or a product no open case holds still opens a manual case.

### 9ter. Remediation decision (CTEM-17)

No decision structure is stored on the case: the decision is the gate `ctem.remediation.decision` of the fleet catalog (CTEM-34), its outcome a `gate` event plus one `note` event listing every option. Rule, no model call: the gate is read from the fleet that owns the case, never from the caller's (`ctem_cases._gate_state`, #3611): the fleet its trigger path routes to (`case_routing.owner_view`), else the built-in CTEM loop fleet as the fallback owner, and the caller's home fleet only when neither resolves, so a caller in a looser fleet cannot pass a gate the owner holds; a level or pin of that fleet that makes the gate wait always wins (no fleet resolved, an unreadable catalog, or a fleet that does not declare the gate: it waits, and the reason names the level or pin and its source, e.g. "level full_gates, fleet CTEM loop", or "no owning fleet resolved"); otherwise, only when `risk_appetite.approval_threshold` is set, an expected loss above it (or unknown to the deciding user) waits unless the recommended option is a pre-approved runbook; with no threshold the recommendation is applied and recorded "decided by policy". A wait opens one `needs_human` work item keyed `ctem:remediation:<case id>` whose `ask` is the unified decision (`services/decision_ask.py`): question, options with their effect, recommendation; the answer is recorded with `answered_option`. Option figures come from OpenCRQ read with the acting user's identity; a user with no OpenCRQ access (`organization_context_opencrq._opencrq_connection` refuses) gets the options without cost or expected loss in the ask. The case trail (the `gate` event reason and the `note`) never carries a figure, whoever decides: every viewer of the case reads its history whatever their own OpenCRQ access, so the figures stay in the ask and the tool answer (`Decision.case_reason`, `outcome_note`). Tests: `tests/test_ctem_remediation_decision.py`, `tests/test_ctem_case_tools.py`, `tests/test_ctem_remediation_gate_owner_fleet_3611.py`.

The card the decision opens (#2174): an option's label (120 characters), residual risk (160), time to apply (60), runbook (120) and `not_priced_reason` (120) are refused when longer, naming the field, its length and its room, never cut. An option whose effect line, once its figures (or `not priced: <reason>`), residual risk, time to apply and runbook are joined, would pass the card's 400-character effect room (`decision_ask.MAX_EFFECT_CHARS`, measured with figures shown in a three-letter currency) is refused the same way at `parse_options`, naming the option and the composed length, so the effect is never cut (#2179). The runbook is on the effect line, so on the card and in the outcome note, whenever the option has one: `pre-approved runbook <runbook>` when `preapproved`, else `how: <runbook>` (#7187); only `preapproved` lets it skip the threshold wait. An option whose label or effect line holds what a person never reads on a card (a UUID, a hexadecimal id or SHA, a machine timestamp: `decision_ask.unreadable_reasons`) is refused at `parse_options` too, naming the option and the reason, before the case is locked and whether the decision waits or not; a card `normalize_ask` still refuses (a case title holding an id) is a `DecisionInputError`, so the tool answers `Refused: <reason>` and keeps "an unexpected error" for true failures (#2899). An option with no figure reads `not priced: <not_priced_reason>` (`no risk figures given` when the agent gave none) instead of `cost unknown`.

The card leads with the case facts (#4793): `summary` is required (at most `remediation_decision.SUMMARY_LIMIT`, 600 characters, refused when missing, longer or holding an id, never cut): what was observed (source, passive or active, date), what validation proved and how, why the decision is needed now. The ask's context is the severity and the summary, then why it waits in plain words (a waiting gate reads "Your fleet's settings ask a person to choose.", `GATE_WAITS_PLAIN`; its level, pin and fleet stay in `Decision.reason`, the case trail and the tool answer), and the reference rate line last, once, only when an option carries a figure. The work item description is the summary and the case link, the gate key, level and fleet in one trailing `References:` line (`decision_description`). The effect line reads `residual risk: <text>`; an unpriced option reads its residual risk and time to apply first and `not priced: <reason>` after them. Tests: `tests/test_ctem_remediation_card_facts_4793.py`.
Sourced figures only (#2935): each `cost`, `expected_loss_before` and `expected_loss_after` an option gives names in `sources` (an object keyed by figure name, each value at most 200 characters) the risk quantification scenario, what-if or treatment plan it was read from. A figure with no source, or a blank one, is refused at `parse_options` with the option and the figures named and a pointer to `not_priced_reason`, before the case is locked and before the gate or the approval threshold is read: an estimate never decides a case by policy, moves it to remediating or leads to a ticket. A partly priced option prints each figure left out as `not priced` (`cost not priced; expected loss 1,702 before, not priced after`), followed by `not priced: <not_priced_reason>` when the agent gave one. The seeded Loop Orchestrator and vulnerability prioritization orchestrator personas say so. Tests: `tests/test_ctem_remediation_unsourced_figures_2935.py`. The context opens with the case severity and the case's `sla_due_at` is the ask's `deadline`; a SLA already past is never the deadline (#4975): `remediation_decision.decision_deadline` gives a forward one (now plus the severity's `DEFAULT_SLA_HOURS`, none for an unknown severity) and the context states "SLA breached on <date>". `get_ctem_case` `pending_decisions` and the gate record read the card's `ask.deadline` first, then `due_at` (`gate_order.decision_deadline_of`), so both surfaces show one deadline. The `work_item.needs_human` payload names `waits_for_user_id` and `waits_for_group_ids`, so a listener reads who the decision waits for.

The version guard (`unverified_versions`): on an `upgrade` or `patch` case (`VERSIONED_KINDS`) an option whose label, residual risk or runbook cites a dotted version the case's fixed versions do not carry, without a `version_source`, is refused. Any other remediation kind (`restore_control`, `config`, ...) has no fixed version to compare with and skips the guard, and an IPv4 address, a CIDR, a host:port or a dd.mm.yyyy date is never read as a version (#2898). Tests: `tests/test_ctem_remediation_option_versions.py`.

Card quality barriers (#3024): an agent's write of a CTEM gate card (`require_person_ask`, next to `gate_order.refuse_run_pointer`) goes through `card_quality.refuse_low_quality`, which refuses, naming the field and the fix: an option label made of ids or keys; an internal field, tool or key name (`snake_case`, a code span) in the context, labels or effects (a name the question carries, a package for example, is the matter and passes); an option with no effect or an effect repeating its label; duplicate or near-identical options; options without a recommendation; a context repeating the question; filler and plumbing text; an empty question, context or option list. How the card reads is the agent's call (#6474): an acronym outside `KNOWN_ACRONYMS` the card never spells out is a write warning (`wording_advice`). The run pointer also covers logs, conversations and outputs. No barrier reads what an option does: reject and clean up, skip the validation, a ticket instead and do not run stay allowed (#3015). Remediation option labels made of ids are refused at `parse_options`. Tests: `tests/test_ctem_card_quality_3024.py`.

Irreversible options and owner preconditions (#2947): an option is `irreversible` when the agent declares it; a label that names an archive, a decommission or a deletion without the flag is refused with its fix (`_check_declared_reach`, #3024: declare the flag or reword the label), never flagged in the agent's place and never forbidden; the same holds for `tenant_wide` on a label that records or rates a control in OpenCRQ outside the case's scope (`names_capability_write`); `preconditions` (at most 3, 120 characters each, plain words) name what the organization requires before it is applied. A recommended option that is either waits for a person whatever the approval threshold, a `run` pin or a pre-approved runbook (`RemediationOption.needs_person`); only the Full autonomous level decides it by policy, and an unknown level fails closed. The card's option effect ends with `irreversible` and `before applying: ...`; the outcome note writes `Before applying option <key>: ...` whoever decided, `remediation_preconditions.remediation_preconditions` reads it back so the ticket the Mobilize step opens starts with the preconditions, and the archived-asset sweep (`case_asset_retire`) never resolves a case whose chosen option names preconditions: the archive is the fix being applied, a person closes the case.

A decision that fails after its case is read (#2930): the transaction is rolled back, so no gate event and no decision item are written. Unless the failure is a lock wait or a pool timeout (busy, retryable), `decide_ctem_case_remediation` then writes one `note` event on the case in its own session, naming the gate and the reason (the readable refusal text of a `ValueError`, else the class of failure, never an internal message), so the case history says the decision is still owed; the answer says the note was written and that a decision filed by hand instead must be keyed `ctem:remediation:<case id>`, the key the case page reads for this gate (`gate_keys.GATE_ITEM_PREFIXES`). A note that cannot be written leaves the answer at "nothing was changed".

### 9quater. Treatment plan in OpenCRQ (CTEM-18)

A decision is recorded in OpenCRQ as a treatment plan through four OpenCRQ provider tools on the procedures OpenCRQ already serves (`providers/opencrq/treatment.py`): `create_opencrq_treatment_plan` (`treatmentPlans.createTreatmentPlan`: name, owner, period, one-off and annual cost, rationale, first control moves), `update_opencrq_treatment_plan` (`updateTreatmentPlan`, partial: an empty value clears a nullable field), `set_opencrq_treatment_plan_moves` (`setTreatmentPlanScope`, replaces the moves) and `add_opencrq_treatment_plan_moves` (`addTreatmentPlanMoves`). A move is a control capability with its target strength rung and coverage bucket (L0 to L3, a target left out keeps that axis); OpenCRQ re-prices the plan after a change of its moves. No new OpenCRQ entity: the accepted residual risk is the evidence dismissal `risk_accepted` with a reason code (`update_opencrq_evidence_state`), its expiry the end date of the case's entry in the accepted-risk ledger ([ctem-accepted-risks.md](ctem-accepted-risks.md)). Every call carries the acting user's own OpenCRQ token (per-user JWT): a user OpenCRQ refuses gets that refusal and nothing is written for them. Gates: on a CTEM loop fleet the four tools are rules of `ctem.remediation.decision` (runs out of the box, a pin or Full human gates makes it wait, so the plan follows the decision without a second approval); on the risk budget desk they are rules of `opencrq.register.write`. Tests: `tests/test_opencrq_tool_contracts.py`, `tests/test_opencrq_risk_budget_desk_fleet.py`.

On the case (CTEM-18-UI, #1068): `create_opencrq_treatment_plan` answers the plan's OpenCRQ link (`Link:` line, `/treatment-plans/<id>`), and the fleet attaches the plan to the case with `update_ctem_case` `treatment_plan` {id, name, url} (`change_record.record_treatment_plan`: the id a UUID, the url the OpenCRQ page of that id, else refused; the same plan again writes nothing). No migration: one `treatment_plan` case event (`to` the id, `reason` the name, `evidence` the url). The case detail serves `treatment_plan`, the newest such event, as the exploitation reading (#936): id, name and link only to a viewer whose own OpenCRQ read is available, `{restricted: true, at}` to anyone else, and the history row of that kind carries no value for them. The case page shows it in a "Treatment plan" card (name linked to OpenCRQ, attach date; never blank) and the history line "Attached the treatment plan". The accepted residual risk and its expiry stay where they were: the accepted-risk card of the case and CTEM > Cases > Accepted risks ([ctem-accepted-risks.md](ctem-accepted-risks.md)). Tests: `tests/test_ctem_case_treatment_plan.py`, `frontend/src/pages/xtm-one/ctem/case-treatment-plan.test.tsx`.

Threat package state from the live graph (#1547): a threat package reads `validated` only when its stored page is the Grouping page, and that page is stored only once the Grouping resolves in OpenCTI's live graph. `update_ctem_case` `threat_package` runs `threat_package_live.verify_package` with the acting user's own OpenCTI access (`_user_creds`, never a system token): a live Grouping keeps its page, a Grouping found inside an open draft is recorded with that draft's page (`drafted`), one found nowhere or unreadable is refused and nothing is written. A package with no page reads `drafted` too. Packages stored before the check: `POST /api/v1/ctem-cases/threat-packages/repair` (administrators, `{"dry_run": true}` by default answers the count and the cases) re-reads each case's newest package stored with a Grouping page with the caller's access and writes a new `threat_package` event with the draft page (Grouping in an open draft) or no page (Grouping absent); a live or unreadable one is left (`unreadable` counts the latter).

Admin delete of cases (#1723): `DELETE /api/v1/ctem-cases/{id}` (`dry_run` query, default false) and `POST /api/v1/ctem-cases/bulk-delete` (`case_ids` 1-200 and/or a filter `states`, `opened_by` `legacy` | `signal` | `split`, `vertical`; `dry_run` default true; `reason`), administrators only (403 otherwise). `services/ctem/cases/case_delete.py`: the case row goes with its members and history (`ON DELETE CASCADE`); every non-terminal work item and every armed timer whose correlation key holds the case id is cancelled (the case UUID names one case, so the gate, validation, remediation, mobilize, fleet `:case:` and re-test keys and the `ctem-loop-reminder` timers are all found without a key list); each signal of the case goes back to the scope gate (`case_id` cleared, state `new`, decision cleared, in ONE `UPDATE` for every case of the delete under `lock_timeout` 10 s; #1950: no gate run and no OpenCRQ read inside the delete, whose per-signal `evaluate_one` held the signal locks for minutes on a case with a thousand signals); after the commit `decide_released` decides the released signals again in the background, 200 per transaction with one OpenCRQ read per reader (`_decide_again`), never opening a case, and a gate failure leaves them `new` for the on-demand pass; a delete that waits past the lock timeout on a recompute answers 409 with the reason and deletes nothing; the scheduled sweep regroups the confirmed ones, and since no case owns the fix key any more, the next case for it opens fresh with an empty history. One `audit_logs` row per case (`action` delete, `entity_type` `ctem_case`, `details.case` the summary, `details.reason`). The threat package's security coverage (`coverage_id` of the newest `threat_package` event) is turned off before the rows are touched (#2397, `retire_coverage`): `securityCoverageFieldPatch` `auto_enrichment_disable` true with the administrator's own OpenCTI access, in the package's draft when its page is a draft page, then live when that draft is gone; the Grouping is kept (#2328); `threat_package.coverage` of the summary and of the audit row says what was done (`action`), a failure or no OpenCTI access is named and never stops the delete, and a dry run names it and calls nothing. A draft-scoped OpenCTI write answered "cannot be found" on an object (not the draft) is explained as an object the draft does not hold (`OBJECT_OUTSIDE_DRAFT_HINT` in `opencti/_common.py`). `opened_by` reads the history as the Cases page does (`case-loop-reason.ts`): `legacy` is a case with neither a split nor a signal. The OpenCTI / OpenAEV member issues of a recompute-built case are not recreated by a recompute alone (recompute never builds a case, #1529): they come back only through their signals. Agent tools in the CTEM case set: `delete_ctem_cases` (the acting person must be an administrator, `dry_run` default true) and `bulk_update_ctem_cases` (one change on 1-200 cases, each checked as `update_ctem_case`). Tests: `tests/test_ctem_case_delete_postgres.py`, `tests/test_ctem_cases_api.py`. On the Cases list (slice 2 of #1723): each row of `GET /ctem-cases` carries `opened_by` (the same `origin` reading), the list's "Opened by" filter (`c_f_opened_by`: A signal, A split, Legacy); an administrator gets a Delete row action and a Delete selection action (`CasesDeleteAction.tsx`, drawn for no one else, no actions column for a non-administrator): the click asks `bulk-delete` with `dry_run` first, the confirm dialog shows the count and the dry-run summary (cases, open work items cancelled, timers cancelled, signals sent back to the gate) and the delete is typed back with the challenge code. The case page's More actions menu ends with the same Delete for an administrator (#1950, `useCaseDelete`, last row after a separator, destructive), whatever the case's state or origin; after the delete it goes back to the Cases list. A failed delete toasts the server's reason.

Threat package state from the review gate (#1573): the page alone never makes a package `validated`. `review_gate.review_outcome` reads the case's newest `ctem.analyst_review` gate event: `passed_automatically`, an answer by the analyst's mark, or an answered option whose WHOLE text is an approval (approve / accept / validate / publish, optionally followed by "and request coverage", "it" or "the package") is `approved`; an answered option whose whole text is a refusal (reject / refuse / deny / decline, optionally followed by "it" or "the package") is `rejected`; a leading word is never enough, so "Yes, but split the package first" or "No problem, publish it" stays `replan`; any other answered text (free text, another option) is `replan`; `waited` is `waiting`; an answer with no option recorded is `unread` and leaves the page rule alone. `threat_package_state(package, review)` answers `awaiting_review`, `replan` or `rejected` for those three whatever the stored page, else the #1547 page rule (`validated` or `drafted`); a case with no review gate keeps the page rule. A refusal or a re-plan stops only the package recorded before or at its answer (#1677): `cases_view.package_review` (what `threat_package_for` passes) answers no review when the case's newest `threat_package` event is newer than the newest `ctem.analyst_review` gate event and carries the draft page or no page, so the package the loop re-planned under the answer reads `drafted` (its `coverage_drafted` true when it has a coverage id) until a new review gate is written, which then decides as above; a Grouping page recorded after such an answer keeps `replan` or `rejected` (no approval covered it, and `verify_package` refuses it at record time). An option that names a retry in draft ("Retry in draft") is a re-plan, not an approval: only a whole-answer approval matches `approved` (#1576), and the new draft it produces reads `drafted` by the rule above. The repair route keeps `review_outcome` on purpose: it corrects only Grouping pages, which this rule still holds stopped. `coverage_requested` stays true for `validated` only; `coverage_drafted` and `draft_overdue` cover `drafted` and `awaiting_review`. `verify_package(..., review)` reads an open draft first while the review is not approved: the draft page is recorded, a Grouping found only live is refused (its page was never approved). The repair route reads the case's gate events too: a non-approved case's Grouping page becomes its draft page, or no page when the Grouping sits in no open draft; each corrected case names its `review`. The case page's Analyst review card shows `replan` and `rejected` as their own stages.

Attack path and blast radius (CTEM-23-UI, #1289): `get_opencrq_attack_path_reach` (`providers/opencrq/risk.py`) reads OpenCRQ's `supportingAssets.getAttackPathReach` for one supporting asset: the hops nearest first (each proven by an OpenAEV execution or inferred, with its simulation), the assets reached with their depth and criticality, and the primary assets behind them; hops unconfirmed past OpenCRQ's stale delay are left out. The triage analyst calls it on the matched asset with the highest impact and the orchestrator writes it with `update_ctem_case` `attack_path` (`exposure_paths.record_attack_path`: origin required, a hop with no end dropped, a nature other than proven read as inferred, capped at 40 hops and reached assets and 20 primary assets, replaced whole). Column `ctem_cases.attack_path` (JSON, `{}` until the first read; migration `c1289ctemattackpath1`). One `attack_path` case event per change, its evidence the counts alone. A hop also keeps `simulation_name`, `simulation_url` (an absolute http(s) page, else dropped) and `seen_at` (the ISO date of the execution, from OpenCRQ's last reported date). The case detail serves `attack_path` like the exploitation reading: asset names and the simulation name and page only to a viewer who reads OpenCRQ, else `Restricted`; the raw simulation id is never served; `null` before the first read. The case page shows the card "Attack path and blast radius" under "How it would be exploited" (`ctem/CaseAttackPath.tsx`): the origin as "Attack starts from", each hop with a Proven chip (high tone) or an Inferred chip (info tone), and for a proven hop "Proven by <simulation name>, <date>" (or "Proven by an OpenAEV simulation, <date>"), linked to the simulation page when there is one (UX round 1 on #1296).

Granted to the built-in CTEM loop orchestrators (vulnerability prioritization,
threat response, which run a case from `ctem_case.opened`, #891), the
Remediation Coordinator and the Mobilization Analyst (their tool lists only),
RBAC of the posture (the caller's integrations).
Every write is an event with the agent as actor.

Shipped in S2 (#11545): `backend/app/services/builtin_tools/ctem_cases.py`,
offered by `offers_ctem_case_tools` (built-in agent, slug above, XTM One
mode) in `agent_chat` and `assignment_engine` next to the organization
profile tool, acting for the person the turn or run acts for. Tests:
`tests/test_ctem_case_tools.py`, `tests/test_ctem_cases_postgres.py`
(manual split survives a recompute).

### 8.1 One CTEM group on any agent: `ctem` (#1748, #2443)

The built-in group `ctem` (`backend/app/services/builtin_tools/ctem.py`)
offers every signal tool (`record_ctem_signal`, `record_ctem_signals`,
`list_ctem_signals`), `triage_ctem_signals` (dismiss, restore or re-check, the
`POST /ctem-signals/triage` rule), every case tool and the administrator read
`list_ctem_attack_surface_passes` to any agent it is bound to, wired by
`ctem_tools_for` in `agent_chat` and `assignment_engine`, XTM One mode only.
The reach is the acting person's CTEM right (`services/ctem/core/access.py`,
#1748): an administrator or a `decide` right reads and acts on the
organization's signals and cases, a `view` right reads them and every write is
refused with the view-only message, checked at call time for the person the
turn or background run acts for, whatever tools the agent carries (#2441). A
person with no right gets no CTEM tool at all (`access.wires_ctem`).
`triage_ctem_signals` reaches exactly what `list_ctem_signals` reads
(`reader_scope`, agent reach): an administrator kept to their own by strict
admin access for agent tools or the Platform Health reach triages only their
own signals. `delete_ctem_cases` and the passes read stay administrator only.
A function the agent already carries by its built-in slug stays its own; the
group never offers it twice.

The case rules are the case tools' own: a case renders through that person's
source read, a case they see none of does not exist. `get_ctem_case`
(`ctem_read.build_case_read`) also answers `opened_by` (actor, time and how,
from the oldest `created` event) and `empty_sections` (the
reason each empty section is empty).

**The history past its newest 20 entries** (#6473, `services/ctem/reporting/case_history.py`,
both `get_ctem_case` handlers). Every served entry and every `history_written`
entry carries its `id`, the id a decision item names a change by. A case read
says how many entries there are (`history_total`, the versions record left out:
`running_versions.history` serves it) and where the next page starts
(`history_next_offset`, null when there is none). A call with a history argument
answers `case_id`, `title`, `state` and the history alone, never the other
sections again: `history_offset` and `history_limit` (1 to 100, default 20) page
it, `history_kind` keeps one kind (`history_total` then counts that kind;
`history_kinds` counts every kind of the case), and `history_id` answers one
entry whole with its place in the history (`history_offset`). Entries are ordered
by `at` then `id`, newest first, so chained pages serve each once; an entry
written between two pages moves the older ones down by one, so the next page can
repeat an entry, never skip one. A page also stops before the answer budget
(`_ANSWER_BUDGET`). The rules are the first page's: the case must be served to the
person, each entry goes through `cases_view._event` and its redactions, and
an id of another case is a miss.

`list_ctem_cases` and `get_ctem_case`
answer the same `scope` block as `list_ctem_signals` (`dev-docs/ctem-signals.md`
section 5, #1359) for the signal members of a case, read by the case view's
rule (`cases_view.signal_members`, the admin flag alone); under `own`,
`hidden_by_scope` counts the case-bound signals the person does not see:
across the organization for `list_ctem_cases`, bound to that case alone for
`get_ctem_case` (its note then says "on this case"). `list_ctem_cases` also
answers `scope.hidden_cases`, the open cases the person is refused, and
`scope.unjudged_cases` with `scope.view`, the ones their view could not judge
now (#2113); a `null` aggregate on a case means unknown for this reader, never
none (section on scope-limited aggregates above).

`list_ctem_cases` answers which cases closed since a date, and why, in one
short call (#6996, `builtin_tools/ctem_case_list.py`):

- `state_since_from` (ISO 8601, UTC when it names no zone) keeps the cases that
  entered their current state at that time or later. A case with no state date is
  left out, and `left_out_undated` counts those the other filters kept.
- `resolution_kind` (`RESOLUTION_KINDS`) and `remediation_kind`
  (`REMEDIATION_KINDS`) keep the cases of that kind. An unknown kind, an unknown
  `sort` and a malformed date are refused, and nothing is listed.
- `sort=state_since` puts the most recent state change first, the undated cases
  last. The default stays the priority order.
- These filters run in `cases_view.list_for_viewer`, before paging. Like
  `state` and `priority` they narrow `matched`, never `counts`: only `asset`
  narrows the counts by state.
- `compact=true` answers `COMPACT_CASE_KEYS` (`id`, `title`, `state`,
  `state_since`, `resolution_kind`); `fields` keeps the named keys of `CASE_KEYS`
  (of the compact ones with `compact`), as on `list_ctem_signals`. A read whose
  keys are not answered is not made: the case history (`asset_count*`,
  `version_*`), the inventory's running versions (`version_*`) and the routing
  backlog (`catch_up`). A key added to a case row goes in `CASE_KEYS` too.

`list_ctem_attack_surface_passes` (`ctem_repair.py`) serves
`GET /ctem-signals/attack-surface/passes` for an administrator (anyone else
gets that fact and nothing runs). The built-in CTEM case agents (section 8)
carry it by their slug when they are not bound to `ctem`.

`get_ctem_stage_assessment` (`ctem_stage_assessment.py`, #2936) serves
`GET /ctem/stages/{stage}/assessment` to an agent, plus `history` (1 to 10)
earlier assessments newest first, each with `generated_at` and `stale`, read
with `ctem_metrics._recent_vertical_artifacts` (an unreadable run skipped, as
the route does). It reads the acting person's own stage analyst runs only
(`hide_runs`), and answers `status` `ready`, `generating`, `pending`,
`not_assessable`, `no_module_account`, `ee_locked` or `unavailable`, never an
invented score. The Posture Orchestrator holds the whole group; the Loop
Orchestrator and the five stage analysts hold it scoped by
`builtin_allowed_tools` (the analysts read their previous assessment for the
trend). `tests/test_ctem_stage_assessment_tool_2936.py` pins that every seeded
agent whose persona names stage assessments holds it.
A stage analyst asked for one fact (Posture Orchestrator, points 3b and 3c) sets
`is_stage_assessment` to `false` in its result: neither the route nor the tool
serves that run, in the latest read or in `history`, and a person with only such
runs reads `pending` (#7534). A result without the field is an assessment.
`tests/test_ctem_stage_fact_answer_7534.py` pins it.
Tests: `tests/test_ctem_group_tools.py`, `tests/test_ctem_read_tools.py`,
`tests/test_ctem_repair_tools.py`.

### 8.2 Former groups `ctem_read` and `ctem_repair` (#2443)

`ctem_read` (#1337) and `ctem_repair` (#1778) were merged into `ctem`:
migration `s2443ctemgrp01` rewrote the stored agent and assignment bindings,
and an API call or an agent import naming a former id is refused with the
valid ids (`validate_builtin_tool_ids`). A former read-only binding never writes
beyond the acting person's right: the writes are checked at call time (#2441).
The inventory read `list_ctem_assets` (#1782) is replaced by the organization
inventory functions (`search_assets`, `get_asset`, `lookup_assets`, whose rows
keep each source's `source_ids`, #2385). The two one-off repairs
(`POST /ctem-signals/attack-surface/repair-new-hosts`,
`POST /ctem-cases/threat-packages/repair`) left the agent surface and stay
administrator REST routes.

Times later than the write (#6088): `update_ctem_case` reads the explicit UTC
times in `evidence`, `note` and `reason` (`app/services/time_after_write.py`:
ISO 8601 with an offset, or `HH:MMZ` / `HH:MM UTC` with the date beside it, else
dated the day of the write) and names those later than the write plus 60 s in
its answer, as `time_after_write` and `time_note`. Nothing is refused, the text
is stored as written and nothing about its times goes to the case history
(#6496). The check does not tell a plan from an observation: the note says a
planned time is fine and that a time with no date next to it is read as the same
day's, and the agent judges. The shared-state writer answers the same line
through `value_times_after`, which skips the leaves under a planned key
(`due_at`, `next_check_at`). Work item notes are not checked. The task-result
readers (`get_task_result`, `get_full_task_result`) run the same check on a
delegated answer against the task's `completed_at` and add one `[platform]` line
naming the times, with the same neutral wording.

## 9. UX decisions (round 1, 13 Nov 2026)

1. Command center widget: in the default layout right after Act now, as a
   compact full-width row; saved layouts unchanged; not configured = one
   dismissible setup row.
2. Board shape: a flow strip with ageing bars, not a Kanban (a Kanban
   duplicates the list; drag would bypass owner, evidence and expiry).
3. Case page: Issues first, always; assets and history in the right column
   at >= 1440, under the issues below it.

## 9bis. The loop: cases opened from signals, updated on events, closed on proof (#857)

The third brick of the spine: signal (`dev-docs/ctem-signals.md`) -> reconcile and scope gate (`dev-docs/ctem-scope-gate.md`) -> case. Rules in `services/ctem/cases/` and `services/ctem/scoping/`, no model call.

**Model (migration `c857ctemcaseloop1`, additive).** A case carries `trigger_path` (the path of the signal that opened it; `new_vulnerability` for a case from the two readers), `risk_scenario_ids`, `severity` (P1 to P3), `sla_due_at`, `sla_breached_at` (set once), `tickets` (`[{integration, key, url, status, at}]`, written by CTEM-19), `validations` (`[{provider, kind, ref, result, at, mitigation_only, note}]`, newest last, 50 kept), `validation_plan` and `resolution_kind` (`not_exposed`, `mitigated`, `fixed`, `accepted_risk`). New state `mitigated_watching`; new remediation kinds `close_exposure`, `decommission`, `rotate_credential`, `restore_control`, `supplier_action`, `restore_coverage`; new member source `signal`. Existing cases read as path `new_vulnerability` with no origin signal. The list and case reads (`GET /api/v1/ctem-cases`, `GET /api/v1/ctem-cases/{id}`, `list_ctem_cases`, `get_ctem_case`) return these fields as stored, the same for every viewer: ids, enums, dates and references, never a source issue's content.

**Opening.** A signal the scope gate leaves `confirmed` with outcome `case` opens the case of its fix in the same transaction (`signal_admission.evaluate_after_record`), or joins the open case with the same key: one case per remediation, every origin signal a `signal` member. The lookup and the insert run under a transaction advisory lock on the key (`open_cases.hold_key_lock`, #2558), so a listener delivery, a drain pass and a recompute that open one fix meet on one case; a vulnerability patch keys on its CVE id (`patch:vulnerability/cve-...`) whether the subject is the CVE, its STIX id or a name, and joins an open case that holds the older spelling. The sweep folds any open duplicates of one fix into the oldest case (`merge_open_duplicates`, a system `merge` event through `case_merge.merge_cases`). Two open cases are duplicates when they share their primary key (`keys[0]`, canonical spelling) or share a key and the same `remediation_kind` (`duplicate_groups`, #6408): a key a case holds only as a secondary key never groups it with a case of another fix kind. A merged duplicate that was `waiting_decision` loses its decision card with the merge, so the survivor's open remediation decisions are superseded and its loop asked again naming the merged cases (`supersede_after_fold`, note `duplicate_refile_note`). A patch signal whose subject is a device (`asset`) and whose evidence or subject names exactly one CVE (`signal_cves`) keys on that CVE's patch key too (#5409), titled `Patch <CVE>`, the device a member; its former `patch:asset/<device>` key is never an alias, so a per-device case that may hold other CVEs never joins it (the sweep below folds a single-CVE one); a device signal naming two CVEs or more keeps its per-device key, unless it names one fix (#5558, `device_fix_of`): the evidence's `recommended_update` when it is a plain short value (never an advisory paragraph), else its `fixed_version` with the product the signal reports; it then keys on `patch:fix/<product>/<fix>`, titled with the fix (`Apply <fix> to <product>` for a version), so every device that needs that fix is a member of one case and two CVEs of one fix on one host are one decision. The same sweep step folds an open per-device patch case whose signals name exactly one CVE into the open patch case of that CVE (`device_patch_folds`, reason `DEVICE_MERGE_REASON`), the most urgent severity and the earliest SLA kept and its tickets moved by `merge_cases`; with no open CVE case, the per-device cases of one CVE fold into the oldest, re-keyed and retitled on the CVE. Then an open per-device patch case whose signals name two CVEs or more and one common named fix folds the same way into the open case of that fix (`device_fix_folds`, reason `FIX_MERGE_REASON`), or with none the per-device cases of one fix into the oldest, re-keyed and retitled on the fix; a per-device case with no common named fix stays (#5558). Key: a software subject on a vulnerability path is `upgrade:-/<product>@latest` (the reader's key, so both meet); any other is `<kind>:<subject kind>/<subject ref>`, the kind from the trigger path. Severity, SLA (`sla_hours` of the decision record, else P1 24 h, P2 72 h, P3 30 days) and risk scenarios come from the decision record; a joining signal keeps the most urgent severity and the earliest SLA. The signal moves to `case_opened`. Paths `proven_exploitable` and `mitigation_regression` open with a validation plan.

**After a device fold, one card naming every member (#5572).** Each per-device patch fold of the sweep (#5409 CVE, #5558 fix) ends with `case_fold.supersede_after_fold`: the survivor's open `ctem:remediation:<id>` cards are cancelled by the platform (`_platform_cancel`, never a person's cancel), a note names the fold, and one `loop_requested` row asks the loop to file one decision naming every member device. A card a person answered is no longer open and is never touched; a card a run holds stays with it. The cards of a merged case (`case_merge.cancel_merged_work`) carry `_platform_cancel` too. A per-device case closed `accepted_risk` is never folded (the sweep reads open states only): its device stays accepted, never asked again on the CVE case, which gets one note naming the device and its case.

**Devices that only leave a control case ask nothing (#7550).** `control_members.record_control_members` answers a `MemberMoves`: the devices that joined, were recorded and wait outside the case, reopened, or left. `control_cases.fold_device_controls` passes it to `supersede_after_fold` apart from the cases folded, so the note, the result of the cancelled card and the `loop_requested` reason say "12 device(s) left" and never count a device that left as a case folded in. When devices only left, the card is superseded and the loop asked only if a remediation card is open, since it still names them. With none open, no note and no request is written, so nothing holds back the request of a device that joins within `LOOP_REQUEST_WINDOW`; the `issue_closed` rows say who left and why, and the open screens are refreshed.

**Device folds read relevance; one fix is one case (#5606).** The duplicate sweep reads the CVEs scoping placed below the bar (`device_patch_folds.below_bar_cves`: a patch case on the CVE resolved `not_relevant`, or the newest `relevance` record of a case on it not relevant; a CVE any case records relevant is never below the bar). A below-bar CVE is never a fold or re-key target (`relevant_cves`, known-exploited first); a per-device case's CVEs and fix include those its device's signals on other cases name (`device_related_reads`), so a row that kept only its latest CVE still folds on the relevant one. A survivor an earlier sweep re-keyed on a below-bar CVE (`is_below_bar_survivor`) is a fold candidate again and loses that key on its re-key. A re-key records the CVE in a `cve_record` event, read back as the case's `recorded_cves` and added to `cve_ids` / `kev_cve_ids`. Open single-CVE patch cases whose signals name one common fix fold into one case of that fix (`cve_fix_folds`, reason `single-CVE patch case of the same fix (#5606)`), with the same card supersede; an accepted-risk per-device case stays as #5572 says.

**A vulnerability opens the case of the update its source names (#7356).** A signal on a vulnerability whose evidence names one update (`fix_resolution.device_fix_of`, the rule of #5558) keys on `patch:fix/<product>/<update>` and holds the CVE key beside it (`CaseFix.extra_keys`), so the CVEs one update fixes are one case from the start, each one a member. With no single named update (none, an advisory paragraph, several products) it keys on the CVE as before. `scoping/named_updates.py` holds the rules:

- **Join.** The open case of the CVE first, unless every update it works is another one (another product line), else the open case of the update (`case_of`). A case opened on the CVE before this rule takes the update as a key at its next sighting, unless its signals name another update; its title and state stay.
- **One CVE, two product lines.** Two cases. The CVE key is on one of them only, so the sweep never reads them as duplicates. `GET /ctem-cases/{id}` names each to the other in `same_flaw_cases` (`{id, title, cves}`), shown under the facts of the case page.
- **Closed cases.** A close answers for the CVEs its case held, never for the next CVE of the same update (`closed_keys`).
- **Accepted risk.** An acceptance recorded outside a case, or widened, takes the signals it covers out of the open case of an update that has other work left (`cases/acceptance_leave.py`); they are held on the acceptance until it ends. A case it covers whole stays open: its own decision closes it.
- **Upgrade.** No migration and no pass over the open cases: a stored case changes only when one of its signals is seen again. Cases that already share an update fold through the sweep of #5606, which this rule does not change.

**A signal an accepted risk covers joins no case (#5935, #5971, #6703, #6744).** `case_open.open_from_signal` and `join_held_signal` ask the accepted-risk ledger under the key lock, before any join or opening (`accepted_sightings.hold_on_accepted`). What an entry covers, when it stops holding and how it is changed: [ctem-accepted-risks.md](ctem-accepted-risks.md).

How a person's decision is compared (`decision_devices`, #6703), for an acceptance and for a close by decision (#5961):

- A decision about a flaw or its fix (`compares_devices`) covers devices, compared through the inventory asset each name resolves to (`settled_devices.devices_covered`), so a renamed or re-enrolled computer the inventory folds stays covered. For any other subject (a threat, a blind spot on a device) the subject is what was decided: a signal on the same subject is held, reason code `accepted_no_new_fact` or `decided_no_new_fact`.
- A signal that names no device is held only when a member about the same subject named none either.
- When the inventory cannot be read nothing is decided: the signal stays `confirmed` with no case, and the next sweep decides it. The devices are compared last, only when nothing else sends the signal on.
- A signal keyed by its subject is updated in place by a later sighting, which replaces the devices it names. On a member of a closed case about a flaw or its fix, the member keeps the devices the case closed with (`member_devices`, #6728):
  - every device named is one the case held, whatever name it goes by (the comparison above): the member is updated, its devices kept, nothing is decided. A list that only shrinks takes no device from it;
  - a device is new: the sighting is recorded under a key of its own (`<path>:member:<signal id>`), naming only the devices the case did not hold, and the gate decides that signal as any other. The member and its case are not touched. A source that names one device per sighting and alternates opens one case, once;
  - the inventory cannot be read: nothing is decided. The member names the new devices beside its own until the settled recheck reads the sighting again.
- The inventory is read only for a name not compared before. The `covered_devices` event of the case keeps what the signal said at the decision and what each later name was found to be (`same`, `apart`); its `to_value` is `compared` once nothing is left to compare. The event is served to no reader. `note_covered` still writes it when a signal leaves its case for a changed claim (#6416).
- The settled recheck also reads the events not compared yet, those written before #6728 included (`ix_ctem_case_events_covered_waiting`, same bounds, each marked once): the member gets its devices back and a new device goes to the gate. A close whose members changed before #6703 covers what they name now: nothing recorded what they said.
- A threat and a blind spot are updated in place.
- A member of an open case about a flaw or its fix (`open_devices`, #6739) loses a device only when its source sends its whole list without it, or when the device is checked:
  - `SignalInput.whole_device_list` says the sighting names every device the source has for this finding. The reader of a finding the source keeps under an id of its own sets it. The list replaces the stored one. A device it leaves out, whatever name it went by, leaves the evidence and the gate decision, and the case history says so (a `note`). When the inventory cannot be read both lists are kept until a later one can be compared;
  - any other sighting speaks for the devices it names. A device the signal does not hold gets a signal of its own (the same `<path>:member:<signal id>` chain), which the gate decides and which joins the case. A sighting of some of the devices never changes the running version read for the others: the version and the date of a signal hold for every device it names, and the unaffected close reads them;
  - who sends what, for a signal whose subject is a flaw or a software:

    | Caller of `record_signal` | List |
    | --- | --- |
    | the OpenAEV and OpenCTI case readers (`source_signals`) | whole (an OpenCTI vulnerability names no device) |
    | the findings of an asset sync (`code_findings`: Defender, scanners, Snyk) | whole: one finding, one device |
    | the Wiz findings (`providers/wiz/signals.py`), the dependency matches (`dependency_matches`) | whole: one finding, one resource or repository |
    | a webhook delivery under the id of its finding (`signal_listeners`: Dependabot, Wiz, Aikido issue) | whole |
    | a delivery keyed on a CVE (OpenCTI `has`) or on an issue group (Aikido) | one part per sighting |
    | an agent's tool, the API, a side finding of a case | one part per sighting |
    | a refused signal replayed | as it was sent |
    | the custom webhook sources | names no device |

  - every other caller records a signal whose subject is the asset, the identity, the supplier or the threat: it never changes device.
- A signal joining a case folds into an open member only when both name the same devices, those the inventory lacks included (`advisory_members.unmatched_devices`, #6739). A signal that carries a device id is compared by that id, never by the name (#6688).
- On the case that a signal naming an accepted device and a new one opens, `accepted_names` marks the accepted device `accepted` in the asset table, so it is not asked about again. An acceptance that did not weigh a fact of that case marks nothing there.
  - A row the case settled on an inventory asset is compared by that asset, never by the name the case gives it (`devices_covered(pinned=)`, #6688): `macbook-pro (aaaa1111)` is no inventory name, and the name of a renamed device may be another asset's.

**A pass covers the devices it names (#7279).** `record_validation` reads the devices of the case and which are still exposed off its asset table, with no viewer (`case_asset_table.device_rows`), so the page and the close agree. What a pass names and proves is in `ctem/cases/pass_coverage`.

- A pass that names devices (`running_versions`, `run_order`, or a name kept in `checked_assets` when its row had no version or was past the cap) closes nothing while it leaves out one that is still exposed: `passed`, `not_exposed` and `mitigation_only` alike, since `mitigated_watching` leaves the open work too. The pass is recorded, the case keeps its state, and the devices left out are in the entry (`left_open`), in the history and in the answer of the tool. The scope and the count it states never stand for a device it does not name.
- Still exposed (`still_exposed`): a source reports the device open, or the table reads it `exposed`, or nothing reads it and an open member names it. A device that is fixed at its source, not affected, accepted for every flaw of the case, no longer listed, or named by OpenCTI alone does not hold the close. A host a pending evidence request asks about is read too (#7276, `case_input`), and holds it only when a source or a reading proves it exposed.
- The devices a check proved exposed are devices of the case (#7484), so a pass on one of three proven servers closes nothing and `left_open` names the two others.
- A close that is undone reopens its issues (#7484, `cases/undone_close`): when a person, an agent or a failed check reopens a case, the issues whose newest `issue_closed` event is of the instant of that close open again in the same write, each with an `issue_reopened` event. An issue its source closed stays closed. `repairs/reopened_issue_backfill` does it once, at the worker's start, for the open cases an earlier build reopened without their issues: every issue closed by "host declared since" and a check that still proves the exposure. It writes issues and their events alone: no state, no card, no notification, no run.
- A pass that names no device closes as before (a source re-scan, an OpenAEV run on a group); `left_open` then only says which devices are still exposed. A `run_order` that matches no device of the case holds the names of groups.
- Several passes add up. The one being recorded covers every device it names; an earlier one covers a device until a source lists it again or a later check proves it exposed.
- The same provider and reference again is judged again when it names a device more, or when the first answer closed nothing and this one does. When it names other devices, both entries are kept.
- Names are compared through the inventory (`devices_covered`), so a hostname, its FQDN and a former name are one device. When the devices of the case cannot be read, a pass that names devices closes nothing and says so.
- A later sighting reopens the case (`reopen_on_sighting`, called by `evaluate_after_record`) when a check closed it, that check names devices, and a source lists since a device it did not name. This includes the cases closed before #7279, at their next sighting. A case a person closed is never reopened this way. Each case takes a token of the per-minute opening budget, so one sync starts no burst of runs; the others reopen at a later sighting. One `ctem_case.reopened` event is raised: once open, a case has nothing more to reopen.

**A pass recorded before a reopening proves nothing of what was reopened (#7343).** The pass stays in the history and takes the mark `before_reopening` (`{at, devices?}`, `ctem/core/reopened_proof`).

- The writer of the reopening sets it: `case_history.transition` and the two writers of `cases_store`, through `case_history.overrule_passes`, when a case leaves `resolved` or `mitigated_watching` for an open state. An accepted risk that ends overrules nothing.
- `devices` holds the names the reopening is about: the devices a failed check names, those a source reports again, those of a later sighting. The other devices keep their proof. Without it, the mark is on the whole case (a person's reopening, a failed check that names no device).
- `heal` of a wrong asset retirement (`case_asset_retire`) keeps the proofs: it undoes a close no check made.
- Every reader honours the mark: `check_results.passing` (the close of an agent), `case_check_evidence` (the device rows), `validated_versions` and the pass coverage of #7279. A person can still close the case by decision; it is never recorded as proven by the old pass.
- Evidence older than the reopening, recorded after it, is kept with the same mark and closes nothing: its `observed_at` decides, else the same answer on the same reference. A source re-scan and a pass that names one more device are new evidence. `record_ctem_case_validation` says so in `before_reopening`.
- `repairs/reopened_proof_backfill` marks at the worker's start the open cases reopened before this rule. It writes the mark alone: no state, no event, no run.

**A case's checks are served in steps, each with the page of its proof (#7475).** `ctem/reporting/validation_steps` reads the stored checks and the history; it stores nothing and changes no state, result or decision.

- `validations[].step` is `exposure` (the check says whether the weakness is there) or `retest`: evidence of type `remediation`, a check after an `applied_change` event, or one after a proof when its own evidence is not `exposure`. `kind` alone never decides.
- `validations[].earlier` marks a check older than the last reopening, whatever its result. Two proofs of the exposure stay current: the one made while the case was closed, which is why it was reopened, and the newest conclusive check of the case, even when it is older than the close. A newer pass or a newer proof folds the second one; a pending or inconclusive check does not.
- `validation_contradiction` (`{closed_at, check_at}`) is set when the newest conclusive check (#7451) proves the exposure after a close no check made. The page then says that the decision is no longer current.
- `record_ctem_case_validation` takes an optional `source` (`{platform, type, id, url}`), kept as `ctem/cases/check_source.parse` checks it. An address is kept only when it is http(s) on a host of that platform. A check without a source is recorded as before, and the answer says so in `source_missing`.
- `validations[].link` is `{url, opens, type, platform}`. `opens` is `record` (the proof), `device` (only the device it is about) or `run` (the agent run that read it, for a viewer who may open it); `device_link` is the device beside a run. `inventory/record_links.record_link` builds every address from the source catalog and `aev_ui_url`. No reliable address: no link.
- A stored OpenAEV id says neither simulation nor atomic test. `ctem/cases/check_source_types` asks OpenAEV once per id in the background and keeps the answer as the check's `source`; a page view never asks. Until then the check has no link.
- A viewer who cannot read the platform of a check gets no id, reference, address or source record of it, in `validations`, the history, the device table and the running versions alike (`without_records` runs on the finished answer): `restricted` is true and `ref` is empty. The result, the date and the device names stay. This holds for the API and for `get_ctem_case`.
- The note of a planned scan is served without the issue number stored before #7475; the stored text is not rewritten.

**A case closed as not relevant holds a settled score, or the devices it covered (#5902, #6685).** When no open case holds a fix key and the #5618 passive hold did not apply, `open_from_signal` reads `settled_relevance.hold_on_settled`: when the newest resolved case of the key closed `not_relevant` and its newest `relevance` record says not relevant (its `relevant` verdict, else its score under its bar), a signal (active or passive) that brings no new fact opens nothing. It goes to the watchlist with reason code `settled_not_relevant` (`reason_params`: `case_id`, `score`, `bar`, `resolved`) and the resolved case records it as a `signal` event, no state change, no gate, no SLA. A new fact opens a case as before: a KEV flag or exploited-in-the-wild none of the members carried, a PIR match none carried, a proving path or verdict, a CVSS rise of `CVSS_STEP` (1.0) or an EPSS rise of `EPSS_STEP` (0.1) over the members' highest, or a score when the members held none. A score is compared with the members' highest from the same source (#6438): the signal's `source_provider` for a score of its evidence, else the source the gate recorded (`opencti`, `opencrq`). When the settled case holds that score from other sources only, the difference is no new fact. A case closed `not_relevant` without a relevance record (an exposure proof, a person's dismissal) does not hold the key.

What the close holds follows `below_bar_settled` (#6685; a record without it takes the flag of an earlier record with the same score and bar, and a scoring run keeps its first flag, #7177):

- `true`, or no flag: the key, whatever the device, because the score stays below the bar even when the software is exposed. The reason the person closed the case for (its device was deleted, for example) changes nothing. One more new fact counts for a known exploited flaw: an affected version proven on a device no close covered. The proof is a hop with `version_verified` on that device, or a version the evidence states (`stated_versions.has_version_fact`, not at or above the fix beside it), which counts for every device the evidence names.
- `false`: the devices the close covered, nothing else, with reason code `not_relevant_same_devices`. A signal that names any other device opens a case. A signal that names no device is held only when a member about the same subject named none either.

The devices covered are those of every `not_relevant` close of the key, back to the last case resolved another way (`closes_for_key`). `settled_devices` reads the names of a signal from its subject when it is an asset, its evidence and its decision, and compares the inventory asset each resolves to (`signal_assets.affected_hosts`): a short and a full name are one device, two devices that share a name are two. When the inventory cannot be read, nothing is decided: the signal stays `confirmed` with no case and the next sweep takes it again.

Every hold names its rule in `decision.hold_rule`. The holds decided before the devices were compared name none: `settled_not_relevant` before #6685, `decided_no_new_fact` and `accepted_risk` on a case before #6703. The `settled_recheck` background pass (`settled_recheck`) reads each of them once, through `ix_ctem_signals_case_hold`. A signal held for a device no close or acceptance covered goes back through the scope gate, at most `OPEN_MAX` (10) a run, one run every `REST_SECONDS` (10 minutes); the others get their rule, and the closed case no event. A new sighting decides a held signal again outside that bound: the per-minute opening budget (`opening_budget.take_opening_token`) bounds those openings, and the devices of one key give one case.

A device signal naming several CVEs is keyed on its device or on the shared fix, not on its flaws, so `settled_cases` looks each CVE up (#6438): the newest resolved case of the CVE key, else the settled case of the signal's own key when one of its members names that CVE. The signal is held only when every CVE is settled and none of the settled cases meets a new fact; each of them records the `signal` event. When one holds on its settled score and another on its devices (#6685), the reason code is `not_relevant_several_cases` and the reason names which case holds for what. One CVE that is not settled, or that an open case works, opens a case as before. `evidence.found_on_case` never holds a signal by itself: a side finding can name another flaw.

**A fix key a person closed by decision opens no case on the devices decided, with no new fact (#5961, #6703).** When no open case holds a fix key and neither the #5618 passive hold nor the #5902 settled hold applied, `open_from_signal` reads `decided_hold.hold_on_decided`: when the newest resolved case of the key closed `closed_by_decision`, the devices the signal names are among those decided, and the signal brings no new fact, it opens nothing, active or passive (the decision is about the remediation, not about exposure). It goes to the watchlist with reason code `decided_same_devices` (`reason_params`: `case_id`, `resolved`, `cvss_step`, `epss_step`, `known_exploited`), or `decided_no_new_fact` when no device was compared, and each case that covers one of its devices records it as a `signal` event, no state change, no member added, no gate, no SLA. A new fact is what `new_facts.new_relevance_fact` counts against the members' facts (KEV, PIR, proof of exploitation, a CVSS rise of 1.0 or an EPSS rise of 0.1 over the members' highest from any source, a score never held) or a fixed version none of the members recorded. The devices decided are those of every close by decision of the key, back to the last case resolved another way, and of every valid acceptance of the flaw: a person answered for each of them, so they add up (`read_decided`). A device none of them held, or a key the decided case does not hold, opens as before.

**A closed package case answers only for the advisories it covered (#7583, `flaw_closes`).** A dependency finding with no CVE and no fixed version is keyed on its package (`patch:code/<package>`), which holds several flaws. An open case takes them all, because one upgrade may fix them. Once it is closed, both holds above ask `closes_about` first, for every code finding that names an advisory (`advisory_names.flaws_of`: CVE, GHSA, or the source's own id):

- A close covers a flaw when one of its members names it, when a `cve_record` event maps its advisory to that CVE, or when its key names the CVE. The newest close that covered the flaw answers, back to the last case of the key resolved another way. When none did, the finding goes on to a case, whatever the resolution. A finding that names several flaws needs one close of all of them.
- On a settled score the repository changes nothing, as for a device (#5902): the ceiling of `settled_below_bar` already counts the software as fully exposed, so it does not rest on what was read in one repository.
- On a score that is not settled, the repository and the branch are compared. On a close by decision, the repository alone: the decision is about the remediation. A source's own ids are no name (`finding_subject`, #6672). A new id on a known repository is another branch: its name (`evidence.source_branch`, which a provider writes when its API gives it) is compared with the branches of the relevance record (`relevance_records`). A branch the record only lists counts when the case has one repository. A branch not covered or not read opens a case.
- The case that opens past a close gets a note that names the close and what it did not cover.
- A finding that names no advisory (a rule in a file) is held as before.

Such a hold writes `hold_rule: flaws`. The settled recheck reads the code findings held before, once each (`ix_ctem_signals_flaw_hold`), and sends back to the gate only those whose advisory no close covered (`never_covered`), within `OPEN_MAX` a run. An accepted risk on a package is not compared by advisory.

**One silent computer is one case, and none again for the same silence (#7440).** The inventory evaluation records one `stale_asset` signal per inventory record; `stale_computers` decides their case on the computer, not on the name in the key. `computers.computers_of` reads it once per batch: the records of one asset, and those of two assets that share a serial number, a device id or a MAC address and that the inventory keeps apart only because one source lists both (`asset_identity.told_apart` is the matcher's own rule, an administrator's split wins, a MAC address also needs one common host name). A record's own id (`own_record_id`, #7442) joins the assets of that record and of its copies the same way, and `live_devices` reads them all, so a leftover copy of a live computer's record opens nothing (#7449).

- **Join.** The records of one computer join its open case whatever their spelling; two computers of one name get two cases. The opening locks the name key, then each asset of the computer.
- **Hold.** When the newest resolved case of the computer closed after its last activity, the signal opens nothing: watchlist, reason code `same_silence`, one `held_closed` event per close. The case is found through the `record_id` of its members, so a close older than this rule counts. It holds for every resolution kind but `closed_by_decision` and `accepted_risk`, which keep their own rules. A member the re-scope released holds nothing. A record with no last-seen date, or an inventory that cannot be read, opens as before.
- **Next silence.** A record seen after the close gives its key back (`free_ended`), so its next silence is a new signal and a new case.
- **Sweep.** Open cases proven to be one computer are folded; the case with a repair, a ticket or a decision asked stays, and no decision is asked again. Two computers of one name are never folded.
- **Possible duplicate.** Two open cases whose computers go by one host name, with no proof either way, each get a `note` event that names the other.

A person's choice (`by`) is never held. The `stale_asset` signals of the attack-surface pass and of other sources keep the name.

**The event of a held signal says it joined nothing (#6714).** Every hold (#5618, #5902, #5935, #5961, #5971, #7440) writes the `to` of its `signal` event: `held_closed` (`case_link.SIGNAL_HELD_CLOSED`) on a resolved case, `held_accepted` (`SIGNAL_HELD_ACCEPTED`) on an accepted one. A signal that joined the case leaves it empty. The case page History reads the value, never the reason: "Seen again, the case stays closed" or "Seen again, the risk stays accepted" (`case-events.ts`, `heldSignalLabel`). A new hold writes one of the two. Migration `h6714heldsig1` marked the events stored before.

**A reader that means "joined" never tests the kind alone (#6729).** `case_link.signal_joined(event)` says whether an event is a join, and `signal_joins.signal_joined_clause()` is the same reading in SQL; both leave out the values of `case_link.SIGNAL_HELD`. They date the "Joined the case" stage of the loop trace and read the origin of a case in the case delete, the cases a signal purge selects, the signals a decision did not count, and the join row of a folded member. A new hold value is added to `SIGNAL_HELD`.

**A person's close holds against an agent until there is new evidence (#4580, #6771).** `case_write_guard.person_close_refusal` refuses an agent's reopen of a case a person closed or accepted, unless an event written since is new evidence (`brings_new_evidence`): a signal that joined the case (`signal_joined`), a `failed` validation whose entry is not `conclusive: false`, or an issue added or reopened. A held signal, and a pending, inconclusive or passing validation, are none. CVEs an agent records with `update_ctem_case` are a `cve_record` event, never one of these.

**An agent never closes a case over signals it was not shown (#7456, `cases/signals_read.py`).** `get_ctem_case` answers `signals_read`, a value that stands for the exact set of open signals of the case: a set, since a count is unchanged when one leaves as another joins, and join times lie after a merge or a resumed pass. `update_ctem_case`, `record_ctem_case_validation` and, per case id, `bulk_update_ctem_cases` take it back. The answer names what joined since (`joined_since_read`: signals and devices, at most `NAMED_MAX`) with the next value. A close an agent makes at its own level is refused over such a signal; the refusal carries the names and the value to pass next, so no other full read is needed. A note and a move between open states are never refused. A signal that repeats what the signals read say (`join_facts.Known`) is neither named nor counted. The ids behind a value are kept in Redis for `KEEP_SECONDS`; without them every open signal is named. A signal the acting person may not see is counted, never named. A close that gives no value is accepted; every close answers `closed_with`, the members and devices it closed. A close a person decided is applied as before (#5169, #6580). `merge_ctem_cases` names the signals it brought the same way. A join reads the state of its case again under a key-share lock (`open_cases.still_open`), so no signal lands on a case that is closing. The platform's own closes (inventory, re-scope, coverage) judge each member and take no value.

**One control case per control or fix (#5584).** A `control_decay` signal in any state but `never_measured` (the #3202 roll-up keeps those) asks for one `restore_control` case across devices (`control_signals.control_fix_of`): keyed `restore_control:fix/<fix>` on the fleet-wide fix its evidence names (`fleet_fix`, `control_fix`, `recommended_fix`, `fix` or `policy`, a plain short value), else `restore_control:control/<id>` on the control or check it reports (`control_id`, `check_id`, `configuration_id`, `scid`, `control`, `check`, else a Defender `scid-NNNN` written in its text, nested values included), else, for the OpenCRQ states `expired` and `attested_only`, `restore_control:scenario/<state>/<risk scenario>`. Every device is a signal member; the title names the fix, control or scenario, never a device. A signal naming none of them keeps its per-asset key. A `restore_control` or `restore_coverage` case is titled on its subject, never on the reason a source appended to the label ("the version is unknown"). The sweep's duplicate fold (`merge_open_duplicates`) last folds each open per-device control case (`restore_control:asset/...` keys only, not a first-measurement case) whose signals name one control fix into the open case of that fix, or, with none, the per-device cases of one fix into the oldest, re-keyed and retitled, its open decisions retitled (`merge_cases` cancels the cards of the cases folded away; recorded answers stay on the members they were given for). A lone per-device case is re-keyed and retitled the same way, so the next device failing the control joins it by its key. The control of a case is read from the signals that name one (a signal naming none, such as the device's expiry signal, is left out; two different controls leave the case alone), else from its history text (side finding, note, opening reason: `control_fix_of_text`). After each fold or re-key the confirmed `control_decay` signals naming that control and waiting outside any case join it (`join_case`), and `supersede_after_fold` platform-cancels the survivor's open remediation card and asks the loop once for one card naming every member device. A budgeted sweep runs this control fold (`merge_device_control_cases`) before its steps, on a floor of its own (`CONTROL_FOLD_SECONDS`), so a sweep that stops partial at its deadline still completes it; what the floor leaves, the next sweep folds first.

**The members of a control case come from its source when no reading lists them (#5584 reopen 3).** A reading that gives a count alone ("165 of 165 Macs fail scid-5091", "health NoSensorData") names no device. When no signal or side finding of a control case lists its failing devices, `_record_control_members` reads them from Defender (`control_source_members`, the queries in `integrations/providers/defender/control_members.py`): for `restore_control:control/scid-NNNN` the devices whose latest `DeviceTvmSecureConfigurationAssessment` of that configuration is applicable and not compliant (the advanced query API), for `restore_control:control/sensor-health-<state>` the `/machines` in that `healthStatus`. Read on the platform's connected Defender integrations, the answer kept 30 minutes (a failed read 10), nothing written to Defender; each device is recorded as a `control_decay` member side finding naming the same control, bounded per fold, deduped. A recorded device whose signal is attached to another case under a key that does not name this control (recorded before #6543, when two controls of one device shared a signal) is no member: the next sweep records it again under this control's key and it joins the case. A fix, scenario or other control key has no source read and keeps its members.

**A control read reconciles only the members it measures (#5987, #6544).** Each source read of a control case closes the member issue of a device it no longer lists ("recovered on the control read") and reopens one it lists again (`control_members._reconcile_control_members`). A sensor health read (#6852) also asks Defender for each device's last activity, over 30 days, from the tables the sensor fills (`ACTIVITY_TABLES` of `integrations/providers/defender/control_members.py`), never from `DeviceInfo` or `lastSeen`: Defender keeps writing status rows for a silent sensor. The answer is kept for every organization; each case then applies its own `attack_surface.stale_after_days` (`within_threshold`, capped at the 30 days held). A `NoSensorData` or `Inactive` device active within it is left out and its open issue closes with the time of that activity ("left the case on the control read", never "recovered"). An impaired communication device is never left out on its activity. A slow, refused or failed activity query proves no silence (#7531, `source_control_reads.silence_not_read`): no device joins or reopens, the open members stay, the source read note says why and how many listed devices were not judged, and the source is asked again after 10 minutes, not 30. The scoped join (#6400) also puts coverage gaps on that case (and, before #6828, signals of other controls), which the read says nothing about: only the signals `control_read_measures` accepts are members, a `control_decay` signal whose evidence names the case's control, or one naming no control whose per-device key the re-keyed case still holds. Every other issue is left to its own source or a person, and is left out of the count that keeps a read listing no member from closing them all (the control passing is the validation's call). A `blind_spot` issue an earlier read closed reopens once, when that close is the issue's latest close or reopen event; an issue a person closed later stays closed.

**A silent sensor is one case, and only its data ends it (#7319).** A device whose EDR sensor checks in but sends nothing is reported by the coverage pass (`sensor_silent`) and by the control reads of `sensor-health-nosensordata` and `sensor-health-nosensordataimpairedcommunication`. Both ask for one case, keyed `restore_coverage:cause/xtm_one/sensor_silent`; `case_keys.canonical_key` maps the two control keys on it, so the opening, the key lock and the sweep agree.

- **Fold.** The sweep folds an existing pair (`duplicate_merge`, `silent_sensor_cases`). The survivor has the approved repair or the ticket, else it is the oldest; its state, owner, decisions and tickets stay, and no decision is asked again when the fold adds no open device. One member per device stays open, a closed one stays closed, and an armed reminder of the merged case moves to the survivor (`case_delete.hand_timers`). When the survivor already has a reminder under the same key, it keeps its own; the merged case's is cancelled and a History note gives both due dates (`case_merge.dropped_reminder_note`).
- **Other sensor states.** `inactive` and `impairedcommunication` keep their own control case, but a device the silent sensor case already follows leaves it; that case folds once it follows no other device. `no_sensor` and `merge_candidate` are other repairs and stay apart.
- **What activity is.** `services/sensor_activity` is the one definition, for the coverage pass, the re-scope, the control read and the vulnerability holds (`exposure-findings.md`). For a source that declares a `sensor_activity` module (Defender), an active status is a claim: the inventory keeps the record `silent` whatever status follows, with the date of its first active reading (`sensor_returned_at`). A source that declares none is read as before.
- **The daily evaluation asks** (`sensor_refresh`, before the coverage pass): the last activity of the records stored silent and of the devices of a silent-sensor finding that is open or was seen within the threshold, in batches, with no database connection held. It corrects a date an earlier status wrote, so a finding closed on it is raised again.
- **Before it opens or joins (#7436).** The scope gate may hold a silent-sensor signal for days, then confirm it on its scope alone. `silence_ended` asks the same rule again (`case_rescope.decide_member`) at the opening and at both joins, on one inventory read per pass. There only activity after the signal's latest sighting (`last_seen_at`, the time of the pass that last found the device silent) ends it. An ended signal is discarded with the reason code `rescoped_no_longer_holds` and re-keyed, so the next silence records a new signal; the control read records its device again too. An unreadable inventory refuses nothing, and neither does a signal a person put in a case. `no_sensor`, `merge_candidate`, `stale_asset` and `surface_drift` signals open as before.
- **To end.** Activity within `attack_surface.stale_after_days` and later than the finding's first sighting, whichever path reported it. The control read of this case lists and reopens its devices; it ends none, with one exception.
- **Never read as silent (#7531).** Before #7531 a read whose activity query was refused recorded or reopened every device listed. Such a member leaves at the next good read that finds its sensor active within the threshold (for a device no longer listed, at the inventory's own activity since the finding), whatever the case's validation: there is no repair to prove. `control_members._silence_never_read` tells it from the history: a side finding whose `sensor_activity` is `not known`, or a reopening at that same time. A read that finds the device silent first settles it (`silence_read_at` on its evidence), and it then ends as any other. A case never loses its last open member this way, and a member a person added stays.
- **No answer.** When the read fails, every device stays. When the source refuses it (HTTP 403, a missing permission), the case says which permission is missing, and a device leaves once it was reported active for the whole threshold with no silent reading in between.

**Migrate cryptography (#3824).** A signal whose evidence carries `quantum_vulnerable: true` (a JSON true, or the strings `true` / `yes`; `finding_families.quantum_vulnerable`) asks for remediation kind `migrate_cryptography` whatever its trigger path, unless its source already named a fix (`evidence.case_fix`). Key `migrate_cryptography:<subject kind>/<subject ref>`, title "Migrate the cryptography of <subject>", so the OpenCTI certificate and the OpenAEV TLS test of one host meet on one case. The case is routed to its owner like any case and opens with a validation plan (`RETEST_REMEDIATIONS`): it closes only on a passing validation reference, or through `ctem.close_without_retest` (a person's decision, or the fleet's level when the gate does not wait, #6601). The built-in skill `post-quantum-readiness`, bound to the CTEM Assistant, runs the six NSA steps across OpenCTI, OpenAEV and OpenCRQ with this kind, and records a missing module or injector as a `blind_spot` signal (`restore_coverage`), never an error. No schema change: the kind fits `remediation_kind` String(20).

**Proof.** `POST /api/v1/ctem-cases/{id}/validations` (any caller who sees the case) records a validation reference and sets the validation plan. `passed` or `not_exposed` resolves (`fixed` or `not_exposed`); with `mitigation_only` it goes to `mitigated_watching` and the re-test stays on; `failed` reopens a resolved or watched case to `needs_attention`; `pending` only records. A case with a validation plan resolves only on a passing newest reference (the PATCH route refuses with 422) and never on absence at source in a recompute, unless the close was decided otherwise (#1675, #6601, `services/ctem/decisions/close_decision.py`). Three things decide it. (1) A person's own move. (2) The newest answer a person gave on the close, when it chose the close: the `ctem.close_without_retest` card, or the option `close_not_exposed` on another `ctem.` gate (#4636): one card per intent. The option is read with its label on the decision item, and on that card alone an approval ("Approve the close", `cases.approves_close`) is the close. An answer that declined it ("Test the untested techniques first") holds until a newer answer chooses the close or the re-test passes. Words typed with no option count only through `decision_item_id`, passed by the agent that read them (#6279). The close a person chose on any other decision of the case counts the same for `resolved`, passed as `decision_item_id`; the history names the person and the decision. (3) For `resolved` only, the autonomy level or the pin of the fleet that owns the case, when `ctem.close_without_retest` does not wait there (Low and Full autonomous, or a `run` pin). The platform computes it (`level_close`), never from the `passed_automatically` an agent writes, and it needs all of: no person's answer against the close, no close card still waiting, a newest validation that did not fail (inconclusive, pending or missing is allowed), a case past scoping. The history then carries the gate `passed_automatically` with the level or the pin and the fleet. When a condition is missing the gate waits: recording it `passed_automatically` is refused with the reason before anything is written. `mitigated_watching` never closes on a level, nor on an option passed as `decision_item_id`: it keeps needing its passing reference, or a person's answer on the close as in (2). A free-text answer asking to close is recorded with that option (`CTEM_EXPOSURE_PROOF_RULE`). A `resolved` close with `resolution_kind` `not_relevant` (scoping, evidence required) is not a fix claim and is accepted without the re-test (#4466): the plan ends (`validation_plan` false) with a history note (`cases.VALIDATION_PLAN_ENDED`), and the close cancels the pending work as any close; `fixed`, a derived kind and `mitigated_watching` still need the passing reference; what holds an agent's `not_relevant` close is below ("An agent's not-relevant close"). **A person's answer never moves the case by code (#1675)**: `case_status.after_gate` keeps only the bookkeeping (waited parks the case in `waiting_decision`; a gate that passed without a person moves it to `GATE_NEXT`); a reject, a park or a free-text answer, the Gate answered run reads `payload.answer` and sets the next state itself with `update_ctem_case`. Since #4655 an answer that starts work (approve, run_check) leaves `waiting_decision` in the answer bookkeeping (section 9bis.2ter), so the case never reads waiting on a person while the run works. A case with no plan keeps the accepted proof of its kind as evidence (ticket done, re-scan, directory check). Accepted risk keeps its 90-day ceiling.

**An agent's not-relevant close (#6415, #6646, `services/ctem/decisions/not_relevant_close.py`).** Two facts hold an agent's `resolved` / `not_relevant` close, at every autonomy level; a person's own close is never held.

- The newest scoping verdict is `proven affected`, or its relevance record says `below_bar_settled` false. One scoring run has one flag (#7177): the first one the case recorded for a `scorer.run_id` holds, whatever a later record naming that run says; a new scoring run brings its own. A record that names no scoring run is taken as written. A threat the analyst did not score (`factors` empty, missing or unreadable) is not a score of 0 (#7397): the finalize step keeps its `score` and `relevant`, sets `below_bar_settled` false when it is not relevant and says in `reason` to score it again, which the orchestrator does by delegating again, never by an evidence request.
- A check proved the exposure and no later conclusive pass cleared it, on a case scoped or not (`case_check_evidence.open_exposure`). A check proves it when it `failed`, is not marked `conclusive` false, and is `exposure` or `remediation` evidence; with no `evidence_type`, when it is a `rescan`, marked `conclusive` true, found a `weakness`, or `active`. A failed detection or behaviour test (`evidence_type` `validation`) says a control missed and holds nothing. The evidence's own time orders the checks; a pass with `mitigation_only` leaves the exposure there.

Only a person's decision that chose this close lifts it (`close_answers.not_relevant_answer`):

- It is read on the decision item, as the close without a re-test is. The decisions read are those the `answered` events name, those filed under a gate key of the case, and `decision_item_id`.
- The option closes when it is the close of the case (`chooses_close`). On the `ctem.scoping.not_relevant` card alone, an approval of the verdict ("Approve: not relevant", "Not relevant to us") is the close too, and a refusal in the key or the label ("Keep open", "Reject: keep the case in analysis") is read first (`approves_not_relevant`). Words typed with no option count only through `decision_item_id`. A fix chosen or a ticket opened is no close. The card of an evidence request whose answer would be enough to close offers the close as an option whose label opens on it ("Close as not relevant: approved use"), so the person is asked once (#7177).
- The newest answer holds: one that declined the close on the scoping or the `ctem.close_without_retest` card, or a newer answer of the same gate, ends an older close, one passed as `decision_item_id` included.
- It was given on the facts that hold the close. An answer older than the first statement of the current verdict (same words, score and bar) is refused; a later note that restates it, the one of the closing write included, changes nothing. The same for the first check of the current run that proved the exposure. The time is the decision's `answered_at` (for a held close, when the platform applied it after its re-check, #6580), never the time a run wrote the event.

The refusal names what holds the close, the answer read and why it does not lift it. A person's accept is applied as `accepted_risk` with its `decision_item_id`. A score settled below the bar with no proven exposure closes as before.

**Data context of a post-quantum case (#3879).** `services/ctem/scoping/data_context.py` holds the generic `DataContextProvider` interface (`read() -> DataContextRead`: data stores, their labels, or an error), the label-to-lifetime rule (longest retention label wins; a sensitivity label without a duration takes the default of its rank, `DEFAULT_LIFETIME_BY_RANK`; public or unknown: no lifetime) and the matching of a store to inventory records on `cloud_resource_id`, `fqdn`, `hostname`, `name`, strongest first (unmatched stores answered as `not_mapped`). `integrations/providers/purview/data_context.py` is the Microsoft Purview provider: sensitivity and retention labels from Graph, labelled assets from the Data Map search, GET and the search only; it declares its opener with `register_data_context` (`integrations/data_context.py`, #6760). `services/ctem/cases/data_context_loop.py` names no provider and runs each declared one the caller may read on a `migrate_cryptography` case: `POST /ctem-cases/{id}/data-context/suggest` records one `data_context` event (`to` `suggested` or `nothing_mapped`, `evidence` the per-group suggestion) and writes nothing outside XTM One; `POST /ctem-cases/{id}/data-context/confirm` (body `{groups: [{group_id, sensitivity_lifetime_years, decryption_horizon_years, classification?}], scenario_id?}`) writes the longest lifetime and the shortest horizon to the case's OpenCRQ scenario (`riskScenarios.updateRiskScenario`, OpenCRQ #500), records `data_context` `confirmed`, then re-prices the scenario (`crqIndicators.enqueueSimulation`, the job followed with `jobs.getJob` for at most `PRICE_WAIT_SECONDS`) and, when that job succeeded and `crqIndicators.getLatestRun` answers its run (`jobId` matched), a `risk` `priced` record from that run's `aleMean` in the profile currency; a failed, slow or older run leaves the case confirmed and unpriced (`riskScenarios.getRiskScenario` carries no run). A refused write records nothing (502). No Purview integration visible to the caller: `no_provider`, the case unchanged. The view answers `data_context: {suggestion, confirmation}`. The priced figure is also kept on the case (`risk_expected_loss`, `risk_currency`, migration `z3879pqcloss01`, nullable) and served on the list row to a viewer who reads OpenCRQ; `cases_view.list_sort_key` orders, within a priority, the priced `migrate_cryptography` cases by it, highest first, before the unpriced ones.

**Remediation evidence on a patch or upgrade case (#1500).** A reference carries `evidence_type`: `remediation` (a version inventory showing every in-scope endpoint at or above the fixed build) or `validation` (a detection or behaviour test). On a `patch` or `upgrade` case only remediation evidence resolves; a validation pass is recorded with `conclusive` false and the case stays open. When the writer does not say, a provider re-scan or a conclusive check (the fixed version read) counts as remediation, anything else as validation.

**Exposure evidence (#2118).** A passive read that confirms the case affected (a version inventory with endpoints below the fixed build, a configuration read) is written with `evidence_type` `exposure`, `result` `failed` and `conclusive` true: `conclusive` says the check proves its claim, whichever way. A pass with exposure evidence is refused (a read that confirms the exposure never proves it gone).

**Reachability control (#4305).** A port or service exposure check that reads every checked port closed or filtered proves nothing alone: a scanner with blocked egress reads the same. The organization declares known-reachable endpoints in `validation_reachability_controls` of the profile (host, ports, label; set by API or an agent, kept by a form save that leaves the field out), scanned in the same inject or simulation as the target. `record_ctem_case_validation` takes the outcome as `control` {target, answered} (`services/ctem/validation/reachability_control.py`): answered with a passing result is `conclusive` true unless the writer said otherwise, and the entry's note opens with the control and its outcome, so the case page shows why; not answered is a scanner egress fault, never a case result: nothing is written on the case and the administrators get one bell notification (`notification_source` `ctem_scanner_egress`) per scanner and UTC day, however many cases the run checked. The profile field is an override, not a precondition (#4636): when it is empty the loop derives a control in the same run from its integrations (a host of the OpenAEV or attack-surface inventory known to answer on a port, else the scanner's egress self-check) and passes its `source` (`profile`, the default, `inventory` or `egress_self_check`, `CONTROL_SOURCES`); the note names a derived control's source, and a derived control that did not answer is the same egress fault. The decision never recommends an option that asks a person to declare a setting first when a control can be derived. The threat response orchestrator recommends a port closure only on an active open read; on passive evidence with an inconclusive active check it asks for a re-run with a working scanner, and for an address outside the inventory an ownership or DNS confirmation.

**No inject classification (#1810).** The platform never classifies an inject, never writes a gate's title or recommendation, and never derives `conclusive` from what an inject is. The agent reads the inject like an analyst (template, payload, targets), says in the gate what it will do to which targets and what its result will and will not prove, recommends, and sets `conclusive` itself on `record_ctem_case_validation`; the only control is the fleet's gate `ctem.validation.non_readonly` at its autonomy level (the key is kept: stored decisions, decision-item keys `ctem:validation:` and `ctem:f2:validate:`, autonomy pins and the case page read it). The former tool `assess_ctem_validation_inject` and the fields `safe_mode` and `inject_class` are gone; old validation entries that carry them stay stored as written and are no longer rendered.

**Validation scope (#3023).** A case whose assets are a bounded set (at most 50) is validated on exactly those assets: the orchestrator launches its scenario with their OpenAEV `asset_ids` (a copy of the scenario, the original unchanged) and files no scope decision. A broad case (no asset list, or more than 50) offers three scopes, each with its asset count: the whole group(s), recommended; the organization's sample group of each platform present, read from the profile's `validation_sample_groups` (one OpenAEV asset group per platform, set in CTEM > Inventory > Configuration, read by category and never in the always-on block), else three assets the agent picks; a custom set the person names. A gate that runs without a decision launches the default: the case's assets on a bounded case, the whole group otherwise. `record_ctem_case_validation` takes `scope` `{kind, assets, label}` (kind `case_assets`, `default`, `sample` or `custom`; `assets` a count or the list run on) and keeps `scope`, `asset_count` and `scope_label` on the entry, which the case page reads as "Validated on 1 asset (sample: Windows sample)". A host the validation proves exposed outside the case's assets is named in `run_order` and the case note, never dropped.

**The target type follows the retarget (#6668).** A launch on `asset_ids` writes the assets on each inject and empties its asset groups (`simulations.sample_targets_change`). An inject whose content selects its targets by type (`target_selector`: Nuclei, Nmap, Shodan and any contract with that field) on `asset-groups` is set to `assets` in the same write, else OpenAEV finds the emptied group mandatory and ends the inject in ERROR before it runs. Any other type is left as stored. An inject on its own list (`manual`, `simulations.own_target_list`) is never retargeted: a case launch in place runs it on that list and the answer names it, a sample copy leaves it out and names it, since a copy measures only the sampled assets. The scenario inject reads carry no readiness, so it is read from the answer of that write (`inject_ready`, `inject_healthchecks`; `testing.readiness_line`): an inject that is still not ready is named with its missing field, and when none is ready nothing is launched. The new targets and type stay on the case scenario, together, for its later launches. `tests/test_openaev_launch_target_selector_6668.py`.

**A bounded case offers its validation sample (#6272).** A bounded case no longer ignores `validation_sample_groups`: `candidate_scopes` lists `case_assets`, then `sample` with each configured group that the inventory holds and whose platform one of the case's assets runs (any held group when the platforms are unknown; a `Generic` group matches every platform), then `custom`. `recommended_because` says why one is recommended: the sample when it covers every platform the case's assets run, else the case's own assets. `rule` states how the suggestion is made; an organization decision or the agent's judgment wins over it; `left_out` names each group not offered with its reason (not in the inventory, another platform, no member, every member's OpenAEV executor inactive), and `case_assets.inactive_assets` names each case asset whose OpenAEV record says `inactive` or `stale`; it is not counted in the suggested run. The platform and the executor state are read from the inventory records (`os_family`, OpenAEV `status`, `validation_scopes.asset_facts`, `sample_group_counts`). The validation card is completed from the same read (`services/ctem/validation/validation_scope_card.py`, after the scenario completion in `work_item._complete_case_ask`): it adds "Run on the sample (<group>, N devices)" when no agent option runs on a sample and "Run on another scope" (`needs_text`: the person types the scope, the gate is filed again, the case stays open), leads the context with `Validation scope:`, `Sample group not offered:` and `Executor inactive:` lines, and keeps the agent's recommendation. The sample is recommended when the agent recommended nothing, or when the validation gate waits for no person at the fleet's autonomy level and the agent recommended a run on other hosts. Answering one of those options stamps `scope`, `scope_label` and `asset_count` (or `rescope: true`) on `payload.answer`, the keywords `record_ctem_case_validation` takes. A close answered on a validation gate whose words ask for another scope (sample, scope, run on, other assets) is recorded `not_applied: rescope_requested` and never applied, so the case stays open and its threat package is kept; the same close answered again is the person's confirmation and is applied. A case already closed `not_relevant` through this path before the fix needs a manual reopen.

**Without OpenAEV the card offers no run (#7339).** `scope_card_ask.complete_gate_ask` leaves the ask as given when the module is not connected (`missing_scenario.validation_module_absent`): no sample, no re-scope, no "Validation scope" line beside "Validate manually" and "Close on evidence". A connection that cannot be read is not an absence.

**Validation scopes read without a gate (#3052).** `get_ctem_case` (both handlers, through `case_read_extra`) and `GET /ctem-cases/{id}` answer `validation_scopes` (`services/ctem/validation/validation_scopes.py`): `{bounded, case_asset_count, scopes}`. A bounded case lists `case_assets` with its count, the matching `sample` and `custom` (#6272 above); a broad case lists `default` (no count: the scenario's target groups are counted from OpenAEV when the gate is filed), `sample` (each `validation_sample_groups` entry with its inventory member count, `in_inventory` false and no count for a group the inventory does not hold; `agent_pick` 3 when none is set) and `custom`. Exactly one is `recommended` (#5355): `sample` when a configured sample group is held by the inventory, the same scope the validation card and the agent recommend, else `default`. Read-only; `null` when the profile or the inventory cannot be read, never a failed case read.

**Healthcheck error on the validation card (#5302).** `scenario_ask.complete_gate_ask` reads the OpenAEV healthcheck of the case scenario (`GET /api/scenarios/{id}/healthchecks`, as the work item's user, `services/ctem/validation/validation_healthcheck.py`). A check in `ERROR` (e.g. `security_system_collector`) adds to the card "Run results at risk: the ... check failed in OpenAEV, ...". The recommendation is never changed (#7190): when the recommended option launches a run while a check fails, or while the checks could not be read, the filing agent gets a write warning naming the check (`run_warning`, collected by `take_warnings` in the work item write). `WARNING` or OK leave the card as written; an atomic re-test gate is not read. An unreadable healthcheck is never taken for a healthy one (#5507): `scenario_errors` is a tri-state (the failing types, `[]` healthy, `None` unread) and logs a warning naming the path (no user, no OpenAEV credentials, HTTP error, empty answer, exception); on `None` the card says "Scenario healthcheck not read: check the security collector before launching.", then "Precondition recorded by the agent: ..." when the item's payload carries `precondition` (or `preconditions`). A company-managed gate has no owning user (#5643): the work item service reads it as the person the filing run acts for (`writer.run_person_id`, the identity the agent's tools ran as), else the decision's recipient (`work_item._case_reader`, also used for the filed activations of #5482); when no identity resolves at all ("no user to read it as", `NO_READER`) the unread line stays with that reason. The partial and not-playable cards ask their stock question, so the agent's own question goes first in the context (and `context_full`) and stays on the card when it fits; `_KEEP_SENTENCE` keeps a sentence naming a collector, healthcheck, precondition, unscored results or ERROR when the 800-character card is cut. The card stays idempotent: the not-playable and partial leads are found on any line of the context (`has_lead`), never on the first alone, and the healthcheck line is removed and re-written on each completion, so a re-filed card keeps one line of each and a healthcheck that recovered drops its line.

**Readable card under the guards (#6185).** The validation card's visible context leads with the agent's subject (`validation_healthcheck.split_subject`: the first sentence of the first line the platform did not write), then one plain consequence line per platform fact, each saying who repairs it: "Run results at risk: the ... check failed in OpenAEV, so a run's results would come back unscored until an OpenAEV administrator repairs it.", "Run results unconfirmed: ...", "Precondition to check before launching: ..." (a lead the filing agent does not write itself, since lines starting with a platform lead are stripped before each re-write), "OpenAEV readiness warnings: ...", "Results read outside OpenAEV: ...". A run option's effect keeps its own words first and closes with the short "Results may come back unscored: see the first lines of the card." (`trailed_effect`), the platform's closing sentences still last. An agent-addressed diagnostic never reaches the card: a verdict claimed outside OpenAEV without `verdict_source` (#6112) is a write warning to the filing agent (`UNDECLARED_WARNING`, collected by `take_warnings` in the work item write), the scanner line reads "Scanners already connected and measuring:" and the payload-fault change reads "Drafted fix, applied if you choose to apply it:". `reconciled_count_text` (#6110) reads technique counts only (a device, asset or step count is never read) and adds a separate sentence ("The scenario record counts N techniques untested by any launch.") after the agent's sentence instead of a parenthetical inside it. Every lead an earlier build wrote (`LEGACY_HEALTHCHECK_LEADS`, the old count note, "Results unscored:" anywhere in an effect) is removed on the next completion, so an existing card is recomposed without a manual cleanup. `tests/test_ctem_card_readability_6185.py` holds the reference card as a fixture and lints every platform line for the filing agent's vocabulary, field names and a leading pronoun.

**Five visible answers (#6185 fix 5).** `card_quality.missing_answers` reads the visible card (question, context, labels, effects; never Full context) for the five answers a person needs: what this decision is about (a context that opens on a pronoun has lost its subject), why it is asked now (a date, a change, a cause, a deadline), what exactly fails and who fixes it (a failure word with no named repairer), what each option does, and what happens if nobody answers. A missing effect is refused; the first three are a write warning (`wording_advice`, #6474), the card written as the agent wrote it; the fifth is the platform's to say: `with_unanswered_line` adds "If nobody answers, nothing runs and the case waits for this decision." on a gate card that does not already say it, after the agent's text, always last: when the 800-character context has no room, `compose_context` keeps the agent's subject first and moves the rest under Full context (#6217), on both the create and the update path. An attestation (#5396) is exempt.

**Recommended repair (#6185 fix 6, #7190).** A recommended option that runs only after a repair (`runs_after_repair`: `requires_healthcheck_ok: true`, an effect opening "Nothing runs now", a label "Repair ..., then run") gets a `Repair before running:` line naming the failing check and who repairs it (`repair_line`: the security tool connection is an OpenAEV administrator's, the OpenAEV agents the endpoint owners'). When the per-inject read of #6171 shows a collector repair cannot clear the check (`repair_cannot_clear`: the collector ran recently, or the uncovered expectations name only security tool types the tenant never registered), `apply_errors` keeps the recommendation, writes `Repair that cannot clear the check:` with the reason on the card and gives the filing agent the same reason as a write warning, whatever the verdict source. Pinned by `tests/test_ctem_recommended_repair_6185.py`.

**A repair the launch does not need (#6171, reopened).** `TenantCoverage.covers` says what is registered, never what runs. The last run is read on the collectors the launch's own injects need (`TenantCoverage.run_state`, `ScenarioCoverage.collectors_run`): another collector of the tenant that runs proves nothing, all the needed ones must have run within `RECENT_RUN`, and a run that was not read is neither running nor stopped. When they run and answer every Detection and Prevention of the launch (`ScenarioCoverage.scorable`), an option that waits for a collector repair (`waits_for_collector`) gives the filing agent `needless_repair_warning`; the recommendation stays the agent's. A Logging expectation nothing answers fails OpenAEV's check but gets no result at launch, so it marks no run unscored and calls for no repair (`SCORED_TYPES`). `GET /api/collectors` does not return the types a collector answers: Logging is then named as the likely cause, never as a fact. `manage_openaev_scenario` `healthcheck` adds the reason beside a `SECURITY_SYSTEM_COLLECTOR` error (`collector_check_lines`: the unanswered expectations, the registered platform types, each collector's last run), names capped, "not read" when the extra read fails. The agents read one rule, `CTEM_COLLECTOR_REPAIR_RULE`, the same words in the two orchestrator personas; the boot seed rewrites both and the assignment prompts, so an existing platform gets it at the upgrade (the persona of a built-in agent is read-only in the product; a copy of the agent keeps its own text). Pinned by `tests/test_ctem_needless_repair_6171.py` and `tests/test_ctem_collector_rule_upgrade_6171_postgres.py`.

**Launch scope of the healthcheck lines (#6280).** A security system collector error is judged on the injects the launch plays. `option_scope` resolves them per option: the ids the option names, else the gate payload's `approved_inject_ids`, else the whole scenario. `card_scope` is their union over the running options. The at-risk line, the unscored sentence of an option and the repair judgement all read that scope; uncovered injects outside it are counted in one clause. Pinned by `tests/test_ctem_validation_card_scope_6280.py`.

**Steps not run and steps with findings only (#6665).** Two lines name steps on a validation card, both on the launch scope of #6280. `Not run by this launch:` names the steps with no expectation, which the launch leaves out: the scenario's injects are read whatever the healthcheck answers (`scenario_injects`), and `steps_left_out` applies the launch's own `inject_decides` (#4584). Injects that could not be read say nothing. `Findings only, no score:` names the steps whose ONLY expectations are scoped to security platform types the tenant never registered (`reads_findings_only`, a port scan on a tenant with endpoint tools only): they fail OpenAEV's collector check, but there is no fault to repair, so such a step alone writes no at-risk line, marks no option unscored and never advises leaving it out. A step that also holds an answerable expectation, an unscoped expectation, or a tenant with no security platform at all is judged as before (#6171, #5302). When the names would push the agent's text off the 800-character context, the steps are counted there and named under Full context. `record_ctem_case_detection_gap` `propose` reads the inject (`validation_window.measured_gap`) and refuses a gap whose controls nothing registered can score. Pinned by `tests/test_ctem_validation_step_lines_6665.py`.

**Unscored run options (#6091).** Under a failing check and OpenAEV scoring (no `payload.verdict_source`, or `openaev_score`), a bounded run is unscored too: `apply_errors` closes the effect of every option that runs (`_runs`) with an unscored sentence (since #6185 after the option's own words, see above). The sentence never pushes out the platform's closing sentences of a launch effect ("Not tested: ...", the partial-run line, a patch case rule): `validation_healthcheck.trailed_effect` keeps the sentence and those tails whole and shortens only the agent's text before them, at a sentence end first. A gate whose verdict is read elsewhere keeps every effect. `without_unscored` strips the sentence at the start of `complete_gate_ask`, so the unsafe-step and re-enable guards read the agent's own effects, and a recovered healthcheck leaves none. The seeded re-test rule (`CTEM_RETEST_HEALTHCHECK_RULE`) tells the agent to judge a collector `ERROR` on the steps the launch plays (`CTEM_COLLECTOR_REPAIR_RULE`, see above).

**Scoped validation gates keep the agent's card (#6101).** `validation_scenario.keeps_agent_card(ask, payload)` marks a `ctem:validation:<case>` gate scoped when its payload declares `validation_scope` `steps` (a re-test of named steps or injects) or `build` (it only builds or prepares steps), or carries a non-empty `planned_steps`, `retest_ids` or `approved_inject_ids` (`is_scoped_gate`), or an `approved_inject_ids` sent as an empty list while no option of the card runs the scenario (`launches_nothing`); a missing or malformed list declares nothing; the scope is never inferred from the wording of the agent's options, so a whole-scenario card whose options build payloads keeps the stock run-as-is option (#5322) and the patch-case handling. Such a card keeps the agent's question, options and recommendation on a partial or not-playable scenario: `complete_ask(scoped=True)` adds the links and the partial or not-playable line first in the context (`_scoped_card`), and an option that runs injects keeps the unsafe-step and re-enable confirmations (`_guard_unsafe`, #5091, #6026); never the stock launch, Validate manually, Reject and clean up or completion. A launch stays its own gate. `validation_scope: "atomic"` keeps the #4913 path; a gate with no scope field keeps #4817 / #5322. Both seeded CTEM orchestrator personas tell the loop to set the marker, on every assignment that files a `ctem:validation:` decision.

**A gate that approved no launch refuses the launch (#6101).** When the newest answered validation gate declares `validation_scope: "build"` or an empty `approved_inject_ids`, `copy_simulation.nothing_approved_refusal` refuses the case launch before any OpenAEV call and says to file a gate naming the injects; `retest_launches.case_launch_refusal` applies the same rule to a desk launch card. `build` always refuses. The empty list is ignored, on the card and at the launch, when the card offers an option that runs the scenario: the launch reads the card the person answered from its answered `decisions` row, since the work item drops its ask, and a card that cannot be read leaves the declaration standing. `approved_inject_ids()` still answers `None` for an empty list, and a gate with no list and no scope keeps its own path.

**A re-test that joins an open launch approval (#4386, #7131).** One approval covers every re-test of a scenario and asset: a re-test filed while it waits joins it, `create_work_item` answers "Joined" with the merged lists, and the payload holds the union of `retest_ids`, `gap_keys` and `inject_ids` (`approved_inject_ids` too when a filing used that name). A launch without `inject_ids` runs the whole scenario, so when one re-test names its injects and another names none, `inject_ids` stays unset, whatever the order: what was named is kept in `named_inject_ids` with `inject_list_incomplete: true`. The card names the added re-tests in words and says how many tests the run launches. `case_launch_refusal` checks each filing before it joins; `fold_open_launches` does not ask the gate again, so the launch-time guard stays the last word on what a case launch runs.

**Schedule.** The autonomous tick runs `case_sweep.sweep` once per `CTEM_CASE_SWEEP_SECONDS` (default 3600, minimum 60, a Redis slot): opens the cases of confirmed signals still waiting (a failed opening is retried here; each signal opens in its own savepoint, so one that fails is logged, counted `skipped` and left `confirmed` without stopping the pass) and escalates every open case past its SLA once. A case key or title longer than its 300-character column is bounded: the title is cut, the key keeps its head and a digest of the whole so two long subjects never share a case.

**Storm bounds (#2570).** Case opening is rate-limited per vertical: at most `CTEM_CASE_OPEN_PER_MINUTE` new cases a minute (default 10, 0 or less: no limit; a Redis budget per minute, a process-local one when Redis is unreachable), taken in `case_open.open_from_signal` before a case is created, so every automatic path (scope gate confirmation, source read, sweep, drain) is bounded; a signal that joins an open case takes nothing. What the budget leaves waits `confirmed` and is opened by the paced pass of the autonomous tick (`case_opening.paced_pass`, once a minute, a Redis slot), so a platform restarted in a storm opens its backlog by itself, a budget at a time, one supervising run per case. A delivery of `ctem_case.opened` or `ctem_case.stalled` (`platform_events.RE_RAISED_EVENTS`) past its assignment's queue limit (`ASSIGNMENT_QUEUE_MAX_DEPTH`) is dropped and counted once on the assignment as `skipped: queue full` (its source raises it again: the routing catch-up, the stall sweep). A dropped `ctem_case.opened` arms one short catch-up for its owner (#4021, `case_drop_catch_up`: `SHORT_CATCH_UP_SECONDS` 180, a Redis `SET NX EX` debounce per owner): the CTEM background pass `dropped case catch-up` runs `catch_up(only={owner})` when it comes due, bounded by the queue headroom, and arms again while cases are left for headroom (no ask spent on them), so a burst is caught up within minutes rather than at the hourly sweep. Each drop is counted per automation for the burst (an hour after its last drop) and `get_fleet_health` answers it as `case_deliveries_dropped` (evidence `assignment_id:dropped`, the cases still waiting in the summary); a backlog of them queued past the limit before this bound is trimmed at the first reconciler cycle (`assignment_engine.trim_platform_event_queues`), the oldest kept. The once-only CTEM events (`ctem_case.sla_breached`, `resolved`, `reopened`, `opening_changed`, `ctem_signal.*`) and every other platform event keep their persisted overflow: nothing raises them again.

**Storm recovery on the web side (#2570).** A signal-source delivery (`api/v1/webhooks.py:receive_signal_source_webhook`) is verified, de-duplicated and written to the durable inbox `ctem_signal_inbox` (`services/ctem/signals/signal_inbox.accept`), then answered at once: OpenCTI never retries a webhook, so a delivery is never answered 429/503 nor held while it is recorded. The autonomous tick records the inbox oldest first, `DRAIN_BATCH` rows a tick read with `SKIP LOCKED` (`inbox_drain.drain`), deletes each recorded row, and drops a row after `MAX_ATTEMPTS` failed recordings with an error log naming it. A queued platform-event run about a CTEM case deleted since its event (a purge) is skipped at start with `CTEM_CASE_GONE_ERROR`, before any model call (`assignment_engine._ctem_case_gone`). The view build reads and writes its Redis copies off the web event loop: a stored view of `OFF_LOOP_DECODE_BYTES` or more is decoded in a worker thread (`cases_view._decode_view_off_loop`), and every view is encoded in one. The request limiter keeps a tenth of its slots (limit 10 or more) for sign-in, the session, the settings, the case-opening switch and an assignment's writes (`main.ConcurrencyLimitMiddleware._is_interactive`), so an administrator reaches them while the rest is shed.

**Events (platform-wide, ids and facts only, no title).** `ctem_case.opened`, `ctem_case.reopened`, `ctem_case.resolved`, `ctem_case.sla_breached`, `ctem_case.stalled` (an open case that waits on nobody past `CTEM_CASE_STALL_HOURS`, a `stalled` case event written with it, `services/ctem/cases/case_stall.py`), `ctem_case.retargeted` (#3882: a retarget of an upgrade case flagged open decisions filed for the old fixed version, once per case and new version, with `from_version`, `to_version` and `decision_ids`; a case whose only open decisions are flagged stale counts as waiting on nobody for the stall sweep), `ctem_case.owner_changed` (#4053: the owner changed, with `from_owner`, `to_owner` and `owner_kind`; a person change also carries `from_team` / `to_team`, the owning platform group before and after, and a team change with the same lead is raised too (#5246: `PATCH /ctem-cases/{id}` and `POST /ctem-cases/bulk` take `owner_group_id`, exclusive with `owner_user_id` and `clear_owner`, resolved by `case_owner.team_of` with the routing rule, first active manager else first active member, the issues check on that lead, a team with no active member refused; a person picked by hand keeps the case's team when `case_owner.in_team`, else the team is cleared); `person` for a write of `owner_user_id` through `cases_store.update_case` (Start, a reassignment or a clear on the case page, the bulk actions, the `update_ctem_case` tool), `fleet` for a switch of the fleet running the case under `Fleet.case_ownership`, raised by `fleet_switches.raise_fleet_switches` against the routing read before the change (pause, resume, enable, reset to not set up, `PUT /fleets/{id}/case-ownership`), stamped with the new owning fleet; none for an owner written unchanged; the loop's first routed owner on a new case and the owner backfill of an unowned case raise none: a first assignment is announced by `ctem_case.opened`), `ctem_case.rescope_requested` (#4353: a person or a supervising run asked the loop to run again on one open case, e.g. after an approved re-scope, with `update_ctem_case(request_loop=true, reason=...)`; a state change alone raises nothing, and a case whose remediation decision a person keeps open is never raised `stalled`, so this is the supported wake; `loop_requests.request_loop` writes one `loop_requested` history row (actor, reason) and queues the event with `requested_by`; a second ask on the same case within `LOOP_REQUEST_WINDOW` (10 minutes) writes and raises nothing; a closed case is refused: reopen it instead; the seeded "Case opened or reopened" listener hears it, and a held `ctem:remediation:` decision stays held), raised after the commit with a stable event id, by every writer of a case: the loop (signals, validations, sweep), the source recompute, a manual split and the backfill of section 4.3 (#1206); filter keys `case_id`, `state`, `severity`, `trigger_path`, `remediation_kind`, `validation.provider`, `validation.result` and the rest of `_CTEM_CASE_KEYS`. CTEM-04 starts fleet runs from them; CTEM-15 maps OpenAEV deliveries to the validation route.

**One person, one open decision per case (#4388).** A card that waits for a person (a `needs_human` card, or, since #4424, an `open` card with no owner agent and a `due_at`, which joins the person's queue once due; `waits_for_a_person` and `unowned_dated_clause` are the one definition the fold and `_waits_for_person_clause` share) that is not a `ctem:` gate, on an open case that already has an open decision for the same person (an SLA briefing an assignment files, a fleet health `past_due` card about the case's loop item), is never created: `create_work_item` writes its text as a note on that decision and answers the decision with `folded_into` (`services/work_item_case_decision_fold.py`). A loop item whose every blocker is an open decision of its open case gets one note on that decision per due date; its `work_item.past_due` carries `waits_on_case_decision`, which the fleet past_due listener filters out, and the weekly fleet health check lists no `past_due` finding for it. A cancel the platform writes carries `payload._platform_cancel` and is never a person's cancel under #4312.

**An indicative SLA (#4312).** The SLA never drives a decision. `ctem_case.sla_breached` gets one note on the case and its work item (case listener prompt and orchestrator persona): no decision filed, replaced or filed again, no priority change. While the newest `Verdict scoping:` note is `unproven`, `ctem_cases.sla_provisional` is true (`scoping_verdicts.apply_scoping_verdict`, called by `cases_store.update_case` on the note; migration `r4312slaprov01`): `breached()` and the sweep skip the case, every case surface (case card and header, Act now row, work item dialog case line, which reads `sla_provisional` from `work_item_ctem_case.readable_case`) shows "Indicative SLA: <date>" with no countdown, no escalated mark and never overdue; Act now sorts the case as one with no SLA, and the case's Due date fact shows the case due date, not the indicative SLA. A re-scope to `unproven` or `proven not affected` clears `sla_breached_at`; `proven affected` lets the SLA run. A `ctem:remediation:` decision a person cancelled or answered holds until the case's facts change (a `validation`, `signal`, `issue_added`, `issue_reopened`, `retargeted` or `merge` event, or a reopen, after its completion; #5636: a fold brings members and `merge_cases` keeps the moved events' own times, so the `merge` event is what moves the facts and the re-file `supersede_after_fold` asks is filed): `risk_facts.held_decision` refuses it in `set_ctem_case_decision`, and the stall sweep counts a held cancel as waiting on that person.

**A card an agent withdrew unanswered (#7462).** Only a person's cancel holds. `cancel_holds.persons_cancel` is the one SQL rule, read by `risk_facts.held_decision` (the filing) and `case_stall._cancel_holds` (the stall sweep). At every cancel of a `ctem:remediation:` decision, `card_withdrawal.record_cancel` writes `payload._cancelled_by`: `person`, `agent_withdrew` (never holds) or `agent` (holds as a person's). The platform reads it from the run that cancels, never from what the agent says. It is `agent_withdrew` only when an agent filed the card, nobody answered it, no person took part in the run or its parents, the run started before the card existed or on a schedule, a timer or an event of the case no person asked for, no run of the chain works an item outside the case (a person's note there reaches the run), and no person's words were written on the case or its items since the filing. A chat always holds.

- **Bound:** at most `case_routing.MAX_ASKS` cards are withdrawn between two changes of the case's facts. The next withdrawal is refused and the card stays open, to be corrected in place, which asks nobody again.
- **One open decision:** reopening a finished `ctem:remediation:` item is refused while another one is open. `decide_ctem_case_remediation` called while a card is open answers `filed: false` with the options that card shows, and writes no other options on the case.
- **Cancels written before #7462** carry no mark and hold. The refusal names the way out: reopen that item with the corrected ask.
- **Limit:** a person's words an agent relays only in a case note are not seen.

**The header's scoping figures (#5329).** The case header (`cases_view.scoping_of`, served as `scoping`) shows the verdict of the newest `Verdict scoping:` note (the case's own before a merged case's, #6450) and the relevance score and bar of the `relevance` event written with it, at the same instant: `update_ctem_case` takes `relevance` `{score, bar, relevant, pir_score, pir_bar}` (the Threat Relevance Analyst's finalized answer, whose schema declares `pir_id`, `pir_score` and `pir_bar`, the figures null when that PIR does not count, #7470) only with a note stating the verdict, `relevance_record.relevance_record` checks it and `cases_store.update_case` writes it (`evidence` the record as JSON). No figure is ever read from the note's wording: a verdict with no record shows none. Migration `s5329relev01` backfilled the record of each case's newest scoping note from its text with a parser anchored on the relevance wording (never a PIR figure, nothing when a score or bar is not certain); that parser lives in the migration alone. Migration `t5329relev02` (#5329 reopened) runs the same backfill once more with a parser that also reads `rescored at 44` and `scored <threat name> 44` (a `re` prefix, up to three words between the verb and the number, never `bar`), for the cases `s5329relev01` left without a record; a case whose newest note has its record is skipped. A rescore is a new `Verdict scoping:` note with its `relevance` (orchestrator persona); a plain note never moves the header's figures.

**The exposure read of a scoping verdict (#5355).** `update_ctem_case` takes `exposure_read` `{sources: [{name, read_at, window, result}], unreadable: [{name, reason}]}` only with a `Verdict scoping:` note (refused otherwise): `exposure_read_record.exposure_read_record` checks it (`name` and `result` required, `read_at` ISO-8601, at most 20 entries of each list and 200 characters a field, at least one entry) and the store writes one `exposure_read` event at the note's instant. `case_facts.exposure_read_of` serves it as `exposure_read` `{recorded, sources, unreadable, at}` for the newest verdict; a verdict written without one serves `recorded: false` and empty lists (no migration: older cases read "Sources not recorded"), never anything parsed from the note. The Exposure tile of the case header is a button opening that panel (`CaseExposureRead.tsx`).

**What a scoping note may state (#7076).** `Verdict scoping:` is followed by one of `scoping_verdicts.SCOPING_VERDICTS`: `proven affected`, `proven not affected`, `unproven`, plain, in backticks or in Markdown bold (around the verdict or around the label). `relevance` or `exposure_read` beside a note stating none is refused by `scoping_verdict_required`, which names the three. Not relevant is no verdict: `relevance.relevant` and `resolution_kind` say it, and a not-relevant close with a fact left unread is written `unproven`.

**The scope gate line of the loop trace (#5355).** A passed reconcile says what its confidence means (low: one view, nothing proves it on the organization's side; medium: two views; high: proven or three views), from `_confidence` in `scope_gate.py`. A passed scope gate whose reason is `pir_desk_hunt` or `joined_open_case` (in scope with no asset matched) names that threat path instead of a bare "In scope".

**A held signal of a CVE case joins it; a validation gate targets the case's assets (#5760).** A patch case keyed `patch:vulnerability/<cve>` covers every signal naming that CVE (its fix key or its CVEs), whatever `fixed_version` holds, in `case_join.covering_case`: a signal held on an admission code (`score_missing`, `score_below_policy`, `dev_dependency`) joins it with `reason_code` `joined_open_case`, and a side finding joins the case it was found on (`evidence.found_on_case`) first. The joined signal records the highest CVSS and EPSS the case's members hold (`decision.case_scores`), read by `signal_own_facts` when its own evidence holds none. A validation decision (`ctem:validation:`, `ctem:f2:validate:`) whose payload or options name `targets`, `target_assets` or `asset_ids` outside the case's assets is refused at the write by `validation_target_checks.refuse_targets_outside_case`, with what to do: bring the asset into the case first, or file the validation on the asset's own case. Since #6172 the case's assets are the rows `get_ctem_case` serves as `assets` (and `validation_scopes` counts), read as the gate's reader sees the case (`cases_view.hydrate`: the issue rows' assets, then the hosts its validations attached) and resolved by `case_assets.resolve_case_rows` (a name two inventory assets carry resolves by its member signal's device id, #5987). A target matches a row by name or alias (folded), inventory `asset_id`, or any `source_ids[].external_id` (an OpenAEV id included). The refusal lists each case asset with its resolved ids; a row the inventory could not resolve is marked so and never makes an id refused (an unmatched id is let through while one is left). A case with no asset read, no reader, or no target named, is never refused. No migration: a held signal joins at its next gate pass.

**OpenAEV results move the case (CTEM-15, #918).** The seeded assignment "OpenAEV results into cases" of the vulnerability fleet provisions the OpenAEV triggers `simulation_finished`, `atomic_test_finished`, `finding_updated`, `finding_deleted`, `scenario_score_degraded` and `critical_asset_reached` (optional: an OpenAEV that refuses it keeps the others, its state lists it under `unsupported_events` and the next check retries); its filter drops every delivery, so it never runs. On a verified delivery, the webhook route (`services/ctem/cases/openaev_events.py`) finds the cases that wait on the delivered object (an `openaev` validation reference whose `ref` names it, or an `openaev` member with that id; states `needs_attention`, `in_progress`, `mitigated_watching`, `resolved`), writes one `source_event` history entry per case and raises `ctem_case.validation_finished` once per case and occurrence, with `openaev {event, resource_type, resource_id, platform_url}` on top of the case routing; like the other case events it is in `VIEWER_CHECKED_EVENTS`, so only a run whose user reads the case hears it (#933). Both loop fleets hear it (routed by `trigger_path`), read the result in OpenAEV and write it with `record_ctem_case_validation`, which resolves or reopens the case. No poll, no model call before the run. A `scenario_score_degraded` delivery records a path 8 (`mitigation_regression`) signal through the signal table; an `asset_stale` delivery (an `ASSET` update trigger filtered on `asset_status` = `STALE`, raised once by OpenAEV's freshness job when an asset stays unseen past the tenant's `asset_stale_after_days`, CTEM-27) records a path 6 (`stale_asset`) signal, outside lens, the asset as subject. OpenAEV sends it only to readers of the asset in the trigger's tenant; XTM One records it as a `system` signal, which only administrators read. A `critical_asset_reached` delivery (CTEM-13: a finished simulation's attack path reached a high or very high criticality asset) records a path 4 (`proven_exploitable`) signal with the simulation as subject and its OpenAEV link, and moves the cases waiting on that simulation like `simulation_finished`; the case history names it "Critical asset reached". OpenAEV names no asset in it: the reached assets are read in its attack path with the reader's own rights. A one-off validation of one inject with no recurrence, on an injector contract with atomic testing, runs as an OpenAEV atomic test, never a new scenario and simulation (#4628, `CTEM_ONE_OFF_ATOMIC_RULE` in the validation steps of the loop prompts): the loop records it on the case with `ref` = the atomic test's inject id, and `atomic_test_finished` (an `INJECT` update with `inject_status` `EXECUTED`, `PARTIAL` or `ERROR`) moves that case like `simulation_finished`, once per inject and `inject_status.tracking_end_date` (`ONCE_PER_OCCURRENCE`), the history naming it "Atomic test finished". A finished simulation moves each case once per `exercise_end_date` the same way (#7536): OpenAEV notifies every later update of it, and those write no history and raise nothing; a relaunch ends at another date and moves the case again; an unread end date keeps the former behaviour (one event per message). The claim is given back when the events could not all be raised.

**A finding is re-tested on the platform that raised it (#6849).** `integrations/validation_platforms.py` lists the validation platforms; OpenAEV is the native one, default when connected, with its own launch path. Every other platform names a module serving a `RetestAdapter` (`services/ctem/core/validation_contract.py`: scope, launch, result). The agent tool `retest_ctem_case` (`services/ctem/validation/retest.py`) lists what a case can re-test, and for one finding reads the real scope on the platform, then decides in this order: gates unreadable, refused; a decision still waiting, refused even when the gate was lifted since; the newest answer names this provider, integration, finding and machines, it launches once on the option `run` and refuses on any other; no answer covers it, it launches when `ctem.validation.non_readonly` is lifted for the owning fleet, else it files `ctem:validation:<case id>` with `payload.validation_launch` and a card naming every machine and those beyond the case; that card gets no option of the OpenAEV gate (sample, another scope), its machines are the platform's. An answer for an OpenAEV run never covers it, nor the reverse. It launches only through an integration the acting agent holds with write access and whose launch tool is not withheld. The launch is claimed on the case before the call; a timeout or 5xx is kept as `unknown` and never sent again. The pass "re-test watch" reads the runs, raises `ctem_case.validation_finished` once with `validation {provider, integration_id, ref, result, detail}` and writes no verdict; a run without a result after 48 hours is `inconclusive`. `record_validation` keeps such an entry as `validation` evidence, never a `rescan`, and `mitigation_only` on a platform that tests controls.

**A tool that starts an attack simulation needs a person or a lifted gate (#6849).** `ToolDefinition.starts_test` marks it; `services/launch_consent.py` applies it to chat, assignment runs and the public embed: the call is approved by a person, or the acting fleet's validation gate is lifted, else it pauses on the approval card or, where nobody can be asked, is refused. `StartsTest(unattended=True)` keeps the tools shipped before this rule (Picus, AttackIQ) as they were outside a fleet whose validation gate waits.

**An exposure case waits on the scan that covers its host (#4301).** The CTEM background pass "exposure rescan plans" (`services/rescan_plans.attach_rescan_plans`) reads each open `close_exposure` case that names no OpenAEV scenario yet (a bounded batch per cycle, stopped at the pass deadline): the host of its `close_exposure:asset/<host>` key, the matching OpenAEV asset (`/api/endpoints/search` on name, hostname and IPs; a key `openaev asset <id>` is read by that id with no search, `case_asset_id`, #6699), the injects played against it, and the scenarios behind them. A recurring scenario whose inject is a port or service scan (Nmap, port or service scan in its title or contract) is written on the case as one pending validation `{provider: openaev, kind: rescan, ref: scenario:<id>}` with a `note` history entry, and `validation_plan` turns on, so the case resolves only on a passing reference, never on absence at source. On `simulation_finished`, `openaev_events.route` reads the simulation's scenario with the delivering integration's owner credential (`simulation_scenario`) and matches the exact `scenario:<id>` reference, so each run of the recurring scan (a new simulation id) raises `ctem_case.validation_finished` on the case, with `openaev.scenario_id`. The fleet writes the answer on that reference with `record_ctem_case_validation`: not exposed (port closed or filtered, host reached) resolves, still open keeps or reopens, host unreachable is inconclusive.

**A launch declares its window (#3620).** `manage_openaev_scenario(action="launch")`, once OpenAEV answers a simulation id, calls `services/ctem/validation/validation_window.declare`: it reads the launched scenario's injects (the sampled assets for a sample launch, else every asset of an enabled inject, at most 50) and each asset's name, hostname and OpenAEV agent ids, plans the end as the longest enabled inject delay plus 30 minutes, keeps the window 7 days in Redis (`ctem:validation-window:<simulation id>`), writes one `validation_window` history entry (from the start, to the planned end, issue `openaev:<simulation id>`, evidence the window as JSON) on every case waiting on the requested scenario, the launched copy or the simulation, and raises `ctem_case.validation_started` once per such case (owner stamped), else once with `case_id` null and `object_type` `openaev_simulation` (heard by holders of a CTEM right). Payload: `simulation_id`, `scenario_id`, `platform_url`, `assets [{id, name, hostname, agent_ids}]`, `agent_ids`, `started_at`, `planned_end`, `launched_by {agent_id, run_id}`. A refused launch, or one with no simulation id, declares nothing; a declaration that fails never fails the launch. On `simulation_finished` the kept window adds `simulation_id`, `scenario_id`, `assets`, `started_at` and `finished_at` to `ctem_case.validation_finished`, raised with `case_id` null for a caseless launch, so a SOC triage listener closes what it opened; the seeded "Case opened or reopened" listeners of both case fleets require a `case_id` (`builtin_agents.CTEM_CASE_PRESENT_FILTER`, #5481), so a caseless close never starts a case loop run. EDR tagging is out of scope.

**Gate order (#1606, #1675).** A case moves scoping -> validation -> mobilization, one person decision at a time; the order is the orchestrator's judgement, stated in its persona. `services/ctem/decisions/gate_order.py` acts at the agent's work item write (`require_person_ask`, the `create_work_item` / `update_work_item` tools): (1) a `ctem.mobilize` item (`ctem:f1:case-mobilize:`, `ctem:f2:mobilize:` + case id) parked for a person while a `ctem.analyst_review` or `ctem.validation.non_readonly` item of the same case (`ctem:review:`, `ctem:validation:`, `ctem:f2:validate:`) still waits is written with a warning in the tool answer (`mobilize_before_review_warning`), never refused (#1675: ordering by code removed); two card-hygiene rules still refuse, because they protect what a person reads: (2) the question of a waiting gate item is never changed in place: the item is cancelled with a note naming its replacement and a new item is filed, so the stored decision and the cards sent keep their question; (3) a gate card never points to a run, a trace or a transcript: the evidence is in its context. Two more warnings, never refusals (#2778): `case_reference_warnings` answers when the gate key names a case that does not exist, or when the card says another case tracks part of the exposure without citing an existing case id in `blocked_reason` (a refused or unrecorded `record_ctem_signal` is pending with its retry item, never a case); and on every ask write `decision_ask.cut_warnings` names each question, context or option text its cap cut (context 800 characters), so the writer shortens on purpose. Autonomous mode files no gate item, so nothing holds it. A person's own write and a system write are not checked. Every gate of the catalog has its own decision key (`gate_keys.GATE_ITEM_PREFIXES`, #2464): `ctem:production-change:`, `ctem:accept-risk:` and `ctem:close-without-retest:` + case id beside the four above, so the case page's record names the item (`work_item_id`) and its `decision_filed` is per gate, never set by another gate's open item. A gate with an open decision item (`needs_human`, not done or cancelled, a blocked one included) resolves to the newest such item of its key (`case_gate_records.open_gate_items`, #4643) and reads waiting with that `work_item_id`, whatever an older answered or cancelled `decisions` row, a missing row (an item filed with none) or an expired row says, so the page draws every decision `get_ctem_case` lists in `pending_decisions`: a catalog key in its gate's section or the waiting-gates card, any other `ctem:<x>:<case id>` key in `other_decisions`, and the cards keyed outside the case (an execution fault, a detection gap card, a rule's production change) in `case_decisions` (`gate_order.case_decisions`, the same readers with the viewer's visibility), each in the Remediation step it blocks, as tabs when a step holds several. A PIR desk card linked to the case (family `pir_desk`) carries `scope` (`gate_order.pir_card_scope`, #5875): a card whose payload says `draft_scope: "hunt"` (one hunted threat's package) is a decision of its hunting case, in `pending_decisions`, counted in `waiting_on.decisions` and drawn in the Fix chosen step; any other PIR desk card (a rolling filing draft, or a legacy card with no `draft_scope`) decides an OpenCTI filing outside cases: it is in `case_decisions` for the page alone, listed under "Related intelligence" with an Open card link and no wait, deadline or answer, never in `pending_decisions`, never counted and never named by the Worked-by row. An open item of these families is a decision only when it waits for a person (`needs_human`) or stores a person's answer (`payload.answer.answered_at`, `decision_titles.stored_answer`, #7396): an agent's own item that asked nobody, a PIR desk follow-up filed as a lock for instance, is in neither list, and `pending_decisions` keeps the waiting ones alone. A `case_decisions` card answered and not yet done or cancelled stays listed with `waiting` false, `answered_at`, `answered_by` and `acted_by` (who gave the answer on that person's behalf): the page draws "Being applied" with who answered and when, and drops the card when its item finishes. With no gate waited, `waiting_on` carries `decisions` (the count of cards still waiting) and the Worked-by row names the oldest waiting card, "Waiting for: <title>" with "and N more" when several wait. Each card is drawn with the gate records' own status row (`GateDecisionRecord`: the Waiting or Being applied chip, the wait, the deadline), its family's question only when its item carries none, and the step's heading counts the step's own cards. `case_ids_of` reads `payload.case_ids` and `payload.changes[].case_id`, so each of those cards links back to its case. The doctrine the orchestrators apply (doubt moves forward, mobilize on unproven validation, deterministic closure of stale items with the reason, a stated outcome per phase) is in their personas.

**A person's answer resumes the case, whatever its key.** The seeded "Gate answered" listener of each CTEM loop (`agents/gate_answered.py`, `builtin_agents._gate_answered_assignment`) hears `work_item.status_changed` from blocked to open on every own item keyed `ctem:` whose event carries `answered: true`. Only `work_item.answer_work_item` sets that flag (`publish_transition(answered=True)`), so a decision the loop keyed outside its gate catalog (an evidence request such as `ctem:f1:version-read:`, an operational blocker such as `ctem:f1:jira-reauth:`) resumes the case, and a dependency release of a case or re-test item wakes nothing. The catalog `CTEM_F*_GATE_PREFIXES` still names the gates the case page draws and the personas file. Answers of different decisions run side by side: every seeded "Gate answered" listener names `max_concurrent_runs` (`GATE_ANSWERED_CONCURRENCY`, 5) over the one-run default of seeded event triggers, and `ordering_key: correlation_key`, so two answers on one decision key run one at a time in arrival order; the seed rewrites the trigger of an existing install at boot. The "Case opened or reopened" listeners of every case fleet and the loop's "Loop reminder due" do the same (#1923, `CTEM_CASE_LISTENER_CONCURRENCY`, 5): case events ordered by `case_id`, reminders by their timer key `ctem-loop-reminder:CASE_ID`, so one case's events run in order and another case's never wait behind them.

**An unconfirmed exposure is said to the agent (#5986, #6474).** When a case's newest scoping verdict is `unproven` and its newest relevance record is below the bar (`gate_order.unconfirmed_exposure`), an open evidence request with `reader: none` and a `ctem.mobilize` card are written, and the tool answer carries a warning with the score and the bar (`unconfirmed_warning`). What to ask is the agent's call.

**Visibility.** A `signal` member is shown to a viewer under the signal API's rule (an administrator, or the user it was recorded for); a case with no member the viewer sees stays absent, as before (#11613).

### 9bis.1 Case opening: the administrator switch (#1951)

**One persisted setting, per vertical.** `platform_settings.ctem_case_opening` (JSON, migration `c1951caseopen01`) holds `{vertical: false}` for a vertical whose case opening is paused; NULL or a missing vertical is on, the behaviour before the switch, so a fresh install opens cases. Never an environment variable. `services/ctem/cases/case_opening.py` owns it.

**Off: nothing opens, the signals wait.** The three paths that open a case from a confirmed signal read the switch first: the scope gate's confirmation (`signal_admission.evaluate_after_record`), a source read (`cases_store._case_of_signal`) and the scheduled sweep (`case_sweep.sweep`, through `open_waiting`). A confirmed signal stays `confirmed` with `case_id` null. The rest of the sweep (SLA breaches, announce, stall) keeps running; a manual split still creates a case.

**Enforced at the choke point, read fresh (#2536).** `case_open.open_from_signal` and `join_case` read the switch themselves (a column read, never the session's cached row) and open or join nothing while it is off, whatever the caller checked; `open_waiting` re-reads it before every signal and stops the batch at once. `PUT {on: false}` cancels the drains of the vertical this process runs (`stop_drains`; the pass in flight rolls back), and a drain on another worker stops at its next signal. A pass in flight when the pause commits opens nothing after it.

**On again: an immediate drain.** `PUT /api/v1/ctem-cases/opening {on: true}` starts `case_opening.drain` in the background: sweep batches (`SWEEP_BATCH`) back to back, each in its own transaction under `pg_advisory_xact_lock(hashtext('ctem-case-drain:<vertical>'))`, committed, then its events and live frames published, so the Cases list fills while the viewer watches. It stops when a pass opens and joins nothing, when case opening is paused again, or after `DRAIN_MAX_PASSES` (100); it logs its totals. Two concurrent drains never open a fix twice: the second pass waits for the first's commit and then finds those signals linked.

**API.** `GET /api/v1/ctem-cases/opening` answers `{vertical, on, waiting}` (`waiting`: confirmed signals with no case) to anyone who reads cases. `PUT` takes `{on, vertical?}`, `require_admin`; a change writes one audit row (`entity_type` `case_opening`, who, when, on or off) and raises the platform-wide event `ctem_case.opening_changed` (`vertical`, `on`, `changed_by`, `waiting`); the same value again changes nothing (`changed: false`). It answers `{vertical, on, waiting, changed, draining}`.

**Screens.** `CaseOpeningSwitch` is a discreet control for administrators only (Sam, 24 Nov 2026); anyone else sees nothing in every state. On Cases it sits in the table toolbar beside Group by and Views, a 32 px control with their border, padding and label, drawn disabled until the setting is read so the toolbar never shifts; on the Signal sources header it is the same control. Its tooltip is one line, with the waiting count while it is off. While it is off the empty Cases list keeps its usual sentence and adds one muted line, "Case opening is off" (`CaseOpeningOffEmptyState`). Turning it on while signals wait asks first (#2536): a warning `ConfirmDialog`, "Turn case opening on?", names how many confirmed signals will open or join a case at once (the count frozen when the dialog opens); cancel sends nothing; turning it off, or on with nothing waiting, never asks. The switch is disabled while its `PUT` is in flight, so a second flip cannot race the first. Turning it on or off toasts one line, "Case opening on" or "Case opening off"; the opening read is polled every 3 s while signals wait.

### 9bis.2 Same-kind decisions asked once per person (#2451)

A reconcile burst opens hundreds of cases at once; one card per case for one person cannot be answered. `services/ctem/decisions/decision_groups.py` folds them:

- **Groupable.** The validation gate (`ctem:validation:<case>`, `ctem:f2:validate:<case>`) of a `control_decay` case whose title says "for the first time" (kind `first_measure`, an asset with no test evidence yet), when its ask offers two or more options and recommends one (`member_choice`). Every other gate keeps its own card.
- **Same options only (#2801).** Gates whose option keys differ never share a group: the group key ends with a digest of the sorted option set (`ctem:group:<kind>:<recipient>:<digest>`), and the set is stored as `payload.group.option_keys`. Each member records its `recommended` key and label, and keeps its own ask.
- **Stays individual.** A P1 case whose SLA ends within 72 hours (`NEAR_SLA`), so an urgent decision is never buried in a list.
- **On write.** `work_item.create_work_item` of a groupable `needs_human` item joins the open group of its recipient and kind, `ctem:group:<kind>:<recipient>` (created on first use, owned by the same agent): the case's item is written blocked on the group (`blocked_reason` "Grouped into <id>"), with no card of its own. The group's card states the count, the priority mix and the numbered list of cases, each followed by the label of its recommended option, links to the cases list, and offers approve all, approve selected (the numbers named in the answer, ranges allowed), decline all (only when the option set has one of `decline`, `do_not_run`, `reject`, `park`) and later (keeps waiting). Its text never says a run is launched: what each case gets is the option shown after its title. Its due date is the earliest due of its members, its priority the highest.
- **On answer.** `work_item.answer_work_item` on a group fans out: each answered case's item reopens with `payload.answer` holding an option of its own gate (approve: its recommended option; decline: its decline option; the person's text, `via_group`); a member whose gate offers no option for the answer gets its own card back instead; a group opened before #2801 reads each member's ask back from its closed decision, and a member with no readable ask keeps the binary `approve` / `decline` and raises its own answered `work_item.status_changed`, so the fleet's "Gate answered" listener applies it on the case as for an individual card. A whole answer completes the group; approve selected rewrites it with the rest.
- **Consolidation.** The scheduled case sweep folds the open per-case items of a groupable kind into their groups (`consolidate`, 500 per pass): their cards are closed without a notification. A re-run finds none left and changes nothing.
- **Cases closed or deleted (#2816).** `case_delete.cancel_case_work` (a delete, a signal purge, a retired-asset resolve, a close) prunes the groups its cancelled items waited on (`prune_groups`, under the group lock): the card is rewritten with its live members (title count, list, ask, due date, priority), and a group left with no live member is cancelled with `needs_human` cleared and the result "No decision left". The case sweep runs `prune_open_groups` (200 open groups per pass) after `consolidate`, so a card left stale before #2816 heals; a group whose members are all live is left as it is.
- **Waits on someone.** The stall sweep and the case page's "decision filed" count a grouped item as a filed decision.
- **PIR desk draft cards on a close or a delete (#5660).** The draft a PIR desk approval card (`opencti:pir-desk:approval:draft:<draft id>`) asks about lives in OpenCTI, so a close (`cancel_on_close`) or a delete passes `ended` to `cancel_case_work`, which hands the card to the desk instead of cancelling it: a draft serving only the ended case gets the platform's discard answer (`payload.answer`, published answered) and reopens to the desk, whose Gate answered run applies its discard path; a draft that also serves another case (`ctem_case_ids`) or the PIR standing case (`standing_case_id`) keeps its card open, `ctem_case_id` moved to a case still served, the ended case added to `closed_ctem_case_ids` and named in the ask context, its objects removed before a validate. A merge names no end and still cancels. Every item the bulk cancel ends has `blocked_reason` cleared.

### 9bis.2bis A case waiting on evidence waits for a decision

An open evidence request (`update_ctem_case evidence_request`, the fact scoping could not read) is a question to a person, so the case leaves Analyzing: `case_status.after_evidence_request` moves a case in `new` or `analyzing` to `waiting_decision` with the reason `waits on evidence: <what>` (and the count of the other open requests). The case card then shows who it waits on and since when, the same as a gate wait, and the SLA keeps running. When the last open request is answered, the case parked this way goes back to `analyzing` and scoping resumes; a case waiting on a gate, or past scoping, is never moved by a request. The close gates stay refused while a request is open, `waiting_decision` included (`gate_order.EVIDENCE_HOLD_STATES`). The case sweep (`evidence_waits.sweep_evidence_waits`, 200 cases per pass) applies the same rule from each case's history and catches an answer written by another path. The cases parked before the rule existed move at the upgrade: the data migration `c3887evwait1` (`evidence_wait_backfill`) applies the rule to every open, non-demo case in keyset batches with no cap, dates the move to `waiting_decision` at the oldest open request (so the waiting clock, the overdue line and the escalation show the real wait) and the move back to `analyzing` at the last answer; a second run moves nothing, and its downgrade reverts only its own moves (state events whose evidence carries its stamp). The phase timeline and the board counts are computed from the events and states, so nothing else is recalculated. No platform event: the board reads the status.

Each open request has a stable id, the id of its newest `open` event (#6286). `get_ctem_case` serves `pending_evidence_requests` (`gate_order.pending_evidence_requests`: `{id, what}`, the full text) from the whole history, whatever the history page, and the close refusal (`evidence_pending_refusal`) names every open request by id and full text, never a cut. An `answered` request names the one it answers (`gate_order.answered_evidence_request`): by `id` (or a unique id prefix of 8 characters or more), else by its text (case and spaces ignored), else by a prefix of 20 characters or more that one open request alone starts with (the cut an older refusal quoted). It is then written with that request's full text, so every reader that pairs by text (`open_evidence_requests`, `open_evidence_reads`, `open_evidence_requests_asked_by`, `answer_open_evidence_requests`, the same-call close exemption of `update_ctem_case`) clears it. An answer that names no open request, or several, is refused with the open ids and texts, and no orphan `answered` row is written. These readers replay the requests by date, whatever order the history is given in (#7071): the case read holds it newest first and the case list oldest first, and both serve the same `evidence_read`.

A case never waits for a decision nobody was asked (#6222). A request a person answers parks its case only while an open decision item of the case asks someone: the `ctem:evidence:<case>` card the agent files with the request, or any other open `ctem:*:<case>` decision (`evidence_waits.evidence_routed`). The writer files that card in the same run, so the sweep gives a fresh park `EVIDENCE_ITEM_GRACE` (15 minutes); past it, a case parked on its requests with no open decision item goes back to `analyzing` with the reason `no open decision item asks the evidence request: scoping resumes`, and a case in scoping is not parked again until its card is open. The cases parked before the fix are repaired by the same sweep after the upgrade, with no migration and no setting. So the Waiting for decision count is the count of cases with an open decision item.

A request carries its reader (#4849): `reader` `person` (the default, every request written before #4849) or `agent`, a read a fleet member performs through a bound integration (a Defender hunt, a device record), with the `agent` and the loop's `next_try_at` (stored on the `evidence_request` event's `from` as `agent|<agent>|<next try>`, `evidence_requests.evidence_reader_value`). Only the requests a person answers park a case (`evidence_requests.person_evidence_requests`): a case whose open requests are all agent reads stays in `analyzing`, and a case an agent read parked before #4849 goes back there at the next sweep pass with the reason `waiting on evidence: agent read <what> by <agent>, next try <time>` (one move, a second pass writes nothing). The list rows and the case page serve it as `evidence_read` (`{what, agent, next_try_at, count}`, `evidence_requests.agent_evidence_wait`, `None` on a closed case or when a person owes an answer); the Cases list's Waits on column, the Kanban card and the case page say "Agent read" with the read, the agent and the next attempt, never Waiting for decision or A person. An agent read still holds the close gates at scoping until it is answered.

**State and open decision never disagree (#4974, #5115).** A case in `waiting_decision` whose decision item is still open (`gate_order.waits_on_gate`) is never moved by a ticket sync, a treatment plan or an applied change: `after_ticket`, `after_remediation_plan` and `after_applied_change` take `gated`, the event is written, and the gate's answer sets the next state. A remediation decision is filed with `due_at` = its ask deadline (`remediation_decision.decision_due_at`), so the platform's `past_due` stale flag and the `work_item.past_due` reminder see it; `pending_decisions` answers `overdue` per decision. The data migration `r5115gatestate1` (`gate_state_repair`) moves back to `waiting_decision` every `remediating` case whose newest move left `waiting_decision` on one of those automatic reasons while a decision of the case, filed before it, is still open, and dates the open `ctem:` decisions that carry an ask deadline and no `due_at`; the downgrade reverts both by stamp.

### 9bis.2ter A gate's answer pairs its wait and starts the work it approves (#4655)

When a person answers a CTEM gate decision (`work_item.answer_work_item`, a grouped answer per member through `decision_groups.fan_out`), `gate_answer.apply_answer` writes on the case, in the same transaction: the `answered` gate event when the newest event of that gate is an unpaired `waited` (who answered, the option), so `case_audit.open_wait` and the `waiting_on` field of the list, the overview and the case page stop naming a gate nobody owes; and, when the option starts work (any option but a decline, a park, `later` or the close option `reject_and_close`, see `gate_answers.starts_work`; on `ctem.mobilize`, any option whose key and label approve, see `gate_answer.approves_mobilize`, #6637), the move of a `waiting_decision` case to the gate's next status (`case_status.GATE_NEXT`, `validating` for `ctem.validation.non_readonly`) or `analyzing`. The case keeps `waiting_decision` while another decision of the case or an evidence request is still open. A decline, a park or a free-text answer moves nothing: the "Gate answered" run decides (#1675). The run's own `answered` gate write is then a retry of the same decision and is recorded once (`_same_gate`). A new gate the run files parks the case on it again (`after_gate`), under a gate key already answered too (#7249): a `waited` write is held back only by a wait still open on the gate (`unpaired_waited`) or when the decision it names no longer waits for an answer (`open_gates.gate_item_ended`, a late retry), and `unchanged_why.gate` says which (`_gate_unchanged`).

**A person's answer is applied from any decision of the case (#6279, #6506).** `update_ctem_case` takes `decision_item_id` on a close or an accepted risk, and the guard checks provenance only (`gate_answers.person_answered_decision`): a decision keyed `ctem:<what it decides>:<case id>` of this same case (`case_decision_key`, no list of prefixes), answered, by a user id, with no component on the person's behalf. An answer in words is read by the agent. An answer by option must be the matching one: `option_accepts` for an accept, `cases.chooses_close` for a close. A close option chosen counts for the not-relevant scoping guard, and the history evidence names the person and the decision. Another option on a card outside the gate catalog refuses the close and is named; on a catalog gate or an evidence request it supports nothing, and the close stands on its own evidence. Tests: `tests/test_ctem_close_any_case_decision_6506.py`.

**The accept-risk card says which option accepts (#6752).** On `ctem.accept_risk` the option that carries `accepted_until` (a day, or `none` when a person asked for no end date) is the accept, whatever it is named; any other option is not (`gate_answer.accepts_on_gate`, given the card's `ask`): its answer pairs the wait, records no acceptance, no reason and no date, and the "Gate answered" run reads it, `decision_item_id` naming the decision when that answer closes the case. An agent's card with no such option is refused at filing and at a rewrite, and so is one whose date has passed or whose accept reads as a refusal or a close (`accept_card_problem`, called by `card_quality.refuse_low_quality`). A card with no option carrying `accepted_until` was therefore filed before this rule, or by the API: there `set_now`, `approve`, and a key or label that accepts are the accept, and a close (`cases.chooses_close`) or a refusal is not; "Patch now" is neither, so the run reads it. `answered_acceptance` reads the card and the label the person answered. Tests: `tests/test_ctem_accept_card_close_6752_postgres.py`, `tests/test_ctem_gate_answer_accept_any_option_5445.py`.

**The end date shown is the end date stored (#7270).** The option that accepts the risk carries `accepted_until` on every decision of a case. `decide_ctem_case_remediation` takes it per option; an accept option filed with none, by the tool or by hand, gets the default at filing (the days it names, else 90 days: `gate_answer.with_accept_dates`), and its effect says the date, so every channel shows it. A rewrite of the card keeps the date it showed while that date is to come. A date that has passed, or one on an option that does not accept the risk, is refused at filing (`accept_card_problem`). At the answer the date is the one the person sent, else the option's. A date that has passed is never replaced by a default: the answer is refused (`ACCEPT_DATE_PASSED`), nothing is accepted and the decision keeps waiting; an answer applied later (`answered_acceptance`) follows the same rule. The default at the answer stays only for a card and an answer that carry no date. The web card opens on the option's date with no latest day, asks a new one when it has passed, and asks none when the option says `none`; the case page's option cards show the same date. Tests: `tests/test_ctem_accept_end_date_7270.py`, `tests/test_ctem_accept_end_date_7270_postgres.py`.

**A card that offers to accept the risk says what that covers (#7282).** On every decision of a case, one platform line lists the devices and flaws, the item keeps them as data, and the answer accepts those alone (`ctem-accepted-risks.md`, "What a decision card accepts").

**A closed case waits on nobody (#4677).** `cases_view.case_position` serves `waiting_on: None` for a case in `CLOSED_STATES` (the list, the overview and the case page), whatever its history holds; a reopened case names its newest wait again. Every close goes through `close_cancel.cancel_on_close`, which calls `gate_answers.pair_waits_on_close`: each gate whose newest event is still `waited` gets a `cancelled` event by the platform (actor `system`, reason `the platform`), evidence `closed_with_case`, at the close, so the History tells the story the read model serves. The upgrade repair does the same for the cases closed before: a closed case's unpaired wait with no answered decision is ended `closed_with_case` at `state_since`.

**A withdrawn decision is never "answered" (#4777).** `cancelled` is the fourth gate outcome (`threat_package.GATE_OUTCOMES`): the wait ended and nobody answered. A close writes it, and so does a CTEM gate decision item cancelled outside a close (`work_item._end_withdrawn_gate` on `update_work_item` and `complete_work_item`, through `gate_answer.pair_withdrawn`, evidence `decision_withdrawn`; nothing is written while another open item of the same gate still carries the wait). It moves no status (`case_status.after_gate`), its autonomy class is `system`, the gate records read it `cancelled`, and the audit's `gateAnswerKind` names nobody, so gate metrics never count it as a person's answer. The upgrade repair (version `4879`) rewrites the `answered` events a close wrote before (reason `the platform`, evidence `closed_with_case`) to `cancelled`, and, on an open case, ends a wait whose decision items are all ended, the newest `cancelled` (a decision cancelled before #4777 shipped), with the same `decision_withdrawn` end at the cancel time, so `waiting_on` no longer names a withdrawn decision (#4879). A closed case keeps `phase` = the last phase it worked in (the phase of its newest event; a `state` move carries it): the list and the Kanban group closed cases by their state, never by that phase.

**A merge ends the merged case's unanswered gate (#7441).** `merge_cases` reads the open waits of each merged case before its history moves (`merged_gates.read`), and once their work is cancelled ends each wait whose decision item ended with it: `cancelled`, evidence `case_merged`, the item's id in `work_item_id` (`merged_gates.end_merged_waits`).

- **Pairing.** A `cancelled` event that names an item ends the waits of that item alone (`gate_pairs.pair_gates`), so the survivor's own wait on the same gate stays open, named and dated. Every other end reads as before (#4839). A reader of "the newest event of the gate" goes through `gate_pairs.without_item_ends`.
- **A card still open keeps its wait.** An item a run holds (an agent's or the loop's merge) and a card handed to the survivor (#5672): the merge names the item on the wait, and marks a wait whose card is still the merged case's own with the evidence `case_merged`. An answer to that card ends its wait alone, and an answer to the survivor's own decision leaves it open (`gate_pairs`). When that item ends with no answer, `gate_answer.end_merged_wait` ends the wait on the survivor. When a person answers it, the answer is recorded there under their name and the loop is asked to read it; it moves no state and accepts no risk by itself, because the card was about the merged case.
- **The survivor's state.** One a gate parked in `waiting_decision`, left with no open decision, goes to `analyzing` and its loop is asked once (`merged_gates.hand_back`). One that a person parked, that waits on evidence, or whose own wait has no card found (a review waiting on the analyst's mark) is left as it is.
- **A fold.** `case_fold.supersede_after_fold` ends the gate of each card it cancels (evidence `decision_withdrawn`), so the decision filed next is recorded.
- **Existing cases.** `repairs/merged_gate_backfill` runs with the upgrade steps, with no marker: a wait it ended is open no more. It ends a wait only when its card is found ended, on a case merged into this one or superseded by a fold (`merged_gates.orphan_waits`). An open card, an answered card, no card found, or more asks than cards leaves the gate as it is. It writes the end of the wait alone: no state, no decision, no run, no notification.

**A detection gap never asks for a second rule (#6043).** An `applied_change` records the ATT&CK techniques it covers (`technique`, else the ids its `pushed` text names) and its `asset` scope (`change_record.record_applied_change`). `record_ctem_case_detection_gap` reads, for a `no_rule` gap, the case's deployed detection changes (`cases_view.applied_detection_changes_of`) and the changes a person approved in its Mobilize decision (`work_item_case_decision_fold.approved_mobilize_changes`): a change on the gap's technique whose scope takes in its asset (tenant-wide or that asset, `covering_changes`) answers the gap `covered` with no card; a change on the technique elsewhere is named on the card, which then recommends keeping it. The race (a gap card filed seconds before the change is recorded) is settled after every `applied_change` write by `settle_gaps_covered_by_applied`: the open `no_rule` gap card the change covers is cancelled by the platform, naming the change, and the gap answered `covered`. `create_defender_detection_rule` with `validate` refuses a rule that detects what an existing rule detects, same normalised query or same technique with the same table and literals (`_rule_duplicate_problems`), whatever its title. Tests: `tests/test_ctem_gap_covered_by_applied_6043.py`.

**A deployed detection rule never answers a missing prevention (#7568).** A `no_response` gap means the rule detects the step and nothing blocks it, so the rule is what revealed the gap. When a decision that folded such a card ends, and each time a change is recorded on the case, `work_item_case_decision_fold.applied_cover` reads a detection rule recorded as an `applied_change` as the fix of any other root cause, never of `no_response`: the card is filed again once and stays open, naming the rule. Only a change made for the missing prevention settles it: the gap's own answer, or an applied production change decision for the technique (a response action on the rule, or a prevention control). Tests: `tests/test_case_decision_refile_applied_5741.py`.

**Two rules on one technique are facts for the agent, never a card (#6381).** Recording an `applied_change` answers `other_changes_same_technique`: the other live detection changes of the case on the same technique and scope, with their rule ids, platform, techniques, `pushed` text, recorded rollback and the ids another live change also holds (`cases_view.same_technique_changes`). A shared technique does not say that two rules detect the same thing, so the platform recommends nothing, files no decision and refuses nothing: the agent compares the rules, asks a person or leaves them, and can record a lesson. An id a later change `replaces` is no longer live. The platform is one provider key (`detection_platform.detection_platform`), stored in the event's evidence as `platform` and read from the `integration` text of older events. Overlap decisions filed before (change kind `overlap_removal`) stay readable and answerable. Tests: `tests/test_ctem_same_technique_changes_6381.py`.

**A missing rule's card says one thing (#7546).** A `no_rule` gap of a case takes one of two paths in `record_ctem_case_detection_gap`:

- **A member of the fleet can deploy the draft**: the desk proposes the gap with `rule_draft` and `recommendation` `deploy`, and the gate `ctem.production_change` of the fleet that owns the case decides. It does not wait: the tool records the gap and the passed gate, files no card and answers `apply_now` with the exact `rule_draft`. It waits: the card offers `deploy`, `accept_unmet` and `declined`, no Done, and its payload names the gate. Nothing is deployed before the answer.
- **Nobody can deploy it**: the card asks "Is the drafted detection rule now deployed?" and keeps Done, still refused without the rule read back (#6045).

Both cards say first that the rule is not deployed yet (`detection_gap_merge.rule_gap_ask`, also applied to a refreshed or re-filed card). An open decision of the gap, or a person's refusal, is never bypassed when the fleet's level later lets the gate run (`_deploy_asked_before`), and a change already on the technique elsewhere always goes to a person (#6043). When the rules or the options of a waiting `deploy` card change, its `revision` goes up (`update_work_item` `revise_card`), so an answer given on the card read before is refused. A draft over 20,000 characters is refused on every proposal, never kept or deployed cut. A `deploy` or `deployed` answer is recorded only when its deploy was decided (`_deploy_not_decided`): the gate passed that draft, a person answered `deploy` on the gap's item, or an approved change covers the gap. A rule already deployed for the gap is not deployed again, and a changed one goes to a person. Before `apply_now`, the case row is locked and read again: a case closed meanwhile deploys nothing. Tests: `tests/test_ctem_gap_deploy_drafted_rule_7546.py`.

### 9bis.3 The CTEM passes run off the scheduler tick (#2774)

The scheduled CTEM passes never run on the assignment scheduler's tick: a signal backlog there held every schedule and made `*/15` fires miss their slots. `services/ctem/scheduling/background_passes.py` runs them in their own background task, started by `main.py`:

- **Passes, in order.** Case expiry, the recheck of signals left `new` with the failed software reads, the signal inbox, the paced opening, the case sweep (catch-up first since #4049, then sweep, decision groups; the profile recheck is its own pass, `parked_recheck`, since #6628), the dropped case catch-up (#4021), the atomic test watch (#4879: every OpenAEV validation ref still `pending` on an open case is read at `/api/atomic-testings/{id}` at most every 120 s; a closed inject status with an end date goes through `openaev_deliveries.note_event` as the `atomic_test_finished` delivery would, keyed by the run's end date, so a late webhook raises nothing more), the coverage watchdog (#4964, `coverage_watchdog`: an open case whose threat package names a security coverage and records no OpenAEV scenario `ctem_coverage_scenario_watchdog_minutes` (default 30, 0 off) after the package gets one case note `coverage requested, no scenario (<coverage id>)` and one `blind_spot` finding linked to the case, dedupe key `blind_spot:openaev:coverage:<coverage id>`; a waiting validation card filed as a launch while no scenario is recorded is cancelled with its decision rows and the loop asked again, so the gate is filed again with the scenario link; until a scenario is recorded `scenario_ask.complete_gate_ask` rewrites every validation card of such a case to the "Scenario missing" card, options retry the coverage / validate manually / reject and clean up, never a launch; an atomic re-test (#4913) keeps its card), the cases recompute, attack surface (#6321: the tick only starts the due scan in a task of its own, with its own session and a `ATTACK_SURFACE_SCAN_SECONDS` limit of 900 s, one at a time per process, outside the cycle budget that cancelled every scan at 30 s; cadence slot and backoff unchanged), evidence health, inventory evaluation, ticketing sync, then the matcher stack warm-up (#4152: starts the detached stack refresh when the stack is not fresh). A per-row read of the scope gate that meets a session left unusable (#6321: `PendingRollbackError` after an invalidated connection, any `session_unusable` error) raises it to the pass instead of recording the row as a failed read; any other read error stays the row's own. Each keeps its own cadence slot (`recheck_new_due`, `paced_pass_due`, `sweep_due`, `sync_due`, the profile cadences) and its intake-paused rule (#2528).
- **In the worker process, off the web event loop (#4191).** The SAQ worker runs the passes' loop and the due organization syncs (`services/background_role.py`, `run_worker_loops`) and renews the Redis key `xtm:background-work:worker` (every 10 s, 30 s TTL, cleared at its stop). A web process (`main.py`'s task, the scheduler tick's sync step) skips its cycle while that key lives and runs it as before without a live worker, with Redis unreadable or with `BACKGROUND_WORK_IN_WORKER=false`, so the profile builds and inventory writes no longer block the loop that serves HTTP.
- **The hydrated profile, built once per state of the records (#4191 slice 3).** `organization_context.hydrated_profile` keeps its build (every asset record and group validated) per saved version, list cap (`whole`), stored `pir_names` and a records fingerprint: count, sum of `row_version` and newest `updated_at` of the records and of the groups, two aggregate reads. Any record or group write moves the fingerprint and the next read builds again; the PIR overlay is applied on every read to a copy. At most `_HYDRATED_MAX` (4) builds per process. The chat turn's summary (`organization_context_injection`), the exclusion reads of `ctem_signal_sources` and the case list's primary asset names read the version through `cached_profile` (parsed once per saved version), never `parse_profile` per call.
- **One replica at a time.** A cycle runs every `LOOP_SECONDS` (60 s) under the Redis lock `ctem:background-passes:lock`; a process that does not take it skips the cycle. The lock lives `LOCK_SECONDS` (120 s) and the cycle holding it extends it every `LOCK_REFRESH_SECONDS` (30 s), so a replica stopped mid-cycle by a rollout frees it within two minutes instead of blocking the next replica's passes (#4524 slice 6; it was a fixed 900 s). Without Redis the cycle runs (every pass is idempotent).
- **A deadline per pass.** Each pass gets `PASS_BUDGET_SECONDS` (20 s) as a `time.monotonic()` deadline. The batch loops read it before every row (`scope_gate_store._decide_again`, `inbox_drain.drain`, `case_open.open_waiting`): past it they stop, commit what was done and leave the rest (the inbox gives the attempt of an unreached row back and counts it `deferred`). A pass still running past the deadline and `PASS_GRACE_SECONDS` is cancelled, its open transaction rolled back, and the next pass runs.
- **The decide passes stop themselves and keep their reads (#4293, #4349).** The new-signal recheck (`drain_new`), the lookup retry (`recheck_lookup_failed`) and the score recheck (`recheck_score_missing_due`, #6320) run through `background_passes._decide_within`: the work is bounded by `asyncio.wait_for` at the deadline plus `LOOKUP_RETRY_STOP_SECONDS` (half the grace), so a slow read ends the pass `partial` (`stopped: 1`) with the batches it committed counted and the rest `deferred`, never a cancellation. They decide on the gate reads the signal inbox keeps (`signal_inbox.shared_gate_reads`, `gate_reads_ready`: the organization's software profile, link index, fallback reader and OpenCRQ scenarios, rebuilt in a background task that outlives the pass), so a large profile is never rebuilt inside a pass's budget; while no usable copy exists the pass ends `partial` with `gate_reads_pending: 1` and selects nothing. Each outcome carries `phases`, the seconds spent per step (`gate_reads`, `profile`, `prefetch`, `scenarios`, `decide`), read by `get_ctem_pass_outcomes`. A decide pass whose `STALL_RUNS` (5) newest runs each decided 0 rows while leaving rows waiting is answered by `get_fleet_health` as the `ctem_pass_stalled` finding (`pass_runs.stalled_passes`, evidence `pass name:deferred`), for a fleet with a case automation.
- **The lookup retry sizes its reads on what they measured.** The lookup retry's bulk CVE read is capped at `bulk_read_cap()`: 1.5 times the slowest of the last answered bulk reads of the process, between `BULK_READ_SECONDS_FLOOR` (5 s) and `BULK_READ_SECONDS_CEIL` (8 s); a fixed 3 s cap timed out every read a production platform answered in 3 to 4.5 s. The bounded threat and fix prefetch counts the seconds it waited on its concurrent OpenCTI reads (`row_io`) apart from its resolves, so `prefetch_row_bound` divides the window by the resolve cost alone and a 4-6 s read never bounds the prefetch to one row. The selection of `to_validate` rows, oldest `updated_at` first, walks the index `ix_ctem_signals_state_updated` (`state`, `updated_at`). The pass phases carry `bulk_cap` and `row_io`.
- **A cut pass never leaves its session dirty (#4687).** A decide pass cancelled past its budget or at a shutdown, stopped at its own limit, or hit by a lost or invalidated database connection has its session rolled back by `background_passes.release_session` before it closes: shielded from the cancellation, bounded by `RELEASE_SECONDS` (5 s), and when the rollback fails or does not answer the session's connection is invalidated so the pool never hands it out again. A connection-level error (`scope_gate_store.session_unusable`: `PendingRollbackError` or `db_availability.is_transient_database_error`) leaves the per-row guard of `_decide_rows` and ends the batch, where a row's own error still counts `failed` and the batch goes on. A lost connection ends the run `partial` (`stopped: 1`, `connection_lost: 1`, the committed batches counted, the rest `deferred`); a cancellation is recorded `interrupted` with its reason (`cancelled past its budget` or `cancelled before its budget`), never `failed`. The next run of the pass starts on a clean session instead of failing with `PendingRollbackError`. The root of a worker's event-loop stall or connection timeouts is not covered here.
- **A slow row is cut between two statements, never inside one (#6831).** One row's decision ends at `LOOKUP_RETRY_ROW_SECONDS`. It runs under `core/db_limit.limited`, not `asyncio.wait_for`: a cancellation inside a statement makes SQLAlchemy discard the connection, so the batch's commit raised `PendingRollbackError`, its other decisions were lost and the slow row, not marked as tried, came first again. A statement already sent is waited for, then the decision stops, its savepoint rolls back and the batch goes on; a statement that never ends is still stopped by the pass's own limit.
- **A cancelled case sweep keeps no slot (#4049).** The case sweep takes its cadence slot `ctem:cases:sweep` (`SET NX EX sweep_seconds()`, hourly) before any work; it runs `catch_up()` first, in its own session, so a recheck and sweep that spend the budget on a large backlog never starve it. A sweep cancelled past its budget or failing gives the slot back (`case_sweep.release_sweep_slot`, a `DEL`), so the next cycle (60 s later) runs it again; only a completed sweep holds the slot for the cadence (`SLOT_RELEASING_PASSES`). Every other pass keeps its slot on a cancellation and resumes at its next due run.
- **The case sweep stops at its deadline, step by step (#4063).** With a deadline, `case_sweep.sweep` runs its steps (`SWEEP_STEPS`: opening, owners, retired, declared, SLA, merge, labels, announce, evidence waits, stall, deadline risks) one at a time, reads the deadline before each, commits each step and raises its events as it ends, so a stop never rolls back the steps done. Past the deadline it stops, keeps the next step in the Redis cursor `ctem:cases:sweep-step:<vertical>` (`<index>:next`, 6 h) and answers `stopped_at_step`; `_case_sweep` then skips the orphan cleanups and decision groups and gives the slot back, and the next sweep resumes from the cursor and runs only the steps its round still owes (next entry). A step still marked `<index>:running` (its sweep was cancelled inside it) runs last at the next sweep, so one slow step never starves the others. The opening and merge steps take the writer lock again for their own transaction.
- **A round runs each step once, in however many sweeps (#7486).** The steps a round did are kept in `ctem:cases:sweep-round:<vertical>` (`<start>|<step>,<step>`, `sweep_round.SweepRound`), each once committed, so a sweep that resumes never runs them again. A cut step is not done: it stays owed. A step cancelled after its commit is done. The round is complete when it owes nothing; its keys are then deleted. It is forgotten one cadence after its start, whatever step ended since, and starts over with every step, so an abandoned round or one long step never hides the others. Without Redis, with an unreadable round or without a cursor, every step is owed. `steps_done` counts the steps of this sweep, `round_steps_done` those of the round: a sweep is complete when it has no `stopped_at_step`, and one that ends a round started earlier has `steps_done` under `len(SWEEP_STEPS)`. A step skipped after two cancellations is left out of `round_steps_done`.
- **A cut step is never recorded as complete, and goes on where it stopped (#6596, #6914).** Every step bounded by the deadline says itself whether it was cut (`sweep_round.PassRun.cut`): it stopped with work left, whatever the clock reads afterwards. The opening is left out, since the paced opening pass opens what it left. A sweep that ran every step with one cut keeps the cursor on that step and answers `stopped_at_step`, so the pass is recorded `partial` and the next cycle goes on. The steps made of passes (retired: archived assets, unaffected patch cases, accepted risks with nothing open; declared; merge; data context; titles) run as a round: cut, the pass and the last case it read are kept in `ctem:cases:sweep-place:<vertical>:<step>` (`<pass>:<case id>`, 24 h), and the next sweep starts there, so a long pass never starves the ones after it. A round never wraps: it ends with the last case of the last pass, and a case created behind the place, or whose close failed or was locked, is read at the next round. A round that took several sweeps is marked ended (at most one cadence) and starts again only once the sweep completed. The place is written after the step's commit, so a cancelled step reads again the cases whose close was rolled back. Without Redis or with an unreadable place the step starts from its first case; a call without a deadline reads everything and does not use the place. Each cut logs how many cases are left.
- **The reads of the cases go together (#7486).** The time of a sweep far from its database is the number of its statements, so the passes that read case by case (in the step retired `close_retired_asset_cases`, its heal `reopen_misretired_cases`, `close_unaffected_patch_cases` and `close_fixed_acceptances`; in the step labels the set-apart notes of `repair_product_fixes`; in the step titles `recount_open_titles`) send them for a batch of cases at once (`core/batched_reads.py`, `CASES` cases and `MEMBERS` members at most). There is one decision rule: the per-case decision itself runs for every case of the batch, and `batched_reads.Reads` stands for its session. When all of them wait for a read, the statements of one shape go out as one `UNION ALL`, one after the other, never two at a time on the connection. `Reads` never writes: a decision that would write, lock a row or change what it read stops, and that case goes through the per-case path as before (its own savepoint, a read of what the database holds then, `locked_case`). A case with nothing to write costs no statement of its own. A statement that fails sends its batch again in halves, down to the one case that cannot be read, which is left to the per-case path too. The deadline is read between the cases, and the first case of a batch is decided whatever the reads took, so a pass always goes on. A read written for a case takes an unnamed `.cte()` to be joined: a name is taken once in a statement, so a named one is sent on its own. Nothing is skipped because it did not change: a device goes stale by time alone.
- **The signals of the members are read by primary key (#7486).** `CtemCaseIssue.external_id` is a text. A join on `cast(CtemSignal.id, String)` can use no index and reads the whole signal table, for one case as for all. Join on `CtemSignal.id == member_signal.member_signal_id()` instead: NULL for the member of another source or a malformed id, so neither stops the read.
- **Each sweep says what each step sent (#7486).** `db` in the counts of a sweep with a deadline, so in its log line and in `get_ctem_pass_outcomes` (`runs.case_sweep`), gives per step `statements` and `ms` in the database; a cancelled sweep keeps them up to the step it was in.
- **The sweep always moves on (#4084, #6628).** In `_case_sweep` the catch-up reads the pass deadline (`catch_up(deadline=...)`: past it, nothing is read or asked), and the sweep is called with `min_steps=1`: its first step runs even past the deadline, so the cursor moves on every call and over `len(SWEEP_STEPS)` calls every step runs. The parked-signal recheck no longer runs here: it is the pass `parked_recheck` (ctem-scope-gate.md), so the steps have the whole budget. A sweep cancelled past its budget keeps the `step` it was in and its `steps_done` in the outcome of its `interrupted` run (`catch-up`, `control fold` and `after the steps` are named too and are no step). Every sweep is logged (`CTEM case sweep: {...}`), a stopped one (`stopped_at_step` 0 included) and a complete one with nothing to do (`round_steps_done` = `len(SWEEP_STEPS)`).
- **A forced step stays inside the pass grace (#4084, reopened after #4086).** A step forced past the deadline by `min_steps` reads a floor of its own, `FORCED_STEP_SECONDS` (5 s, under `PASS_GRACE_SECONDS`), instead of a deadline already past; a step within the budget reads the sweep's deadline. The `declared` step (`close_declared_drift_cases`, #4026) takes that deadline: it stops before the next inventory read or case past it, and it locks each case with `SELECT ... FOR UPDATE SKIP LOCKED`, so a case row another writer holds (or a cancelled sweep whose transaction the server has not ended yet) is left to the next sweep instead of blocking the step until the pass is cancelled. Without it the `declared` step left `running` ran last, forced, on every cycle and the pass was cancelled at its 30 s budget each time.
- **No step is cancelled into the same overrun twice (#4094).** The `retired` step (`close_retired_asset_cases`) and both merges of the `merge` step (`merge_open_duplicates`, `merge_first_measurement_cases`) read the step's deadline too, and stop before the next organization, case or group past it. A step left `running` runs again last, its cursor marked `running-again` (`STEP_RUNNING_AGAIN`); cancelled inside it once more, the next sweep skips it (logged as a warning, `skipped_step` in the counts), completes the other steps and clears its cursor, and the sweep after runs it again from the start. A slow step therefore costs at most two cancelled passes in three cycles (the first overrun and its `running-again` rerun, then one skip), never one per cycle.
- **A patch case with no member affected resolves not relevant (#5772).** After the `retired` step, `case_unaffected_close.close_unaffected_patch_cases` reads each open patch case (signal members only, no validation plan; in id order, `PASS_BATCH` at a time, each batch after the last id read, until the step deadline, so cases left open never hide later ones) as its page reads it (`assets_for_case`, `set_apart_unaffected`). A member is `not_affected` when the inventory holds its asset and reads none of the case's products on it (`product_not_seen`) or reads it on the fix; `stale` when no product reading dates it and no source has seen it for more than `attack_surface.stale_after_days`, with no live record of the same device id (#5625) or of the record it copies (#7449); anything else (outside the inventory, ambiguous, below the fix, unknown, not comparable) is exposed. When every member is `not_affected` or `stale`, the case resolves `not_relevant` with one evidence line per member (asset, verdict, last seen, source, days, signal id), its members closed and its open decisions and timers cancelled as a platform action with that evidence. A gate that waits for a person is closed through only on inventory verdicts; a stale member there is proposed to the gate. Option preconditions, or side findings that cannot be recorded first, keep the case open. The sweep counts it as `unaffected`; the case page's `affected_assets.affected_count` gives the members still affected.
- **An asset the inventory lists no software on is never "not affected" (#6772).** "Product not seen" is an answer only where something was read. For the members no product is read on, `case_versions.mark_software_known` asks once whether the inventory lists any software on the asset, dated or not (`case_gate_products.with_software_listed`); a case whose products are all operating systems is answered by a known `os_family` too. `set_apart_unaffected` leaves the others affected with `unread_reason` `no_software_listed`, for the page, the ticket scope and the close pass alike, and the "set apart" note does not name them. In the pass such a member is `stale` past the threshold, else exposed ("no software listed in the inventory"). A read that fails sets nothing apart. No category is special: a repository, an image or a cloud resource with no software listed reads the same, and as no sync may ever list any there, the closing decision of the case says to check the product on the asset itself or set it apart. A partial list counts as read. A case closed on such a member before this rule is not reopened, by the upgrade repair either (`Verdict.never_read`).
- **A host the case's decisions are about is on the case, and holds its unaffected close (#6306).** `case_assets.decision_hosts(events)` reads the hosts the case's pending evidence requests ask about (the request's `assets` text split on commas, semicolons, new lines and "and"; one host-shaped name each, never a sentence, never an opaque device id; at most `MAX_DECISION_HOSTS`), and `merged_assets` adds those no issue or validation names with provenance `decision` (resolved to the inventory row at read like an issue-named row). `case_unaffected_close.unweighed_hosts` keeps a case open while an evidence request about a host no member verdict weighed is unanswered, so the pass never closes it "obsolete" unweighed.
- **The "set apart" note names the devices the table sets apart (#7056).** `product_fix_repair._record_set_apart` no longer has a rule of its own: `set_apart.set_apart_members` reads the members as the close pass does (`_read_members`), applies `set_apart_unaffected` with the versions the signals report (#6264), then leaves out a device whose finding is still open in the case's table. A read that is not whole (`case_versions.set_apart_is_whole`: the inventory, the gate record, the names, the software lists; the signals' devices and the findings too) writes no note, neither a device the next read takes back nor "none". A note already written is history: the next pass writes one corrected note where the list changed. A member kept affected by its signal's version reads `no_data` in the table with `signal_version` and a reason that names it, so the case is not closable on it.
- **A patch case is read under the names the scope gate verified too (#6661, `services/ctem/assets/case_gate_products.py`).** An advisory may name a product otherwise (`Linux`) than the inventory (`kernel`), so the fix map's names alone read "product not seen" on a member the gate had verified. `_patch_assets` (page, ticket scope, sweep) and `patch_versions` (running versions, the close guards) also read the `software` of every hop with `version_verified` true, on every member of the case and on no other asset: a gate name never joins one. A row already read under a fix-map name keeps its result. A distribution's own build (`is_distribution_build`, by vendor or by how the version is written) is `not_comparable`: fixes are backported under its own numbering. A member a kept hop cites, on which the product is not found, is `not_comparable` as well, until a software reading of the asset newer than the decision no longer lists it. When the gate's record cannot be read, no member is set apart. A server whose release the vendor lists as not impacted therefore stays exposed: a person closes that case.
- **A product with no fix on the case does not decide for the others (#6757).** A gate-named product the case holds no fix for (`FIX_NOT_KNOWN_FOR_PRODUCT`) stays listed among the running versions, but its state `defers`: it decides and dates the device only when no other product is read on it (`case_versions._decides`, one rule for the table, `patch_versions` and the close pass). A distribution build and a disagreement between the gate and the inventory still decide. The exception is a product whose installed version the gate compared and found affected (`version_basis` `below_fix`, `exact` or `range`): `affected_no_fix` names it, that product leads the running versions, the fixed version is empty, the row stays `fix_unknown` with that reason (beside the missing build line when there is one), and neither a closed finding, a retest nor the close pass settles the device. A gate hop that proved an operating system on the device's OS build cites that system, not an installed product whose name holds the word; a decision stored before is read the same way, by its `reference`. `missing_fix_lines` names only the lines no fix of the case is on. When a device runs several products and one is below its own fix, that reading leads the row and `below_fix` names it.
- **A longer product name is another product on the case too (#7547).** A stored hop on a label that carries its reference's product and goes on with other product words (`Microsoft Edge Game Assist` for `Microsoft Edge`, `primary_assets.another_product`) proved nothing, unless a source names that product: the decision's `software_refs`, a product of the case or of its signals. Such a label is in `GateProducts.others`, never in `affected`: no fix of the case is its own, it is listed and defers (#6757). A device whose own product is on the fix reads `fixed`, one below it stays `below_fixed`, and one that runs the longer product alone is `not_comparable`. An open case corrects itself at its next read, no stored decision is rewritten.
- **What holds an agent's not-relevant close holds the sweep's (#6661, `case_unaffected_close.close_hold`).** The holds are those of `not_relevant_hold.holds_of`; the pass adds what its inventory read answers. `proven affected`, or a failed check that proves the exposure, is answered only when every member is read on the fix by a reading newer than the verdict (`scoping_since`) or the last failure; a product not seen or a stale device answers neither. A scoping not settled below the bar is answered only when the record names the hosts of its question (evidence requests asked since the verdict, no source recorded unreadable, no decision left without an answer) and all are members read since. Repository branches the newest relevance record names that the inventory did not read hold it too (#7569). A person's decision that chose this close lifts the holds, as for an agent. A held case and its decisions are left as they are, with one history line per reason.
- **The cases recompute runs detached (#4063).** The `cases recompute` pass only starts `cases_refresh.scheduled_pass` in a background task (one per process) under its own budget `REFRESH_BUDGET_SECONDS` (240 s), read before each identity: past it the identities left are kept in `ctem:cases:recompute-pass-left:<vertical>` (`deferred` in its counts) and the next cycle recomputes them before the interval slot is taken again. One recompute of a large case set no longer runs the pass into its cancellation.
- **One slow delivery never holds the signal inbox (#4063).** `inbox_drain.drain` bounds each `record()` call by `RECORD_TIMEOUT_SECONDS` (5 s, under the pass grace): a delivery past it is logged once and counted `retried`; it keeps its claimed attempt (#4152) and the drain selects the fewest attempts first, so a delivery slow every time goes behind the fresh ones instead of heading every batch, and is dead-lettered with an error line after `MAX_SLOW_ATTEMPTS` (10) timeouts (#4280). The selected batch is then recorded oldest first (`created_at`), so `coalesce` keeps the latest update of an object even when an older one of it was retried. Timeouts and failures share the `attempts` column: a delivery that timed out and then raises is dead-lettered once its attempts reach `MAX_ATTEMPTS`, the cap of a recorder that raises. One `drain_within` pass shares the scope gate's per-organization reads (software profile, link index, OpenCRQ: `scope_gate_store.shared_reads`), so a delivery no longer rebuilds them in its own session. The batch goes on. A retry after a partly committed recording re-runs `source_events.note_event`, which is idempotent on the source object (its dedupe key).
- **The signal inbox drains a large catch-up (#4172).** On a large inventory each delivery still ran past `RECORD_TIMEOUT_SECONDS` after #4152: the shared reads lived for one pass only, and the delivery that started building the profile was cancelled at its timeout with the build, so the next delivery started it again and almost nothing recorded. Now the drain keeps the shared reads across passes (`signal_inbox._SHARED_GATE_READS`, passed to `shared_reads(store)`, values older than `READ_CACHE_SECONDS` dropped on entry) and builds them ahead of any recording in a task of its own (`_gate_reads_ready` -> `scope_gate_store.prepare_shared_reads`: profile, link index, fallback reader and OpenCRQ scenarios, each loaded afresh), again `PREPARE_MARGIN_SECONDS` before they expire; a build longer than one pass keeps running and the pass claims nothing. The OpenCTI and OpenCRQ reads of a signal's CVEs and threat (`cve_software`, `threat_software`, `cve_fixes`, `cve_scores`, `opencrq_scores`) are shared too, only once they answered. The claim is cancel-safe: a cancellation gives back the attempt of every claimed row not yet settled (the one being recorded included, shielded); a recording starts only with `RECORD_TIMEOUT_SECONDS` left before the deadline, and a batch is not claimed without that time left, so the pass ends inside its budget. The pass is tracked as `signal_inbox` (`pass_runs.track`, counts recorded / retried / dropped / coalesced / deferred) and `get_ctem_pass_outcomes` answers `signal_inbox_depth`. Since #4281 the webhook counts every accepted delivery (`signal_inbox_metrics.note_accepted`: Prometheus `xtmone_ctem_signal_inbox_accepted_total{provider}`, a Redis minute bucket and a per-source hour bucket), each pass adds its counts to `xtmone_ctem_signal_inbox_settled_total{outcome}`, and once per hour `check_baseline` logs one warning per source (provider, integration, event key) whose last hour passes 10 times its 7-day hourly median and 1,000 deliveries, once per episode; `get_ctem_pass_outcomes` answers `signal_inbox` (top groups, oldest age, rates, drain estimate, deferral reason) and, with `inbox`, the composition and the claim head. All of it is read only: nothing is claimed, reordered or deleted.
- **The signal inbox never loses a delivery (#4280).** OpenCTI never resends a webhook, so a deleted delivery is lost for good: `signal_inbox._delete_many` is called only on the rows of a batch recorded, folded by `coalesce` or `_superseded`, or settled `recorded_noop`, all of them deleted together in one statement and one transaction a batch (#4671: one delete and one commit a delivery were half of what a pass spent on ctem.one); a batch cut by a cancellation deletes what it recorded and gives the rest back in one shielded step (`_settle_cut_batch`). A row past `MAX_ATTEMPTS` (raised) or `MAX_SLOW_ATTEMPTS` (timed out) is dead-lettered (`_dead_letter`: `dead_lettered_at`, `last_error`), kept out of the claim; administrators list it (`GET /api/v1/ctem-signals/signal-inbox/dead-letters`, `dead_letters`) and put it back with attempts at zero (`POST .../signal-inbox/dead-letters/replay`, `dry_run` by default, `replay_dead_letters`); `get_ctem_pass_outcomes` answers `signal_inbox_dead_lettered` and the gauge `xtmone_ctem_signal_inbox_dead_lettered` follows it; `signal_inbox_depth` counts the live rows only. The claim (`claim`) is a lease (`claimed_until`, `CLAIM_LEASE_SECONDS`) and spends no attempt: an attempt is counted by `_retry` / `_dead_letter` when a recording raises or times out, so a pod killed mid-batch leaves the claimed rows as they were, claimable again once the lease expires; a give-back only releases the lease. The claim reads the fresh lane first (accepted in the last `FRESH_WINDOW_SECONDS`, newest first, up to `FRESH_SHARE` of the batch), then the other-kinds lane (#4973: the oldest deliveries that are not OpenCTI `create`, up to `OTHER_SHARE` of the batch and at least one row, on the partial index `ix_ctem_signal_inbox_claim_other`, so an OpenAEV result never waits behind a bulk import's creates; a share it leaves unused goes to the backlog), then the retry lane (#5235: the oldest deliveries that already spent an attempt, up to `RETRY_SHARE` of the batch and at least one row, read on the `attempts > 0` range of `ix_ctem_signal_inbox_claim`, a few rows: the backlog reads fewest attempts first, so a retried delivery otherwise waited behind every fresh row of a steady backlog; `_retry` holds a failed row out of every claim for `RETRY_BACKOFF_SECONDS` by setting its `claimed_until` ahead, so the next batch of the same pass never takes it again at once), then the backlog by attempts and age on the partial index `ix_ctem_signal_inbox_claim` `(attempts, created_at) WHERE dead_lettered_at IS NULL`, and is sized to the time left at the measured recording pace (`_record_seconds`). A row whose settling raises (a DB connect timeout on its retry write) fails that row only: it is not deleted, keeps its attempts and gets its lease back, and a drain worker whose claim raises stops alone, never the pass's `TaskGroup` (#5235). The seconds-long builds of other passes (the primary-asset reacher index of `primary_assets.load_index`, the held identifiers of `organization_asset_store.match_assets_by_identifier`) run off the loop in a bulk lane of their own (`run_in_cpu_lane(..., lane="bulk")`, `BULK_LANE_SIZE` one at a time), never in the gate lane (`CPU_LANE_SIZE`) the recordings' `resolve` / `decide` steps wait on (#5235). The pass counts recorded / retried / dead_lettered / coalesced / deferred.
- **Signal inbox throughput (#4280).** A pass runs `drain_workers()` workers side by side (`DRAIN_WORKERS`, at most `CTEM_SIGNAL_INTAKE_DB_POOL_SIZE`, since every recording takes an intake connection), each claiming its own batch under `SKIP LOCKED`, all under the same kept gate reads and record-time gate; `get_ctem_pass_outcomes` names `workers` in the pass settings. `accept` stores the object key of an OpenCTI update (`object_key`, the key `coalesce` folds on), and before a batch records, `_superseded` reads the latest live update of each object it names on the partial index `ix_ctem_signal_inbox_object_key` `(object_key, created_at) WHERE object_key IS NOT NULL AND dead_lettered_at IS NULL`: an earlier update is folded (counted `coalesced`) into the later one waiting anywhere in the backlog, never into a dead-lettered one; a failed read folds nothing. Rows accepted before the column existed carry no key and fold within their batch only.
- **Software `has` deliveries fold per signal (#4888).** An NVD import with software delivers one `Software has Vulnerability` relationship per affected version, each its own OpenCTI object, so the object fold never folds them while the listener records them all on one signal (`CVE|family`, the CVE alone for a placeholder Software). `accept` stores for such a delivery the signal key instead (`signal_key`, prefix `sig:`, from `signal_listeners.software_fold`, which computes the listener's own dedupe key). Before a batch records, `fold_signals` keeps the latest delivery of each signal and writes the others' versions into its payload (`_xtm_folded_versions`: the first `SOFTWARE_VERSIONS_KEPT` versions and the count), and `_fold_into_later` gives a batch row's versions to the latest live delivery of its signal waiting in the backlog (locked `SKIP LOCKED`, never one under another drain's lease) and folds the row; both are counted `coalesced`. The listener merges the carried versions into the signal evidence and `merge_evidence` adds the folded count to `software_versions_total`, so the signal reads as if every delivery had recorded, through one scope gate run. The fold reads no inventory: a delivery is never dropped because its product is not installed, and the gate decides the signal again when the product arrives (`recheck_parked`). A delivery naming a tracked organization or from the PIR playbook is never folded this way.
- **The signal inbox drains on its own loop in the worker (#4671).** `background_role.run_worker_loops` starts `background_passes.run_signal_inbox_loop` beside the passes' cycle: the drain runs pass after pass under the same budget, grace and tracking (`run_pass("signal inbox", ...)`), sleeping `DRAIN_LOOP_BUSY_SECONDS` (1 s) after a pass that settled deliveries and left none deferred, `DRAIN_LOOP_IDLE_SECONDS` (10 s) otherwise (`signal_inbox_loop_sleep`), on the intake engine. While it runs, the cycle's `signal inbox` pass returns at once (`_drain_loop_running`); a web process running the passes without a worker drains the inbox in its cycle as before. Before it, the inbox drained once a cycle behind twenty passes (ctem.one, 10 Dec 2026: one pass every ~80 s, 35 to 144 recorded, 95,792 waiting). Placing the worker in the zone of the PostgreSQL primary is a deployment setting of the instance, not code.
- **Signal inbox pre-filter and its measure (#4280).** One gate only (#4282): before a batch records, `settles_as_noop` settles a delivery no recorder can use as `recorded_noop` (deleted in one statement by `_delete_many`, counted settled), on the existing exclusions alone: an OpenCTI delivery that no listener row matches, or whose source or integration the cached exclusion maps take off, and that names no tracked organization and is no analyst mark; an unverified delivery or Copilot mode records nothing either. An OpenAEV or other delivery, or one the exclusion maps are not cached for, always records; each integration of the batch still gets its last delivery stamped once. `tests/test_ctem_signal_inbox_perf_postgres_4280.py` (integration) builds a 1M-row backlog on PostgreSQL with the recorders at a fixed 5 ms and guards twice the targets: claim p95 and inbox overhead per delivery under 200 ms, drain rate over 100/s, depth falling at every pass, a fresh delivery recorded in the first pass, a past-cap delivery dead-lettered then replayed, a claimed row's attempts unchanged after its lease. Run with `-s`, it prints the measured figures.
- **Visibility.** A cancelled pass logs one warning naming the pass and what the cancellation left (`cancel_note`: the slot given back, or the rest waiting for its next due run), and is counted per pass over a rolling hour in Redis (`ctem:pass-cancelled-at:<pass>`, a sorted set scored by the cancellation time, trimmed to the last `CANCELLED_WINDOW_SECONDS` at every write and read, expiring one window after the last cancellation; `cancelled_passes` answers `{count, last_at, slot}`, and a key of another type is left out, never raised; #4076): `get_fleet_health` answers it as the `ctem_pass_cancelled` finding for a fleet with a case automation, each pass with its count in the last hour and `last at HH:MMZ`, and no finding once the hour holds none (#4049, #4076). Its evidence names each pass by its stable id (`pass_id`: the display name in snake_case, `inventory_staleness` for the inventory evaluation; #4703), the name `get_ctem_pass_outcomes` takes as is: a tracked pass answers its runs, any other its budget and cancellations as `not tracked`. The case sweep is tracked as `case_sweep` (`pass_runs.track`, settings `case_sweep_settings`: budget, grace, recheck share, `min_steps`, steps, cadence; outcome its counts, `partial` when stopped at its deadline, `interrupted` with the budget's reason when cancelled; #4703). The former hashes under `ctem:pass-cancelled:<pass>` are no longer read and expire within the hour after an upgrade. A cycle longer than `CYCLE_WARNING_SECONDS` logs one warning naming its slowest pass; the scheduler tick marks each of its remaining steps (`3a-quater ...`), so its overrun warning names the step that ran long.

### Demo cases (#3475)

A demo case is a copy of a case staged for a recorded walkthrough of the decision flow, outside the loop. Column `ctem_cases.demo` (boolean, default false; migration `y3475ctemdemo1`). Code: `services/ctem/cases/case_demo.py`.

- **Clone.** `clone_ctem_case(case_id, title?)` (agent tool) and `POST /ctem-cases/{id}/clone` (body `{demo: true, title?}`), administrators only. The clone takes every loop column of the source (`COPIED_COLUMNS`: state, owner, SLA, tickets, validations, evidence fields, keys), a copy of its members (same `source:external_id` and open flag, by reference: the source issues and signals are untouched) and its whole history (events copied with their times), then one `note` naming the source. Any state, a resolved case included. The source case is never written.
- **Reset to a pending gate.** `reset_to_gate` (`scoping`, `mobilize` or `validation`; tool argument and clone body field) starts the copy on that gate pending (`case_demo.RESET_GATES`). Its history stops before the source last waited on the gate (`reset_cut`), then one `gate` `waited` event carrying the source's own actor, reason and evidence (no copy note: the timeline reads as production, #3528); tickets, resolution and accepted risk are dropped, and the validation results too before a scoping or validation gate. The copy is `waiting_decision` with its own card keyed on the copy (`ctem:<gate prefix>:<copy id>`, the prefix of `gate_keys.GATE_ITEM_PREFIXES`), copied from the source's newest card of that gate (its answer cleared) or a plain approve / reject card (`default_ask`). The card reproduces the decision as the source was asked it (#3528, `asked_of`): the card's own `ask` while it holds one, else its newest `decisions` row's (answering clears `item.ask`), with question, context, full context, options and effects, recommendation and links; its deadline and recipient groups are dropped. The copy's card waits for the administrator who cloned it (`waits_for_user_id`), never the source card's recipients (user or groups), and its description is the source's brief without the stamped notes on top (`brief_of`: the `ANSWERED` note and the source's history stay on the source). Every mention of the source id in the ask, payload, title, description and `blocked_reason` (the technical details) is rewritten to the copy (`repoint`); the owner agent is kept, so Ask the agent works. No `[Demo]` prefix or demo wording reaches the card, its timeline or its answer result: the demo flag stays on the case row. The card payload's `demo_reset` names the step the gate leads to (`next_state`); its answer (`record_demo_answer` with `replay`) moves the copy alone there, back to analysis on a declining option, and nothing runs. An unknown gate is refused (422, or a refusal from the tool). The source and its card are never written.
- **Outside the loop.** Every loop read skips `demo` (open cases for a signal, the control-decay roll-up, the SLA sweep, the stall sweep, the catch-up announce, the owner routing, the routing scan, the ticket sync, the OpenAEV result match, the asset retire pass, the acceptance expiry, the validation ref lookup) and so does the recompute scope (`case_merge.scope_cases`): a source read never moves a demo case. `case_publish.publish_pending` drops every `ctem_case.*` event of a demo case (`drop_demo_events`), and `case_run_start` skips a run about one (`case_demo`).
- **Hidden.** `GET /ctem-cases` and the counts leave the demo cases out; `include_demo=true` adds them to the rows (row field `demo`) and never to `counts` (`cases_view.list_for_viewer`). The Cases page (list and board) shows them to an administrator by the URL alone, `?c_demo=1` (`frontend/src/pages/xtm-one/ctem/cases-demo-param.ts`); anyone else's `c_demo=1` is ignored. No UI control exists on purpose (#3549, Sam, 3 Dec 2026: no demo switch ships in a release or shows in a recording): no switch, pill, chip, badge, count or tooltip says demo copies exist or that the route is on, the toolbar reads exactly as in production, and a saved view never keeps `c_demo`. A demo row and board card carry no mark and read exactly like a live case (#3528: nothing on screen says demo, the flag stays backend-only), and the quick filter chip counts leave them out (`caseQuickFilterCount`).
- **Gate answers recorded only.** A `ctem:` gate item may be filed on a demo case. `work_item.answer_work_item` records its answer on the case history (one `gate` event, to `answered`, the option as evidence) and ends the item `done`: no owner run is dispatched, the case status does not move, no ticket, no event, no loop step. Such an item never joins a decision group (`decision_groups._case_facts` answers none for a demo case), so it keeps its own card and its own answer path.
- **No ticket.** `ticketing.sync_one` answers `DEMO_CASE` for a demo case before any settings read: no ticket is read, created, relinked or recreated, whatever the tool or the endpoint asks (the copied `tickets` stay as the source's record).
- **Administrators only.** `include_demo` on `GET /ctem-cases` is honoured for an administrator alone and ignored for anyone else; the client reads pages past the counted total only when it asks for the demo copies.
- **Delete without side effects.** Deleting a demo case cascades its rows and cancels the items and timers whose key or `ctem_case_id` names it (never by the copied simulation ids, which name the source's items); it releases no signal to the scope gate and turns off no threat-package coverage: both belong to the source.
- **Out of the maintenance passes.** The signal purge (`signal_purge._signal_cases`: its counts, artifact counts and case batches) never selects a demo case, although it carries its source's `signal` members and history, and a `module_artifacts: remove` purge keeps every OpenCTI or OpenAEV object a demo case still records (`demo_held_artifact_ids`, outcome `kept: a demo case still records it`): a demo copy shares its source's package and scenarios. A clone is refused while a purge job runs (`case_demo.CloneBusyError`, checked before the copy and after its flush; 409 on `POST /ctem-cases/{id}/clone`, a refusal from `clone_ctem_case`), so no clone commits after the purge read the demo cases; the threat-package repair (`threat_package_live.repair_stored_packages`) never reads or writes one. Only the demo-case delete removes a demo case.

## 10. Slices

| Slice | Content | Gate |
|---|---|---|
| S0 | this document and the mockups | UX Director design APPROVE |
| S1 | model, migration, grouping, state machine, API, tests | CI |
| S2 | agent tools, grants, tests | CI |
| S3 | board, list, case page, widget, i18n x4 | CI + UX APPROVE, before/after captures |

## 11. Tests owed

- Grouping fixtures: same product and fixed version -> one case; two fixed
  versions -> two cases; course of action wins over version; no fix -> "No
  known fix", no case.
- Recompute keeps state, owner, due date and history; resolved when every
  member closed; reopened when they come back; merges and splits survive.
- State machine: accepted risk needs owner, reason, expiry; expiry returns to
  needs attention, or resolves with nothing left open (#6841); an agent cannot accept risk; resolve needs evidence.
- API and tool round-trip; existing CTEM tools unchanged (contract test).
- Layout: saved layouts without `cases` load unchanged.
