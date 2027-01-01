# CTEM reconcile and scope gate

Second brick of the CTEM loop spine (signal, reconcile, scope gate, case,
validate, decide, mobilise, re-test, close and feed back). It takes the
signals of `ctem-signals.md` and decides, without a model call, whether each
one is real (reconcile) and whether it lands where it matters (scope gate).
The case step reads the outcome to open a case.

Code: `backend/app/services/ctem/scoping/scope_gate.py` (pure rules, `decide`),
`backend/app/services/ctem/scoping/scope_gate_store.py` (reads the inputs, writes the
decision). Tests: `backend/tests/test_ctem_scope_gate.py`.

## 1. When it runs

- After a signal is first recorded, by the API, the agent tool or a listener.
  A new sighting of a known signal re-runs it only when the signal is
  unmatched (`to_validate`) or on the watchlist (`watchlist`, #2581:
  `RE_DECIDED_ON_SIGHTING`), so a rising EPSS, a new KEV flag or an asset now
  internet-facing can confirm a watchlist signal and open its case; a
  discarded signal (gate or person) is not decided again by a sighting. A
  failure is retried once with local reads only
  (no OpenCTI or OpenCRQ call); a second failure leaves the signal `new`; it
  never refuses the signal. A remote read on this path never commits the
  gate's session (it decides inside a savepoint) and is bounded in time. The
  bulk CVE prefetch (`prepare_cve_reads`, no savepoint open) still hands the
  pooled connection back during its OpenCTI reads.
- Every 90 seconds, on its own Redis slot (`ctem:signals:recheck-new`), never
  the hourly case sweep's (#2530): the signals still `new` past a 10-minute
  grace (a record-time failure, a case-delete release whose background
  re-decision was lost), oldest first, each in its own savepoint, 500 per
  batch committed one by one, batch after batch until a short batch or a
  20-second budget (`drain_new` over `recheck_new`): a backlog of thousands
  drains in minutes and nothing waits "for reconcile" for good. This path
  never opens a case; the case sweep keeps its cadence.
- After a profile change (assets, groups, primary assets, owned domains, tech
  stack, shipped products): the unmatched signals (and the `version_not_affected`
  and `asset_not_seen` discards) decided before the newest profile version are
  decided again (`recheck_parked`), every one whatever its age (#4282: no
  retention window bounds it any more, so a CVE parked for months is placed the
  day its product is added). A signal it confirms opens its case at the next case
  sweep, grouped by case key, never one case per host, and at the paced rate
  (`CTEM_CASE_OPEN_PER_MINUTE`, 10 by default). #6628:
  - It is a pass of its own, `parked_recheck`
    (`background_passes._parked_recheck`), on the kept gate reads, never a part
    of the case sweep. It runs every cycle while it decides, rests 10 minutes when
    nothing is owed or while the `new` backlog is high, and 2 to 10 minutes after a
    run that decided nothing.
  - The proof that a row is done is its decision, never `updated_at`:
    `decision.profile_read_at` (when the kept profile and link index it was taken on
    were read), else `decided_at`, against the last profile save. The partial index
    `ix_ctem_signals_parked` holds that proof, so neither the selection nor the count
    of what is owed (`phases.owed`) reads a decision.
  - A row cut at its limit, a row whose decision the gate kept because an OpenCTI
    read or a score is missing (`kept_decision`) and a row OpenCRQ did not answer for
    (`scenarios_unanswered`) go behind the others and are still owed. None is a
    decided row.
  - OpenCRQ connected but not answering, whole or in part
    (`ScenarioIndex.unanswered`): a row keeps its decision when a risk scenario could
    change its outcome, which is checked by deciding it a second time as if every
    asset were held by a critical scenario. The others are decided. With no OpenCRQ
    connection, or a refusal, every row is decided without the scenarios.
  - Each reader's risk scenarios are read in a task of their own
    (`start_scenario_read`, 120 s at most, 3 readers at a time, 5 calls at a time
    each). A read longer than a pass serves the next one; only an answer is kept.
- Watched findings on hosts outside the inventory (#7317, section 4.1): the same
  pass also selects, for half of its rows at most (`_watched_select`, clauses in
  `watched_findings.py`), the ones that are due:
  - parked `subject_unresolved` by a build before #7317: decided once;
  - an asset record written since the decision names the host (its name, full
    host name or host label), whoever wrote it: a sync, an import or a person;
  - a weakness, once the profile is saved, as for a parked signal.
- Vulnerabilities no CVE names (#7333, section 2), in the same half: parked by a
  build that did not read their OpenCTI record (once); watched `no_product_named`,
  once a day, 50 records a round trip; open while a signal of their CVE exists.
  The other watched signals are never decided again in bulk, so an asset sync no longer goes
  through the whole pile. The selection reads the reason and source indexes that
  exist: no index of its own.
- After a person changes the criticality, the group or the tags of an asset
  (#7355): the signals held for their scope (`HELD_BY_SCOPE`) on that asset are
  decided again. The write marks the record (`signals_due_at`) and answers how many
  signals that is (`signals_to_check`, counted up to 10,000, `null` when the count
  took over 3 s). The pass `changed_recheck` (`scoping/changed_recheck.py`) takes
  the marked records, oldest change first, 50 records and 200 signals a run, and
  clears the mark once every signal was decided on an inventory read after the
  change. A signal names its assets in `decision.reconcile.assets`; the partial GIN
  index `ix_ctem_signals_held_assets` holds those names, so neither the count nor the
  selection reads the other held signals. A bulk change never opens a wave of
  cases: a run confirms at most `CTEM_RECHECK_HELD_OPEN_CAP` signals (50 by default)
  then rests 10 minutes, and the case sweep opens at `CTEM_CASE_OPEN_PER_MINUTE`.
  A sync marks nothing: its own held recheck follows it.
- After a save that changes one of the three criticality settings of the policy (#7389, section 3): the save marks
  `exposure_policy_settings.signals_due_at`, answers `criticality_recheck.signals_to_check` (counted as above), and
  the same pass `changed_recheck` decides every signal held for its scope again, after the changed assets, under the
  same limits. Migration `h7389policy1` marks every saved policy once, so the signals the former rule held are
  decided again after the upgrade, never all at once.
- After an inbound asset sync (#3509): an asset sync writes records, never a
  profile version, so the pass above never sees it. A run of an inbound
  `assets` sync that wrote asset rows, and the run after it, decides again the `to_validate` / `subject_unresolved` signals
  of its own source (`source_provider` equal to the sync's source) last decided
  before the run (`recheck_source_unmatched`, 100 per savepoint, halved on a
  statement timeout, 50 batches per run at most, `ctem_source_rechecked` in the
  run's result): an OpenAEV `asset_created` signal decided before the next
  OpenAEV asset sync matches once that sync brings the asset in. Each batch runs
  in its own savepoint, so a recheck error never rolls back the asset rows the
  sync wrote; the primary organization lookup before the batches has its own
  savepoint too. A signal the live listener decides while a run is between its
  writes and its commit is taken by the next run of the same sync, which
  rechecks even when it writes nothing (`source_recheck_due` reads
  `rows_written` and `added` of this run and of `last_result`): only a run whose
  inventory gained an asset makes the recheck due, so a run that only updates
  assets (every GitHub run moves `last_seen`) never re-decides the backlog.
  An endpoint run (Defender, Intune) whose software changed also decides again
  the `to_validate` signals of every source whose recorded software references
  name a product it wrote (#5700, #6335): `version_not_verified` ones on the
  products it read with a running version, `subject_unresolved` ones on every
  product it wrote (its own source left out when the own-source recheck above
  ran; watched `finding_unlinked` weaknesses included, #7317), in one
  `VersionRecheckMatcher` scan per run, same scan cap, match budget, bulk CPU lane
  and savepoints (`recheck_version_unverified`). The
  recheck (source and held) is the signal side of the run: it is tracked as the
  pass `inventory_signal_recheck` (`get_ctem_pass_outcomes`) and written under
  `signal_recheck` on the result, never as the inventory's `warning`: a recheck
  backlog or failure never turns an inventory sync row orange. An assets run of a
  source that declares it (`LEFT_OUT_DISCARDS_SIGNALS` of
  `inventory/connectors/code.py`, GitHub today; #6760) records the repositories
  its filters leave out (`left_out_repositories`,
  `owner/name` to `fork` or `archived`, read from `repo.fork` and `archived`);
  the gate flags a signal of that source on such a repository even when its
  delivery carries no `repository_fork` flag, so it is discarded `repository_not_imported`
  at ingestion, and the run discards the waiting ones in bulk
  (`signal_recheck.left_out_discarded`). A run that owes the recheck and
  cannot complete it (a provider error, a failed recheck, an exception) records
  `source_recheck_pending` on its `last_result`, so the obligation survives
  until a run decides the backlog. Signals of another source are never read.
  The source, version and held rechecks due in a run share its 240 s
  (`RECHECK_WALL_SECONDS`, #6607): each gets an equal part of the time left when
  it starts, and the time one leaves unused goes to those that were cut. The held
  and version rechecks stay owed the same way (`held_recheck_pending`,
  `version_recheck_pending`) when they are cut by the time or the round cap, fail
  or are interrupted, and the pass then reads `partial`. `version_recheck_pending`
  holds a position, never a list of products: `since` (the signals decided before
  it are to decide), `after` (the last candidate read) and `again` (software was
  written while it was owed). The next run takes it even when it changed no
  software, on the products of its source in the stored inventory (the operating
  systems of its devices included) and those of its own read, from that position;
  when the candidates run out and `again` is set, it goes over them once more from
  the oldest. A frequent read therefore never sends it back before it reached the
  end.
  A run cut under the recheck (#4329: a worker shutdown cancels it, its
  connection closes inside a savepoint) ends there instead of logging a recheck
  warning: its writes roll back, the sync row records `interrupted: true`,
  `transient: true`, `error: "interrupted (worker shutdown), retried"` and its
  own `started_at` / `ended_at`, and the scheduler retries it after the first
  retry delay (5 minutes). A live run refreshes its Redis lock every
  `LOCK_REFRESH_SECONDS` (60 s; the lock lives `LOCK_SECONDS`, 300 s), so a run
  of any length keeps it and a second run of the same sync is `skipped`; a
  scheduler tick that finds the lock held records nothing and tries again after
  the first retry delay.
- Identity keys (#3509): an evidence's `macs` (normalized, virtual-interface
  prefixes ignored) and `external_references` match an inventory row's `mac`
  and `external_id`, so a machine one source created (OpenAEV fed by Defender)
  matches the row another source holds (Intune); a row matched that way is
  never listed as a host not in the inventory. IPs are never an identity key.
- Device identifiers (#6306): an evidence value equal to an inventory row's
  `device_id` (the Entra device id Intune and Defender share) or `serial` names
  that row, as the inventory matcher answers (#5614). A device-scoped finding
  (its provider declares the `event` in `one_device_events`, #6760: Defender's
  `defender_device_vulnerability`,
  whose `assets` are one device's name, machine id and identity keys) that
  matched an inventory asset records no `unmatched_assets`: its other
  identifiers are that device's. An opaque identifier (a UUID, a 32 or 40 hex
  digit machine id, `is_opaque_identifier`) is never recorded as a host, and a
  stored decision's list is read without one, so older cases need no backfill.
  At the case read, an identifier the inventory matcher answers ambiguous (two
  unreconciled records of one device hold it) folds as the alias of the one
  candidate the same issue already names (`ambiguous_names.settle_ambiguous`);
  with none, or several, it stays unresolved, never guessed.
- Findings that carry their source's own ids (#6672, `finding_subject`): the
  provider declares the module that reads them (`finding_subject`, #6760). Aikido's
  (`providers/aikido/finding_subject.py`): the repository name and id and
  the image name and id of one finding are one subject. An Aikido id (of the
  issue, the repository or the image) matches inventory rows of source `aikido`
  only, never a row of another source whose `external_id` is the same number.
  An id, and the bare name of a repository named `owner/name` on the same
  signal, are never in `unmatched_assets`. Once the finding's own repository is
  in the inventory, its image moves from that list to
  `reconcile.images_not_read`; another matched asset (the package, the image)
  never hides an unknown repository. Decisions stored before are read by the
  same rule from their signal, with no backfill: an id no evidence key names is
  the all-digit value of `evidence.assets` that is no name of the finding.
- From the Signals page, by the people who read the signals:
  `POST /api/v1/ctem-signals/triage` dismisses (state `discarded`, reason
  `dismissed_by_user`, kept out of every pass until restored), restores or
  re-checks the selected signals or every signal a state filter matches.
  What the platform sets aside itself (#7548) has its own code,
  `set_aside_by_platform`, with `why` in `reason_params` (`case_closed` and its
  `case_id`, `covered_by_inventory`, `version_read`). Both codes are
  `dismissal_codes.HELD_CODES`, the one set every pass, sweep and repair reads
  (`held_until_restored`, `scope_gate_store.dismissed`): never compare to one of
  them alone to know whether a signal may be decided, merged or deleted.
  `dry_run: true` (route and `triage_ctem_signals`, #2341) runs the same
  selection and decisions, answers `signals` (id, state before and after,
  `changed`, `unchanged` or `skipped`) with the counts, and rolls back: nothing
  is written and no `ctem_signal.triaged` event is raised. Each call is one
  page (#2838, route and tool): at most `limit` signals (at most 2000; default
  200 on the tool, 2000 on the route the Signals page posts once) after `cursor`, oldest id first, decided within a 60 s deadline; the
  answer carries `total` (the whole selection), `matched` (the signals
  decided, deferred ones excluded, as the Signals page reports it), `handled`,
  `next_cursor` (pass it back; `null` at the end) and `truncated`, so a held
  backlog larger than one page is walked page by page and never cut silently.
  A page the deadline stops counts the rest under `deferred` and its cursor
  resumes after the last signal decided. An
  administrator also has `POST /api/v1/ctem-signals/add-to-inventory`: one
  profile version declares the subjects of the selected unmatched signals (a
  host an asset, a software a tech stack product, an identity its email domain
  as an owned domain), then the gate runs on them again.
- A host under an owned domain (`*.corp.example`) resolves to it
  (`hosted_under` in the reconcile record) and goes to the watchlist with an
  unknown criticality, never to a case of its own.
- On demand, by an administrator: `POST /api/v1/ctem-signals/{id}/evaluate`
  (one signal) and `POST /api/v1/ctem-signals/evaluate` (the signals not yet
  in a case, one page per call, oldest id first after `cursor`, within a 60 s
  deadline, optionally one gated `state`; the caller loops on `next_cursor`,
  #2882), after a policy change or a change
  of an asset's criticality. A watchlist signal re-enters the gate this way.
  The cases the gate opened before a policy change are never moved by it: `GET
  /api/v1/ctem-signals/vulnerability-policy/preview` (#4125, administrator,
  `scope_gate_backfill.preview`) decides again, writing nothing, the
  signals of every open `code_flaw` and `new_vulnerability` case and counts the
  cases whose every signal no longer opens one (`would_close`, `by_outcome`,
  `by_reason`, `by_repository`), one page per call within 60 s (`next_cursor`).
  A person reads the count before deciding a purge.
  `POST /api/v1/ctem-signals/vulnerability-policy/apply` (#4444, administrator,
  `scope_gate_backfill.apply`) is its write side, run once per repair
  version at boot (`run_upgrade_repair`, Redis marker, advisory lock, 10 pages
  of 200 cases per organization): an open `code_flaw` / `new_vulnerability`
  case in `new`, `analyzing` or `waiting_decision` (with a validation plan too,
  #4466: the plan ends with a history note, counted in `validation_plans_ended`),
  whose every signal today's gate keeps out on a vulnerability reason
  (`score_below_policy`, `below_severity_floor`, `dev_dependency`; never
  `score_missing`), on a settled OpenCTI score read (`reconcile.score_lookup`
  in `LOOKUP_SETTLED`: a failed read never ruled KEV out, so the case stays
  `unchanged` for a later pass) and with no open member of another source, resolves
  `not_relevant`: its gates, timers and evidence requests cancelled, each signal
  re-keyed with its new decision record and the failed checks in the history
  line. A case whose gate waits for a person gets the close proposed once
  (#3802). A case kept by a scenario, scope or criticality reason, or by one
  signal still `case`, is `unchanged`. Answers `re_decided`, `close_proposed`,
  `unchanged`, `errors` (a case that raises is rolled back alone) and
  `next_cursor`. It reads no OpenCTI software remotely beyond the prefetch and
  adds nothing to `new_signal_recheck`.
  #6320: the same rows are also read again on schedule, by a pass of its own
  (`score_recheck`, `background_passes._score_recheck`, after the case
  sweep, on the kept gate reads). The OpenCTI update that scores a CVE sights
  the vulnerability's own signal, never the `has` relationship signal keyed on
  the CVE, so without it a hold "until a score is read" never ended.
  `recheck_score_missing_due` takes the `score_missing` vulnerability watchlist
  signals of every organization last decided more than 24 h ago
  (`SCORE_MISSING_RECHECK_AFTER`; EPSS is published once a day), 500 oldest
  first, on the partial index `ix_ctem_signals_score_recheck`. The age is read
  on the recheck clock (`recheck_clock`, #6539): a re-sighting moves
  `updated_at`, so a hold seen more than once a day never aged in. Their scores are
  read first, in bulk and without the software (`_screen_scores`: OpenCTI, then
  OpenCRQ for what it left empty). A row still unscored
  (`scope_gate.held_for_missing_score`, the threshold order of `decide`)
  keeps `score_missing` and goes to the back of the queue in one write, counted
  `unscored`; only a row whose hold ends goes through the gate, in its own
  savepoint; a row not read in time keeps its place, `deferred`. The rules are
  unchanged. The pass runs every cycle on a backlog, else after a 10 minute
  rest. A backlog of CVEs no source scores is held by design, so the pass is
  judged on its outcome (`get_ctem_pass_outcomes`), never on the `score_missing`
  total.
  #6539: a decision taken with no remote read (a re-sighting inside
  `local_record_time_gate`) that needs a score and did not read it never
  replaces a verdict that weighed the scores (`keeps_scored_verdict`): the
  signal keeps its state and decision. Its scores are due for this pass
  (`note_scores_due`: `decision.scores_due_since`) when the sighting changed a
  field the gate reads, or when the verdict is over 24 h old, so a rising EPSS
  still confirms a signal that keeps being seen (#2581). The pass reads such a
  row with the `score_missing` ones; with no score read it keeps the verdict and
  is read again a day later. A verdict taken before the score thresholds (not in
  the inventory, version not affected) is not kept, and a KEV flag in the
  evidence is decided at once.
  #5723: a signal its own agent recorded (`recorded_by` equal to
  `recorded_by_agent_id`, a side finding written by `update_ctem_case` before
  #5723) is read with the evaluator, else the fallback reader, like a `system`
  signal (`scenario_reader`, `recorded_by_its_agent`); side findings are now
  recorded for the person the tool acts for. Repair version `5723` decides the
  held ones again at the next boot.
  These two calls read the OpenCRQ risk scenarios with the administrator's
  OpenCRQ connection; the pass at recording time does not (no user to read
  them for), and its decision says so.
- A signal in `case_opened` is never moved back: the case step owns it.
- Retention (#2581, #4282, `ctem-signals.md` section 6quater): a gate-discarded
  signal not seen for 30 days and a watchlist signal not seen for 90 days are
  deleted by the hourly retention pass; a later sighting records the signal again
  and this gate decides it as a first sighting. A parked (`to_validate`:
  `subject_unresolved`, `version_not_verified`) signal is never deleted, whatever
  its age and `ctem_signal_unmatched_days` (#4282: parked signals are the archive;
  no event is lost). A signal a person dismissed (`dismissed_by_user`) or in a
  case is never deleted.
- One gate only (#4282): nothing decides relevance before a signal is recorded.
  Every delivery that passes the source and integration exclusions becomes a
  signal or a sighting of one, and this gate places it.
- Sightings (#4282): an OpenCTI `update` of an object already recorded (same
  dedupe key) is a sighting of its signal (`seen_count`, `last_seen_at`, evidence
  merged), never a new row. A sighting that changes a field the gate reads
  (`GATE_EVIDENCE_KEYS`: CVSS, EPSS, KEV, CPE, software, fixed versions,
  `remediates`) is decided again in any gated state but a dismissal; any other
  sighting of a `to_validate` or `watchlist` signal is decided again as before
  (#1505, #2581). The check reads only the row already locked by the upsert: no
  network or LLM call on the record path.
- Family dedupe (#3162, #4282): a version range opened inside a bracket
  (`Windows Server 2019 10.0.17763.0 (<10.0.17763.9487)`) is cut at the bracket,
  so the family is `windows server 2019` and a CVE holds one signal per release
  family, not one per build. The signals split before the fix are merged by the
  one-off repair `repair_ctem_signals` kind `split_family_keys`
  (`family_key_repair.py`): dry run unless `dry_run` is false; evidence
  merged, `seen_count` summed, nothing in a case, in `case_opened` or dismissed
  merged away; one call reads every row in pages of 20,000 (keyset on the key)
  and looks each corrected key up in the whole table, so an existing family
  signal is merged into, never collided with.
- Commit ids and placeholder versions (#4367): `software_family` also drops a
  trailing hex commit id (7 to 40 hex characters with a digit and a letter),
  bare, as a range bound or in brackets (`linux 42f0d3d8aa (<c741433faa)`), and
  a placeholder version (`0`, `0.0`, `*`, `-`: `libexpat 0 (<=2.8.3)` is
  `libexpat`); a bare release integer stays (`windows 11`). The same
  `split_family_keys` repair merges the signals split before, a sibling whose
  evidence named no version giving its old key's family as its version, signals in a case or dismissed untouched.
- The device's own operating system (#4282, #6609, #6750, version rule 6750): a reference
  that says a system and no release (`Windows`, `macOS`, its CPE included,
  `inventory/systems.py`), or a release of one numbered by releases, is compared on
  the version each device reports, by the comparison every product uses
  (`version_verdict`, see `ctem-cases.md`). Below the fix of its line the hop is
  `version_verified` with basis `below_fix`; at or above it the device counts in
  `not_affected` of the totals. A version on a line no fix or range speaks of, or one
  whose missing number would decide (`Tahoe 26.7` against `26.7.2`, `22H2` against a
  build), is unknown: the hop
  stays unverified. A device on another build than the one a reference names does not run
  that release (#5792); the build is read from the range its source states.
- Fixes and ranges keep their product (#6609, #6750, `FlawVersions`): a reference is
  compared with the fixes and ranges of the product it names. A fix of another product of
  the CVE never counts, and for an operating system a fix that names no product counts
  only when it is a build or when that system is the signal's only product. The ranges are
  the Software related to the CVE by `has` (`read_cve_ranges`, name and version), else
  those `evidence.software_versions` lists whole. The decision keeps them
  (`reconcile.affected_ranges`, at most 300, else none). A sync that changes `os_version`
  alone rechecks the parked signals naming that OS (`version_recheck_products`).
- One-word references (#7110, version rule 7110, `longer_names`): OpenCTI may name a
  product by the last word of its name (`Workspace` for `OnlyOffice Workspace`). When
  another Software of the signal, a stated fix or an affected range gives such a longer
  name, a version is compared only on a label that carries it whole or adds no word to it
  (`Mozilla Firefox` and `Firefox` for `Mozilla Firefox`; asides, versions, architecture and
  distribution packages apart). Another label (`Zoom Workspace`) stays a name match, neither
  `version_verified` nor `version_not_affected`, and so does a profile product only that word
  names. With no longer name anywhere, the word alone still verifies (`Firefox`). An endpoint
  finding on the same CVE and asset (#5700) still verifies the hop. #7466 adds who
  makes the product.
- Another product of the same name (#7466, version rule 7466): a version is compared only on
  an installed row that may be the CVE's product. `product_identity.conflict(verdict=True)`
  compares what both sides say: the publisher, CPE and purl of the row with the vendor, CPE
  and purl of the Software related to the CVE by `has` (read with the ranges) or the signal's
  own CPE. A field one side lacks removes nothing. One Software that agrees keeps the
  verdict. The hop stays, `match: "name"`, neither `version_verified` nor
  `version_not_affected`, and the signal goes to `to_validate`.
  - Vendors are read as two sources write them (`Mozilla Corporation` and `mozilla`).
  - The name of a language package is whole: `validator` is not `Nu.Validator`,
    `relay-runtime` is not `Relay` of a known vendor, `node-forge` is `forge`.
  - A type word may end a longer name (`Balbooa Forms extension`).
  - Reads: `product_rows.identified_rows`, by product key
    (`ix_organization_asset_software_org_product`), only when an installed version gave a
    verdict. The covering index of the primary asset index is unchanged (#6303). OpenCTI is
    then asked, unless the fix read already did; an answer that never came closes nothing. A
    pass with no remote read keeps the decision taken with it. With no OpenCTI connected the
    signal's own CPE and the names decide.
  - Not caught: a package whose whole name is the product's (`cookie` on npm for a Perl
    `Cookie`) when OpenCTI gives a vendor and neither purl nor CPE. A registry names no vendor.
  - Upgrade: `recheck_lookup_failed` decides the `version_not_affected` discards of an older
    rule again, known exploited first, 25 per commit. One that loses its verdict goes to
    `to_validate`, never to a case by that loss. A signal already in a case is not moved: a
    case opened on such a match stays open until a person or its own checks close it.
- A longer product name (#7547, version rule 7547, `another_product`, `longer_products.py`): a
  label that carries the reference's product and goes on with other product words is another
  product (`Microsoft Edge Game Assist` for `Microsoft Edge`, `Visual Studio Code` for `Visual
  Studio`). It keeps the name match and gives no version verdict, neither below the fix nor not
  affected, unless a source names it whole (`NamedProducts`: the signal's software, a stated fix
  or range, the CVE's Software).
  - What is no other product: a version, an architecture, an edition, a channel, a language, a
    platform, `Server`, an aside that names no add-on, and what follows a dotted version
    (`ASP.NET Core 7.0.7 - Shared Framework`). No product is listed.
  - A word between two words of the product counts too (`Edge Game WebView2` for `Edge WebView2`),
    except after the first one when it opens the label: a vendor is followed by its company form or
    its suite (`Google LLC Google Chrome`, `Microsoft Office Word`).
  - A source naming a still longer product (`Visual Studio Code Extensions`) does not name this one.
  - An endpoint finding on the same CVE (#5700) still verifies the hop: its source read that version
    for that flaw on the device, whatever the label.
  - Beside a longer product no source names, a fixed product is not `version_not_affected`: the
    other may ship the same flaw under the same numbering. The signal goes to `to_validate`.
  - Not caught: `Desktop`, `Client`, `Agent` and the like name another product, so a source that
    writes the short name alone gets no verdict on them.
  - Upgrade: the `version_not_affected` discards are decided again, as for #7466. The held signals
    are not (`HELD_VERSION_RULE`): the rule only takes a verdict away.
- Every affected range of a product (#7491, version rule 7491, `_Judge`): a CVE often states one
  range per release branch (`< 6.2.9`, `>= 8.0.0, < 8.23.4`). An installed version is affected
  when any reference of the product covers it, and not affected only when every one excludes
  it. One it does not compare with, and none that covers it, leaves it unverified. The order
  of the references changes nothing, and the hop's `reference` is the one that decided.
  - `reach` and `judge_groups` read the same rule.
  - The same product (`same_products`): one `software_family`; a CPE and a name without its
    vendor are one when the CVE knows a single vendor for that name. The range of another
    product says nothing.
  - A Windows release is compared with the ranges and fixes of its own build when one is stated.
    So is a release line the product name holds: `PowerShell 7.7` says nothing of 7.6.11 when
    `PowerShell 7.6` is listed too.
  - A listed version another one goes on from (`7.6` beside `7.6.1`) and a pre-release CPE
    (`7.6:preview4`) name that build, never the whole 7.6 line.
  - A range written in the name (`acme >= 8.0.0, < 8.23.2`) is no part of the product.
  - The ranges of a joined package name (`mail-mcp-bridge`) are no short form of each other
    (`_short_forms`), so they are compared too.
  - Listed versions are looked up and each range is read once per installed version (#7318).
  - The case (`fix_resolution.with_range_fixes`): when a product has several ranges, the end of
    each joins the fix its source names, so 8.x is fixed in 8.23.4, never in 6.2.9. Such a case
    is titled on the CVE, not on one version. `case_product_fixes` completes the cases already
    open the same way, only on a product they hold a fix of. Operating systems keep their rules.
  - Upgrade: the discards and the held signals of an older rule are decided again at the pace
    of `recheck_lookup_failed`. A wrong discard can open a case, under the usual policy.
- Named device and bare OS family (#6610): a device the evidence names is not
  `family_only` when the CVE's product is only `mac_os`, `Windows` or `Linux`:
  the source names the device, so its primary asset sets the scope criticality
  (`version_verified` stays false) and it counts in `assets`. A CVE that names no
  device keeps the family rule (#2680). One exception: a named device that itself
  reports an OS version at or above the fix of its line, macOS named by its CPE
  included. The source and the inventory disagree there, so the hop stays
  `family_only`, carries `fixed_build` and sets no criticality. If only such hops
  would bring the signal in scope, it goes to `to_validate`
  (`version_not_verified`, `reason_params.kind` `fixed_build`), never to a case
  and never to `primary_asset_below_policy`.

## 2. Reconcile

1. **Keys**: the subject reference, the source external id and the assets,
   hostnames, URLs and IPs the evidence names are reduced to stable keys:
   a URL to its host, lower case, no port, no trailing dot; a cloud id or an
   external id lower-cased.
2. **Resolution** to the organization profile: assets (`assets_exposure`,
   including the rows imported from OpenAEV and OpenCRQ, by name or external
   id), asset groups, primary assets (by name or a source's `external_id`, #5263), and the
   tech stack for software (a product name, or the product part of a CPE),
   which adds the assets that run that product.
   **Named assets** (#2701): when the evidence's asset keys (`assets`,
   `asset`, `hostnames`, `hosts` (read as `hostnames`, #5525), `urls`, `ips`) name an asset (by name, external id
   or hostname), an asset group or a primary asset, those are the whole
   reach. The software still labels the case and version-checks the named
   assets, but adds no asset, shipped repository or primary asset of its
   own; `reconcile.scope` reads `evidence_assets` and the loop trace's
   supporting list follows the same named assets. Without asset evidence
   the product expansion is unchanged (`reconcile.scope` is `null`).
   **Threat subjects** (#1720, a campaign, an intrusion set, a malware): the
   software they reach is read from the evidence lists `targets`, `uses`,
   `targeted_software`, `targeted_products`, from `relationships`
   (`{relationship_type, target}` of type `targets`, `uses` or `has`) and
   from the scorer's `matched_fields` (`software (Microsoft 365, GitHub)`; the former `tech_stack (...)` form is still read),
   then matched to the organization's software like any software reference.
   `reconcile.software_refs` lists every reference tried; an unresolved
   subject carries `reason_params` `{keys, software}`, the counts tried.
   **CVE subjects without software** (#2171): a signal that names CVEs
   (subject, label or evidence `cve` / `cves`) and resolves to nothing
   without them has its CVEs looked up in OpenCTI with the recorder's own
   access (a `system` signal: the OpenCRQ sync owner's): the Software each
   is related to by `has` (name and CPE) joins the software references
   (`reconcile.cve_software`). `reconcile.cve_lookup` says how the read went
   (`read`, `no reader`, `no OpenCTI access`, `OpenCTI did not answer`;
   since #2542 never `null`: `not needed` when the evidence resolved the
   subject, `not applicable` when the signal names no CVE, `not read` when
   needed but not taken by that pass). A relationship signal (`stix_type`
   `relationship:*`) whose evidence names its own software (`software`,
   `products`, `cpe`) never takes this read (#6301): a `has` relationship
   speaks for the product it starts from alone, so it is decided on that
   product (un-inventoried: unresolved, no case member) and `cve_lookup` is
   `not applicable`; the CVE's other software is other relationships' work.
   **Vulnerabilities no CVE names** (#7333, `catalogue_vulnerabilities.py`): an OpenCTI
   vulnerability whose subject is an EUVD id, an advisory id or a common name is
   read by its OpenCTI id (the source external id, else `evidence.stix_id`, or the
   `target_ref` of a relationship naming no software). The CVE ids among its
   aliases join `evidence.cves`, so the signal is decided, cased and searched as
   that CVE; the Software of the object joins that of the CVE.
   `reconcile.vulnerability_lookup` says how the read went, with the CVE read's
   values. With no CVE and no product known, it is watched `no_product_named`,
   also when OpenCTI is not connected (decided again once it is); a read that
   did not answer, or that no account could take (#7323), decides nothing. When a
   signal of the same recorder already follows that CVE, it is discarded
   `same_vulnerability`. No catalogue is known by name.
   The case recompute, which holds signal row
   locks (#1953), decides without this read; the bulk re-decide passes
   (`evaluate_open`, `recheck_parked`, `recheck_held`, `triage`) take it up
   front with `prepare_cve_reads`, before any row is written, and decide with
   `remote_reads=False` from the session cache. `record_ctem_signal` names the
   evidence keys the gate reads and answers a `hint` when the gate left the
   signal `subject_unresolved`; a side finding answers the same text as `next`
   (`unresolved_subject.next_step`, #7535). Evidence naming no asset nor primary
   asset, a CVE or not: which keys to fill to have the same signal decided again.
   Names given and none matched: those names, called missing only when the
   decision lists them in `reconcile.unmatched_assets`.
   **Threat subjects read from OpenCTI** (#2523): the OpenCTI listener records a
   threat (`intrusion-set`, `threat-actor`, `threat-actor-group`, `campaign`,
   `malware`) from the event payload alone, so its evidence holds none of the
   lists above. A threat that resolves to nothing on its evidence has its
   OpenCTI id (the source external id, else `evidence.stix_id`) read with the
   recorder's own access, as the CVE read: the Software it `targets` or `uses`
   (the threat as source) and the Software that `has` each Vulnerability it
   targets (at most 50) join the software references
   (`reconcile.threat_software`, name and CPE, at most 200).
   `reconcile.threat_lookup` says how the read went, with the CVE read's values
   (`not applicable` for a signal that is no OpenCTI threat). The read is bounded (200 relations, 15 s), cached
   per session, reader and threat id, never raises, and follows the CVE read's
   paths: the record-time gate reads inside its savepoint without releasing the
   connection, the bulk passes (the hourly `recheck_new` included) take it up
   front in `prepare_cve_reads` with the connection released (#2516). The loop
   trace's Reconcile step lists `software_refs` as "Software tried" when the
   decision is `subject_unresolved`.
   **The fixed version read from OpenCTI** (#2829): the OpenCTI listener writes
   no `fixed_version`, and a software reference that names no version
   (`Firefox`, `7-Zip`) is verified only against the CVE's fix (#2747). A
   `new_vulnerability` signal whose evidence names no fix and that reached
   inventory software with no running version proven has its CVEs read in
   OpenCTI with the recorder's own access, on the same paths, bounds and cache
   as the CVE read: the versions of the Software that `remediates` each
   vulnerability (one per release branch, the #2777 per-branch semantics),
   else the version a Course of Action names as a plain upgrade. They feed
   `reach(..., fixed_version=...)`. The decision records
   `reconcile.fixed_versions`, `reconcile.fixed_version_source` (`evidence`,
   `opencti_remediates`, `course_of_action`, `none`) and `reconcile.fix_lookup`
   (`null` when not needed). A fix the decision needs that no cache holds, on a
   pass that takes no remote read, is `not read` (#6609): the decision is
   incomplete, so a re-sighting keeps the verdict taken with the fix, and a
   sighting that changed a gate field makes the signal due for a decision with
   its reads. With no fix known anywhere the signal stays
   `version_not_verified` as before; a fix read that failed marks the held
   decision `incomplete` and `recheck_lookup_failed` retries it, and a
   `version_not_verified` decision with no `fixed_version_source` (taken by a
   build before #2829) is decided once more by that pass, so held signals need
   no purge. A reference naming exact versions only (an old affected-version
   CPE such as `google chrome 6.0.425.0`) that no installed version matches
   also falls back to the fix (#3044): below it the hop is verified, at or
   above it not; a range reference never does. Every `version_not_verified`
   decision records `version_rule` (`scope_gate.VERSION_RULE`); the retry
   pass decides once more any one recorded under an older rule, so a change to
   the version check reaches the held backlog, 500 per pass, oldest first
   (`HELD_VERSION_RULE`: a rule that can only keep a discard open, as 7269, leaves
   the held ones alone; 7491 can verify one, so it decides them again). So are the
   signals an older rule discarded `version_not_affected` (#6750), except the ones a
   person or a rollback settled:
   they are taken before the held ones, the known exploited CVEs first (#7269), and
   one chunk of each run stays for the held ones.
   **A version proven outside the CVE closes it** (#5238): when every asset an
   unproven reach names runs the product only at versions that compare with
   the fix (each on its branch) or the reference's range and are all outside
   it, every hop carries `version_not_affected` and the signal is `discarded`
   with `version_not_affected` (`reason_params.assets`, `reconcile.
   version_not_affected`). One asset with no version read, a version that
   does not compare, or no fix and no range keeps `version_not_verified`.
   **Which devices are compared** (#7269): every device of the inventory that runs
   a product of the CVE, linked to a primary asset or not. The link index holds the
   linked ones only, so when they are all fixed the store reads the others before the
   discard (`with_every_device`, `ctem/assets/device_versions.py`): their installed
   rows, the products their records declare and the system they report, grouped by
   what they run, once per pass and set of products. `reconcile.inventory_devices`
   says how many were compared and names the ones that prevent the discard:
   - a device the signal names that the inventory does not hold
     (`not_in_inventory`; a device id or a serial finds it too), or, with no device
     named, a stated running version below the fix (`stated_version`):
     `version_not_verified`. A device the inventory identifies is judged on its
     installed rows alone, whatever older version the evidence states;
   - a device below the fix (`below_fix`), of any product of the CVE it runs: the
     signal is decided as if it named that device, so its primary asset, criticality
     and exclusions give the outcome (no primary asset: the watchlist);
   - a device whose version is not read or does not compare (`version_not_read`):
     `version_not_verified`;
   - a read that failed or was cut (`unread`): `version_not_verified`, never a discard.
   The proof holds for the inventory read at decision time only, so such a
   discard stays eligible: a re-sighting (`re_decided_on_sighting`) and the
   parked recheck after a profile change (`recheck_parked`) decide it again,
   and an asset now below the fix reaches the normal gate.
   **An inferred version is never proven** (#4876): a `new_vulnerability`
   signal whose evidence carries `version_basis: inferred` (or `unverified`,
   `deduced`, `assumed`), or `version_verified: false`, goes `to_validate`
   with `version_not_verified` and `reconcile.version_basis: inferred` unless
   a reached hop is `version_verified` (a versioned installed row) or a
   proving verdict holds, even when the evidence names the host: a named host
   proves the host, not the version, so KEV never opens a case on it. Free
   text such as a title saying "version inferred" is never read. The signal
   tool documents the field. The vulnerability policy backfill
   (`scope_gate_backfill`, repair version `4876`) closes at the next boot
   an open `new`, `analyzing` or `waiting_decision` case whose every signal
   leaves on that recorded inference (a gate held by a person gets the close
   proposed instead), cancelling its pending decision.
   **What counts as a version** (#6622, `states_version`, `has_version_fact`):
   a running or installed version holds a digit and does not open by saying it
   is unknown, so `unknown`, `not read` or `N/A` states nothing.
   `version_basis` alone says the version was read only for `read`,
   `verified`, `confirmed`, `observed`, `measured`, `exact`, `range`,
   `below_fix` and `release_named` (`READ_VERSION_BASES`; case, `_` and `-`
   ignored); any other value counts as not read. A basis that says `unknown`
   or `not read` is believed over the version beside it. The rule is the same
   whatever the intake tool, and signals already decided are not moved.
   **An agent's row with no version is a candidate** (#5986): a
   `new_vulnerability` signal recorded through the signal tool
   (`recorded_via: tool`) whose evidence names a host but states no version
   fact (no `running_version`, `installed_version`, `fixes[].running_versions`
   or read `version_basis`; a `fixed_version` alone says what fixes, not what
   runs) goes `to_validate` with `version_not_verified` and
   `reconcile.version_basis: none` unless a reached hop is `version_verified`
   or a proving verdict holds: KEV never sets `proven` on it. A listener or API
   row (a scanner, an EDR) keeps today's path. A vulnerability case
   (`new_vulnerability`) whose criticality comes from an `inferred` primary
   asset link with nothing proven is capped at P2
   (`severity_capped_by: inferred_basis_unproven`); exposure paths keep the
   table and the #4243 cap. The boot repair (version
   `5986`) closes the open cases built only from such signals, as for #4876.
   **A read that did not answer is retried** (#2542): an unresolved decision
   whose `cve_lookup` or `threat_lookup` is not `read`, `not needed`,
   `not applicable` or `not connected` is not a decision (#6237): the signal stays (or goes back
   to) `new` with a pending record (`incomplete: true`, `waiting_for: opencti`,
   `lookup_attempts`, `retry_at`) and the new-signal recheck reads it again on a
   capped backoff (`lookup_backoff`: 5, 10, 20, 40, 80 min, then 80 min,
   `LOOKUP_BACKOFF_STEPS`) until a read answers. Retries never stop: there is no
   attempt cap and no `exhausted` state, and one counted attempt per backoff
   window whatever the sighting rate (a re-sighting decided on cached reads,
   `remote_reads=False`, never undoes a verdict taken with its reads and never
   counts). The Signals page shows the row as New and says once, at the top,
   that OpenCTI is not answering and how many signals wait for it.
   **Every module is optional** (#7323). `module_account.module_connected`
   answers whether a module is connected, and gives an OpenCTI read three
   outcomes. Not connected: the lookup is `not connected`, which settles it, so
   the signal is decided on its evidence, the inventory and the modules present,
   with no wait, notice or health finding; once OpenCTI is connected,
   `recheck_lookup_failed` and `recheck_parked` decide those signals again at
   their own pace. Connected with nobody able to read it (`no reader`,
   `no OpenCTI access`): the signal waits on the same backoff, and the Signals
   page, the row and the `xtm_one.ctem_reader_missing` check say that no account
   can read OpenCTI, never that it is down. Connected and not answering: the
   wait above.
   **Who reads OpenCTI for a `system` signal** (`opencti_reader.system_reader`):
   the run-as user of the source that recorded it, then the identities of
   `organization.pirs.read_identities` (run-as users of the OpenCTI sources, on
   or off, administrators, the integration's owner), then the owner of the
   OpenCRQ asset sync. The first one OpenCTI accepts reads; a refused one gives
   way to the next. OpenCRQ is always read as its own reader
   (`default_scenario_reader`). A PIR desk
   hunt is complete without its threat read (its case opens on the threat id,
   reach unproven by design). A failed read is never cached
   as an answer (`_session_cached` keeps only `read` answers), so one miss does
   not decide the other signals of the same threat or CVE list for good. Within
   one bulk prefetch (`prepare_cve_reads`) a failure is met once per key: the
   rows sharing that threat id or CVE list reuse it instead of paying one
   OpenCTI timeout each, and the next prefetch reads the key again. The
   prefetch of `_decide_again` stops 5 s before the pass deadline
   (`DECIDE_RESERVE_SECONDS`, always reading the first row) and only the rows it
   read are decided, the rest counted `deferred`, so a slow OpenCTI never leaves
   a pass that decided nothing (#3044). Each OpenCTI and OpenCRQ read of the
   prefetch is also bounded by the time left before that deadline
   (`cve_software.read_deadline` / `read_timeout`): a read past it is not
   taken and counts as failed, so the reads of one row never carry the pass past
   its budget into the hard cut. #4409: the prefetch also reads that deadline
   between the read steps of a row and after each row; a row it cut mid-read is
   not prepared. The rows prepared are decided even when the prefetch ran into
   the pass deadline (`DECIDE_FLOOR_SECONDS`, at most twice that past it, inside
   the pass's own stop), the OpenCRQ scenario read of that step bounded by the
   same decision bound (on the pass deadline it would get no time once the
   prefetch ran past it, and every prepared row would be deferred), and
   `recheck_new` moves the recheck clock of the rows it reached but left `new`,
   so the next pass reaches the rows behind them instead
   of reading the same oldest rows again. #4409 reopen: inside the prefetch,
   `resolve_off_loop` (the CPU-bound resolve in a worker thread) waits no longer
   than the read deadline either and raises `ReadDeadlinePassedError`, so the row is
   not prepared (the resolves around the bounded reads had carried a 15 s
   prefetch to 22-23 s); the decision step (`remote=False`) looks the session
   cache up before any resolve, so a row with nothing read costs no resolve; and
   `recheck_new` commits its decisions every `DECIDE_CHECKPOINT_ROWS` (10) rows
   and counts them in the pass progress, so a pass stopped at its own limit
   keeps and reports what it decided instead of rolling the batch back.
   #4972: `recheck_new` and `count_new_backlog` select and order on the
   recheck clock, `coalesce(gate_attempted_at, updated_at)`
   (`recheck_clock`), moved only by a decision attempt (`mark_gate_attempt`):
   a re-sighting moves `updated_at`, so a signal seen again more often than
   the grace never aged into the recheck and stayed `new` while it was seen.
   #6207: a row the new-signal recheck rotates counts its rotations on its
   pending decision (`rotate_new`: `recheck_attempts`, `recheck_rotated_at`).
   A row recorded `RECHECK_NEW_MAX_AGE` (2 h) past the grace takes, on a high
   backlog, one of the `RECHECK_NEW_AGED_ROWS` (5) first places of each batch,
   oldest by record time first (`_aged_new_rows`). #6237: it is still decided
   with its reads, never on what the session holds, and a read it needed and
   missed keeps it `new` waiting for OpenCTI. The CVE software and
   scores the bulk read left unanswered are read for the whole batch on one
   client, `BULK_READ_CONCURRENCY` at a time (`_prefetch_row_cves`, phases
   `row_cves_read`, `row_cves_seeded`), before the one-by-one loop, which then
   reads the cache.
   #4409 second reopen: on a production profile one row's decision took seconds
   (the resolve ran up to four times per row, and the threads a deadline cut kept
   the executor busy), so no pass reached its tenth row. Now `resolve_off_loop`
   shares one resolve per profile, link index and facts (`_resolve_task`, an LRU
   of `RESOLVE_MEMO_SIZE` tasks): the prefetch's resolve serves the decision step,
   a resolve cut by the deadline finishes for the next caller instead of running
   again, and `gate.decide` takes the `resolution` the store already has. The
   checkpoint also fires after any row decided once `DECIDE_CHECKPOINT_SECONDS`
   (1 s) passed since the last commit. `drain_new` sizes its batch by the last
   pass of the process (`_adaptive_batch`): one that left rows undecided makes
   the next select twice what it decided, at least `DECIDE_CHECKPOINT_ROWS`, the
   whole batch again once a pass decides all it selected.
   #4409 third reopen: the decision step still took ~10 s a row with a warm
   cache, because the resolve memo was keyed on the whole facts and the
   decision's facts carry the scores and lookup notes read after the
   prefetch's resolve: every decision ran a cold resolve. The memo is now keyed
   on `resolve_facts(facts)`, the facts with the fields `gate.resolve` never
   reads reset (`_RESOLVE_IGNORED_FACTS`), and the prefetch starts the resolve
   of the facts it read (a fixed version included) inside its own bound.
   #6299: the key holds a digest of those facts (`_facts_digest`), never their
   text, which spells out up to `EVIDENCE_INVENTORY_ROWS_MAX` inventory records
   per signal. The records are the entries the profile's list shares
   (`shared_asset_entry`), one object however many signals name it. The
   outcome's `phases` also carry `rows_prepared` (the rows the decision step
   got) and the slowest row's seconds, `slowest_row` and
   `slowest_row_<step>` by step of `evaluate` (`reads`, `related`, `resolve`,
   `decide`, `inventory`, `join`: the open-case joins of a held signal or PIR
   desk hits).
   #6221: the slowest row alone did not say where a slow pass went (40-76 rows
   in a ~40 s prefetch while the bulk reads took ~4 s). The phases now also
   carry the sums: `prepare_<step>` for the sequential prepare loop
   (`inventory_records`, `cve_software`, `threat_software`, `cve_fixes`,
   `cve_scores`, `resolve`) with `prepare_rows` the rows it reached, and
   `decide_<step>` for every decided row by step of `evaluate`. Measurement
   only: no read, bound or decision changes.
   #6359: the batch's related-signals read (`prepare_related`) runs before any
   row is decided, as the phase `related_read`, never lazily inside the first
   row's decision (where a per-row cut cannot end a running statement: one
   ranked query held the connection 17-21 s and no row was decided). It reads
   `RELATED_READ_CHUNK` subjects a statement, one `ORDER BY id LIMIT` per
   subject on `ix_ctem_signals_org_subject_id`, each statement in a savepoint
   under a server `statement_timeout` ending at `related_read_until` (half the
   decision window, at most `RELATED_READ_SECONDS`). With a deadline, a row
   whose subject was not read in time is `deferred` (never failed, no attempt);
   a read that failed for another reason leaves its rows to their own read.
   The signals each row sees, and the decision rules, are unchanged.
   #7007: on a device the limit never cuts before the match. The one descent
   reads the device's signals and sorts first those whose stored text may name
   the finding of a row (`_may_be_same_finding`: `named_cves` for a CVE, a
   pattern on the evidence for the rest), and the exact rule runs on them. The
   per-row read runs the same statement under the same time bound, reads on
   when a page is full of look-alikes, and raises
   `RelatedReadUnfinishedError` (the row waits) rather than decide on a part.
   #7021: on demand, that row alone is left as it was (state, decision, and the
   ports `evaluate` had just written on it) and the rest of the page is decided.
   `evaluate_open` and `triage_page` answer `undecided` (count), `undecided_ids`
   and `undecided_note`; such a row is in no `evaluated` or `matched`, and
   `next_cursor` moves past it, so a caller that loops always ends and evaluates
   the named ids again. `preview` counts a case with such a signal under
   `undecided` (`undecided_case_ids`), never `would_close` or `stay`. One signal
   (`POST /ctem-signals/{id}/evaluate`) answers 503, and `evaluate_ctem_signals`
   "Not evaluated", with nothing changed. The OpenAEV relabel puts the old label
   back (`undecided`), so a later run still finds the signal.
   The cost follows the signals of that device: 0.6 s for 20,000 of them with
   5 KB of evidence each on a test database.
   #4409 sixth reopen: with the bulk read answering in about a second, the
   prefetch still held its whole window on one row: a CVE that OpenCTI relates
   to hundreds of Software names made each `gate.resolve` scan every pair of
   references (`tail_refs`, `generic_refs`), every profile software row against
   every reference and every repository asset against every reference, seconds
   per resolve, and the prefetch resolves a row up to three times. Those scans
   now read only the references sharing a word with the row
   (`ProductIndex.sharing`) or the repository token, with the same answers.
   #7318: a CVE can list thousands of versions of one product. `ProductIndex.matching`
   finds the inventory labels a version names by their words and their name without
   version, so it does not compare each version with every label sharing the first word,
   and the platform of a version is read once per OS family, not once per device.
   `recheck_lookup_failed` decides its rows
   `LOOKUP_RETRY_CHUNK` (25) at a time and commits each chunk before the next,
   starting none past the deadline less the reserve: a decided row leaves the
   selection by its backoff, so a pass under a slow OpenCTI keeps what it decided
   and the next pass takes other rows (#4293). Since the #4293 reopen the OpenCRQ
   risk scenarios, the profile and the link index are read once per session (not
   once per chunk), the scenarios bounded by the pass deadline (a read it cuts
   defers its rows: `OpenCRQ not read: the read timed out`), the OpenCRQ score read
   resolves its tenant inside its timeout, and the pass stops itself
   `LOOKUP_RETRY_STOP_SECONDS` (5 s) past its budget, inside the grace: its run is
   kept `partial`, the rows committed counted and the rest `deferred`, never
   cancelled at the hard limit. #5949: one row's decision is cut past
   `LOOKUP_RETRY_ROW_SECONDS` (4 s) or the decision bound, its savepoint rolled
   back, and the row is rotated with its attempt counted (`mark_lookup_cut`:
   `lookup_attempts` + 1, `lookup_cut_at`, spacing it on the capped backoff,
   never given up), like the rows
   the prefetch stopped at: one slow head row no longer holds the selection run
   after run (0 decided, 500 deferred, `ctem_pass_stalled`), and the rows behind
   it are decided in the same run. A bulk CVE read that answered nothing says
   why in the phases (`bulk_unanswered_no_access`, `_no_reader`, `_failed`,
   and #6221 `_not_read_deadline` when it never reached OpenCTI). #6221: the
   bulk read has its own budget (`bulk_read_cap` of its lane, or its share of a
   longer window), never only what is left of the pass; a read stopped before
   it reached OpenCTI counts `bulk_not_read_deadline`, apart from
   `bulk_timeouts` (OpenCTI did not answer in time). A full relations page is
   read on by cursor (`BULK_PAGE_RELATIONS` a page, up to
   `BULK_PAGED_RELATIONS_MAX`) before any per CVE re-read, and an answered CVE
   serves every later bulk read of the process for `CVE_CACHE_SECONDS`
   (`bulk_cves_cached`), so one OpenCTI read serves every signal of that CVE.
   On its own background pass (`lookup
   retry`, after `new-signal recheck`, its own budget, #3044),
   `recheck_lookup_failed` decides again, 500 per call, the
   `to_validate` / `subject_unresolved` rows flagged incomplete (or, written by
   a build before #2542, carrying a failed lookup, such as the #2523 window),
   once their backoff ran out (5 min after the first decision, doubling to 80
   min), reads prefetched by `prepare_cve_reads` with no row lock held and each
   row in its own savepoint. After the cap the failed state stays visible and a
   manual Recheck still decides it again.
   **Shipped products** (`shipped_products`, what the organization ships,
   apart from the tech stack it runs): a software reference or a CPE of the
   evidence (`software`, `cpe`; the OpenCTI vulnerability listener copies
   the vulnerability's CPEs into `cpe`) matches a row by CPE first (the
   vendor and product of the row's CPE, any version), else by product and
   vendor (a CPE naming them, or the product name). A CPE match wins over a
   product match. The matched rows' repositories (`owner/name`) resolve the
   subject (`reconcile.repositories`, `reconcile.shipped_products` with
   `by: cpe | product`), and the profile asset of the same name (a
   repository the GitHub or GitLab import wrote) gives its criticality. The
   case key stays `patch:vulnerability/<cve>`, so the CVE from OpenCTI and
   the GitHub repository advisory of the same CVE share one case. No match
   leaves the subject `subject_unresolved` as before.
3. **Lenses**: the organization's other signals about the same finding are
   counted with this one, any recorder the reading rule allows (#933). A
   signal a person dismissed never counts.
   On a subject that is the finding itself (a CVE, a threat, an account, a
   package), that is every signal of the same kind and reference, any path.
   #7007: a device (`subject_kind` `asset`) carries many findings at once, so
   its signals are compared on what they name (`services/ctem/scoping/same_finding.py`):
   - a signal that names a CVE (or an advisory, with no CVE) is related by a
     shared one and by nothing else: two CVEs of one product are two
     findings, and a flaw named on one side only is another finding. A CVE a
     coverage gap cites is context (#4815) and relates nothing;
   - with no flaw on either side, whatever the trigger path: the same finding
     id in one source (`exposure_findings.finding_key`, #6859), then the same
     port (the protocols compared when both are stated), then the same
     service. Two different checks of one source are two findings, even on
     one port. `new_port` or `port` is the finding; `ports` beside it lists
     what else the host answers on;
   - the same product, on the same trigger path only;
   - a signal that names none of these is related to nothing.

   The source's own object id (`source_external_id`) is not a finding id
   here: on a device signal it is often the id of the device.
   The same list gives the lenses, the proofs, the contradictions and the
   tests that skip the flaw checks. The device's other signals are kept in the
   record as `inputs.context_signals` and weigh nothing. A stored decision
   keeps what it counted until the signal is next decided.
   Confidence: `high` when a test proved it (path `proven_exploitable` or
   `mitigation_regression`, a verdict `exposed`, `exploitable` or `proven`,
   or a KEV flag) or three lenses saw it; `medium` for two lenses; `low` for
   one.
4. **Outcome**:
   - `discarded`: a verdict `not_exposed`, `not_affected`, `false_positive`
     or `fixed` on this signal or another about the same finding, or a policy
     exclusion (product, asset group or tag);
   - `to_validate`: nothing in the profile resolves the subject ("new, to
     validate");
   - else confirmed, and the scope gate decides.

## 3. Scope gate

The scope criticality is the highest of:

- the resolved assets' criticality (OpenAEV scale, `very_high` read as
  `critical`);
- the primary assets they run (a primary asset's `asset_names` holds the asset or
  its group) or that the subject names;
- the OpenCRQ risk scenarios that hold the asset (through
  `listDerivedSupportingAssets`, joined on the OpenCRQ asset id or name).
  A scenario weighs `critical` when its annual loss exposure is at least its
  tolerance, `high` from half of it, `medium` from a tenth, `low` below;
  `high` when OpenCRQ gives no figure.

Then, in order, each check stops at the first that fails, with its reason:

| Check | Outcome when it fails |
|---|---|
| The accepted risks in force cover everything the signal names, on every device, and weighed its facts ([ctem-accepted-risks.md](ctem-accepted-risks.md)) | watchlist, owner and end date named |
| CVE-bearing signal: `kev_always_in` and a KEV flag pass; else `cvss_min`, `epss_min`, each score read from the evidence, then the vulnerability in OpenCTI, then the recorder's OpenCRQ CVE knowledge base for a score OpenCTI lacks (#2966: the check records its `source`, `reconcile.score_lookup_opencrq` how that read went); once OpenCTI and OpenCRQ have each answered or are not connected (`modules_settled`), a score neither holds is asked of the integration an administrator turned `Use for signal scoring` on for, and of nothing else (#7563, `assets/score_enrichment.py`: the source is its provider key, `reconcile.score_lookup_enrichment`); a missing CVSS is weighed on the source's severity against the CVSS band of the minimum (source `severity`); a criterion no configured source can answer (`no_score_source`, one rule over `SCORE_SOURCES`) is not evaluated (`evaluated: false`) and holds nothing; a score a configured source was read for and does not hold, or no criterion read at all, follows `missing_score`. A public EPSS or KEV a decision taken before #7563 was weighed on is kept with its date (source `public`, `read_at`, `kept_public_scores`), never read again | watchlist, the score and minimum named |
| #4125, `code_flaw` and `new_vulnerability` only, skipped when a test proved the exposure: `dev_dependency` (a `development`, `dev` or `test` dependency scope, read from `evidence.scope`) passes only when KEV (`kev_always_in`) or critical | watchlist, reason `dev_dependency` |
| #4125, same paths: `vulnerability_severity_min`, the flaw's severity (the source's word, `moderate` read as `medium`, else the CVSS v3 band) at or above the floor; KEV or an EPSS at or above `epss_min` lifts it; a severity read nowhere is not held (the check notes "no severity read") | watchlist, reason `below_severity_floor`, the severity and floor named |
| `internet_exposure_required`: an internet-facing asset, or the outside lens | watchlist |
| `require_risk_scenario`: a risk scenario holds the subject | watchlist, or "OpenCRQ not read" with why |
| `criticality` (#7389, `scoping/criticality_rule.py`): the asset's own level and the one of its primary assets, each against its minimum, combined as the policy says | watchlist, `below_scope_threshold` or `criticality_unknown`, both levels and both minimums named |

All pass: outcome `case`, state `confirmed`, with a severity.

**The criticality rule (#7389).** One pure module, `scoping/criticality_rule.py`, read by the gate and by the policy
layer of the funnel (`reporting/funnel.py`): never a second copy.

- Own level: the one typed or declared on the asset, else the highest its asset groups give. A level derived from its
  primary assets (#7321) is never an own level: it counts on the primary side.
- Primary level: the highest among the primary assets that asset supports.
- `criticality_combination`: `either` (default), one side at its minimum; `asset_first`, a known own level decides
  alone, up and down, and the primary side decides only when it is unknown; `both`, one same asset meets the two.
- `min_primary_asset_criticality` empty: the primary side is held to `scope_min_criticality`; under `both` it is not
  checked.
- No primary asset in the organization: `scope_min_criticality` on the own level alone, whatever the combination.
- Several assets: one that passes is enough. An owned domain or a risk scenario is held to `scope_min_criticality` and
  passes by itself.
- The severity weighs the level that let the signal in. The check records `asset`, `asset_minimum`, `primary_asset`,
  `primary_asset_minimum`, `primary_assets_configured`, `combination` and `decided_by` (`asset`, `primary_asset`,
  `both` or `context`).

`primary_asset_below_policy` is the reason of the rule this one replaced: no decision writes it any more, and the
signals that hold it are decided again.

#3164: the store (`scope_gate_store`) runs the pure, CPU-bound `gate.resolve` (through `resolve_off_loop`, for the CVE software, threat software and fixed-version checks) and `gate.decide` in a worker thread, never on the web event loop: on a large profile and inventory one resolve held the loop 2.5 s while the signal inbox pass recorded signals, and every concurrent read (cases list, case detail, posture) stalled with it.

### 3.1 Primary assets reached through the inventory (#1591, S3)

`services/ctem/assets/primary_assets.py` reads, once per organization and decision pass, the inventory assets that reach a primary asset through `organization_primary_asset_links` (sources `manual`, `opencrq`, `rule`; a removed link reaches nothing): directly, or as a member of a linked asset group. For each it keeps what the asset runs: its own software list, its OS family (Intune, Defender) and the installed software endpoint sources report (`organization_asset_software`). A signal's software (names, CPEs, matched tech stack products) or subject key reaching such an asset adds the primary asset to `primary_assets` with its chain (`scope.sources[].chain`: software, asset, through, through_kind, source, roles) and to `reconcile.primary_assets`; `reconcile.inventory_links_read` says the index was read. The legacy name list (`asset_names`) is still read for one release.

#6614: a link sits on one record of a merged asset, and the asset answers to the name, external id and hostname of
every record of it: a renamed device whose link is on the record of its old name is reached by its new one, and the
reverse. A hop cites the merged asset's current name (`asset`, and `through` for a direct link). The OS build is that
of the most recently seen record that reports one, and the OS family is read from the other records when the linked
one has none; products and links stay those of the linked record. `load_index` reads this with three more statements
at most, one array parameter each (a fourth when it is narrowed to one primary asset).

A name several merged assets hold is ambiguous and lends no link by itself (`PrimaryAssetIndex.named`, the rule of the
host join, `ambiguous_names.settle_ambiguous`): it names the asset another key of the signal names with certainty (an
external id, device id, serial, MAC address or a name of its own), or all of its holders when each of them reaches a
primary asset. Otherwise, when the primary asset left out would have passed the policy, the decision is `to_validate`
with `reason_code` `asset_name_shared` (`reason_params`: `name`, `assets`) and `reconcile.shared_asset_names` lists
the names. `recheck_held` decides these signals again with the ones held by `primary_asset_below_policy`: after a sync
that changed links or software, never because of a deployment.

#2832: a scope with no primary asset criticality on a signal whose asset an OpenCRQ link should reach is a link-placement gap, not a gate defect: the gate reads the primary asset's criticality as soon as a link reaches the asset (a placed `opencrq` link on a device gives a `surface_drift` signal on it the primary asset's criticality). The OpenCRQ link sync (`organization_context_opencrq_links`, see `dev-docs/asset-model.md`) places a supporting asset by its OpenCRQ id on any record, its name, derived name, identity hostname / FQDN keys and the hostname / FQDN / URL its OpenCRQ detail names, and reports each unplaced one with its id, reason and the keys tried (`links.unplaced`). Once a sync writes links, `recheck_held` decides again the signals held by `primary_asset_below_policy`: no purge is needed. A name-only threat hop (#2780) still sets no criticality.

#2711: a software reference that is one joined package name (`mail-mcp-bridge 1.3.0`, `xcode_mcp_server`) names an inventory label only by its full name; a long title (more than `LONG_TITLE_WORDS` = 3 name words, versions left out) by its full name, its words after the vendor, or a run of two words or more at its start (vendor and product), the label compared with its version kept (`Windows Server 2022` does not open `Windows Server 2019 Standard Edition`) and a bare family or generic label (`Microsoft Windows`, `Client`) by the full name alone (#2628, #2685); never by one of its words (`Mail`, `mcp`, `analytics`), in the device and the repository branches alike, so such a word match is never `version_verified` either (`reference_names` in `primary_assets.py`). A `reach` hop's `software` is the inventory label the asset runs; the software reference that named it is in `reference`.

#2711 (reopened after the 28 Nov 2026 reset retest): a reference's version range (`hermes-agent >= 0.21.6, < 0.23.2`) is not part of its name, so the package is still compared by its full name; an inventory label that is one joined package name (`hermes-estree`, `@apollo/server-gateway-interface`) is never reduced to one of its words in the reverse direction either (`label_names`), a distribution package of the product itself (`openssl-libs`, `python3-requests`) excepted, and only for the product part it packages (`requests` names `python3-requests`, `Python` never names `python-dateutil`). A hop is `version_verified` only when an installed row of the label reports a version that is the one the reference names or inside its range (`version_in_reference`): `FFmpeg 8.0` verifies 8.0 and 8.0.2, never 9.0; a label that names the release itself (`Microsoft SharePoint Server 2019`) keeps the former rule.

#2747: a reference that names no version (`Firefox`, `VirtualBox`, `Orion`, the usual shape of the software OpenCTI links to a CVE) is no longer verified by any versioned row. It is compared with the CVE's fixed version the signal evidence carries (`fixed_version`, else `case_fix.fixed_version`, read by `evidence_fixed_version` in `scope_gate.py` and passed to `reach`): an installed version below the fix verifies the hop, one at or above it does not. With no fixed version, nothing is compared and the hop is not `version_verified`, so a name-only reach goes `to_validate` with `version_not_verified` and KEV does not make it proven (#2685): a KEV CVE no longer opens a P1 case on a version nobody placed.

#2685: a bare generic product word (`GENERIC_PRODUCT_WORDS`: `client`, `agent`, `server`, `updater`...) as a CVE software reference names only an equal label, is never `version_verified`, and never reaches a code repository through its SBOM rows; a CPE whose product is such a word (`cpe:2.3:a:trueconf:client:...`) names only a label that also names its vendor. KEV proves exploitation in the wild (`exploited_in_wild`), not that the organization runs the product: a reach by a software name alone (no versioned row, no asset key, no typed software row) is never `proven` by the KEV flag.

#2679 (reopened after the 28 Nov 2026 reset retest): `gateway` is a generic product word, and a one-word reference that only closes a longer reference of the same CVE (`Gateway` beside `Panabit Smart Application Gateway`, `tail_refs`) reaches nothing on its own: `JetBrains Gateway`, a `Gateway` app and `@apollo/server-gateway-interface` stay out.

Every path decides with the same index and the same OpenCRQ read: a `system` signal recorded by a listener reads OpenCRQ with the owner of the enabled OpenCRQ primary-asset sync. The per-signal path (`evaluate_after_record`, called in a loop by intake such as `record_matches`) builds the index once per session and organization and the OpenCRQ read once per session and reader, kept 5 minutes in `session.info`; the batch paths pass theirs in. `recheck_held` filters the held reasons in SQL before its batch limit, so watchlist rows held for another reason never starve them. After a sync that wrote links or changed a device's software, `recheck_held` decides again the watchlist signals held by `primary_asset_below_policy`, `criticality_unknown` or `below_scope_threshold` (500 per call, idempotent); the case sweep then opens one case per fix key. One sync's held recheck confirms (or joins to a case) at most `CTEM_RECHECK_HELD_OPEN_CAP` signals (default 50; 0 or less: no cap): it decides its rows in chunks no larger than the confirmations left, stops at the cap with the rest still held, and answers `open_cap`, `truncated` and `remaining`, so `held_recheck_pending` keeps the next sync draining at the same pace. A signal a provider-added rollback retracted (`evidence.rolled_back`) is never selected by a sync recheck (held, source unmatched, version unverified with its `subject_unresolved` widening, parked): only a new sighting, whose evidence replaces the tombstone, decides it again. `scope.threshold_source` says whether `scope_min_criticality` is the policy's or the default: `policy` only when the policy sets a value other than the default, since a stored profile is dumped with its defaults and every reloaded policy marks the field as set.

OpenCRQ Dependency Rule links come through `assetDependencies.getSupportToPrimaryLinksByPrimaryAssetId` (field `source: rule`, `ruleId`) and are stored with source `rule`; an OpenCRQ supporting asset is matched to an inventory record by its OpenCRQ id, then by name or device hostname.

The loop trace (`DecisionReason`, `frontend/src/pages/xtm-one/ctem/loop/decision-primary-assets.ts`) draws a row "Primary assets reached" with each chain (software, asset, `group <name>`, primary asset `as <role>`), from `scope.sources[].chain` and else `reconcile.primary_assets`; when `inventory_links_read` is true and nothing is reached it says so. The "Scope threshold" row names its source: "set by the prioritization policy" or "scope default" from `scope.threshold_source`.

## 4. Severity and SLA

Points = scope criticality (low 1, medium 2, high 3, critical 4) + lens
confidence (low 0, medium 1, high 2).

| Points | Severity |
|---|---|
| 5 or more | P1 |
| 4 | P2 |
| 3 or less | P3 |

So a critical asset seen by one lens is P2, by two lenses P1; a high asset
proven by a test is P1. The SLA is `sla_hours` of the policy for that
severity; the case step sets the case's due date from it.

#4243, no exposure recorded: a `surface_drift` or `new_exposure` signal whose
evidence records `ports` as an empty list and names no port (`port`,
`new_port`), no service (`services`) and no CVE (a `new_host` drift answering
on nothing) is capped at P3, whatever the scope criticality and its basis (a
primary asset reached by an inferred rule link included). The record keeps the
severity the table gave in `severity_uncapped` and names the cap in
`severity_capped_by` (`no_exposure_recorded`). Evidence that does not record
ports at all (a manual signal) is not read as no exposure; a host answering on
a port, or a new port finding, follows the table.

#6698, an asset OpenAEV listed: `asset_created` says an asset exists, never that
something answers on it. A `surface_drift` signal of that event with no port, no
service and no CVE (`gate.awaits_open_port`) is held after every other rule, so
only a signal that would open a case is held (an unresolved, accepted, excluded
or below-threshold one keeps its own reason):

| Read on the asset | Outcome, `reason_code` |
|---|---|
| nothing conclusive yet | to_validate, `exposure_not_confirmed` |
| an open port counted, not named by OpenAEV yet | to_validate, `exposure_not_confirmed` (`reason_params`: `open_port` `unnamed`); the next read of the scan opens the case, named or not |
| a scan of 1,000 TCP ports or more, host up, none open | discarded, `no_open_port` (`reason_params`: `count`, `protocols`) |
| a port open | the table above; a `WEB_APPLICATION` open on 80 or 443 alone is capped at P3, `severity_capped_by` `web_application_web_ports` |

`exposure_hold` reads the asset, matched on its OpenAEV id, never on a name
or an address. A port finding writes `ports` on the signal and decides it again,
whether it was recorded before the asset, while it waits or after it was settled.
Its protocol is the one of its scan; when that is not known the port is written
bare and named in `ports_without_protocol`. `simulation_finished` and
`atomic_test_finished` mark their port scans as due (`port_scans_due`), and the
background pass of the exposure rescan plans reads them, 20 signals a pass, on
the traces scoped to the asset. Each result is kept on `port_scan_reads` with its
protocols and ports. A host with no answer, a scan cut by a timeout, a UDP, FIN
or narrower scan settles nothing. A settled signal is still read once a day. On
an open case, an asset with nothing read open on it is `listed` at its source
(`exposure_hold.flag_listed`): its row reads `to_check`, never `exposed`,
until a check, another source or a port finding speaks for it. The
`new_host` of the attack-surface pass and the cases already open are unchanged.

A surface signal raised by a passive TLS posture drift (`crypto_change` on its
evidence) that names no CVE and does not flag quantum-vulnerable cryptography
is capped at P3 the same way (#4790), `severity_capped_by` `crypto_drift`: a
drift confirms no weakness until an active check does. A protocol version
drift is raised at all only below the accepted floor (`CTEM_TLS_MIN_VERSION`,
default TLS 1.2): TLS 1.3 then TLS 1.2 joins the baseline silently.

### 4.1 OpenAEV findings: the class before the policy (#4557)

An OpenAEV `finding_created` signal is classified after the accepted risks
and before the score and severity checks (`finding_class`, kept on the record
as `finding_class`):

| Class | When | Outcome, `reason_code` |
|---|---|---|
| `unread` | no `finding_type` (the read failed) | watchlist, `finding_unread` |
| `orphan` | no asset, no location host, no inject | watchlist, `finding_orphan` |
| `unlinked` | a live inject, no asset, and its host matched nothing in the inventory | watchlist, `finding_unlinked` (a host to review) |
| `passive` | `finding_observation` is `PASSIVE`, or the finding's inject is a passive-source contract (`openaev_censys`, `openaev_shodan`, read from `GET /api/injects/{id}` `inject_type`) and OpenAEV stamped no observation for its type (it stamps `portscan` and `cve` only, OpenAEV #10424) | watchlist, `finding_passive` |
| `note` | a type outside `WEAKNESS_FINDING_TYPES` (`text`, `number`, `port`, `ipv4`, action output...) | watchlist, `finding_note` |
| `weakness` | anything else | the policy, then the table |

`unread`, `orphan` and `unlinked` are also the answer for a finding that resolves
to nothing of the inventory (#7317), after the rule on a shared asset name
(#6614). A finding that names an asset the inventory does not know is none of
them and stays `to_validate`, `subject_unresolved`. An unlinked CVE whose OpenCTI
read did not answer is not decided: it stays `new` and is read again (#6237).

An older OpenAEV answering no observation reads as active. A weakness that
states its own `finding_severity` is weighed on it against
`vulnerability_severity_min` (check source `finding`). When the scope
criticality comes from a primary asset whose link is inferred, the severity is
capped at the finding's own (critical P1, high P2, else P3; none stated: P3),
`severity_capped_by` `finding_severity_inferred_link`.

A weakness opens one case per remediation, never one per host
(`finding_families.finding_family_fix`): a `vulnerability` / `weakness` finding
keys on its weakness, never its host, port or certificate
(`finding_family_of_value`: a TLS-PQC id anywhere in the value, else the
trailing bracketed tag such as `[key below transition floor]`, else the value),
`<kind>:finding/<family>`, and a TLS-PQC id
(`TLS-PQC-CLASSICAL-KEY-EXCHANGE`) on `migrate_cryptography:tls/<id>`. Every
host the weakness is found on joins that case under the key's lock, so a burst
of one family opens one case; the title names the weakness and the host, then
counts the hosts (`Classical-only TLS key exchange on 12 hosts`). A CVE keeps
its patch case.

## 5. Policy fields (prioritization policy of the profile)

| Field | Default | Meaning |
|---|---|---|
| `scope_min_criticality` | `high` | The minimum of the asset's own criticality, `low` to `critical` (#7389) |
| `min_primary_asset_criticality` | empty | The minimum of its primary assets; empty: held to `scope_min_criticality` |
| `criticality_combination` | `either` | How the two combine: `either`, `asset_first` or `both` (section 3) |
| `require_risk_scenario` | `false` | A case also needs an OpenCRQ risk scenario; off so the loop works without OpenCRQ |
| `sla_hours.p1`, `.p2`, `.p3` | 24, 72, 720 | Hours to fix a case of each severity |
| `vulnerability_severity_min` | `high` | #4125: the flaw severity a code flaw or new vulnerability needs to open a case, whatever the asset (empty: no floor) |
| `dev_dependency` | `watchlist` | #4125: a development or test dependency goes to the watchlist unless KEV or critical (`case`: weighed as any dependency) |

#4125: the asset's criticality, and the basis of its primary asset link (inferred by a rule or proven), no longer lift a low or medium flaw into a case: the flaw checks run before the scope threshold. A Dependabot or repository advisory signal names its CVE as `evidence.cve_id` only (its label is a display name, #3530): `score_cve_ids` reads it for the score checks and the store's score read (`inputs.score_cves`), so `cvss_min` and `epss_min` weigh dependency alerts too. The store reads the scores of a code flaw or a new vulnerability whenever `vulnerability_severity_min` is set or `dev_dependency` is `watchlist`, with no score minimum set: the KEV lift and the CVSS band of both checks come from OpenCTI when the evidence lacks them.

The existing fields (`cvss_min`, `epss_min`, `kev_always_in`,
`internet_exposure_required`, `exclusions`)
are honoured as section 3 says; the accepted risks are no field of the policy
(#6744, [ctem-accepted-risks.md](ctem-accepted-risks.md)). The defaults are open
product choices, configurable per organization.

## 6. Decision record

Stored as `decision` on the signal (version 1), with the state:

```json
{
  "version": 1,
  "inputs": {"trigger_path", "lens", "subject": {"kind", "ref"}, "source_provider", "verdict", "cves", "related_signals": ["<id>", ... at most 10], "related_signals_total", "context_signals": ["<id>", ... at most 10], "context_signals_total"},
  "reconcile": {"keys", "assets", "asset_groups", "primary_assets_named", "products", "lenses", "confidence", "proven", "exploited_in_wild", "contradicted_by"},
  "scope": {"criticality", "sources": [{"from", "name", "criticality"}], "threshold", "require_risk_scenario", "opencrq": {"connected", "note"}, "risk_scenarios": [{"id", "name"}]},
  "policy_checks": [{"rule", "value", "threshold", "passed"}],
  "severity": "P1 | P2 | P3 | null",
  "severity_capped_by": "no_exposure_recorded (#4243) | web_application_web_ports (#6698) | crypto_drift (#4790) | finding_severity_inferred_link (#4557), only when capped",
  "severity_uncapped": "P1 | P2 (#4243, only when capped)",
  "sla_hours": 24,
  "outcome": "case | watchlist | to_validate | discarded",
  "state": "confirmed | watchlist | to_validate | discarded",
  "reason": "one line",
  "reason_code": "in_scope | below_scope_threshold | criticality_unknown | no_risk_scenario | risk_scenario_unreadable | primary_asset_below_policy | asset_name_shared | internet_exposure_required | score_below_policy | accepted_risk | excluded_by_policy | subject_unresolved | contradicted_by_signals | contradicted_by_evidence | no_dependency | account_disabled | repository_not_imported | pir_desk_hunt | pir_desk_hits_no_case",
  "reason_params": {"criticality", "threshold", "confidence", "minimum", "score", "value", "owner", "until", "kind", "count", "reason"},
  "decided_at": "ISO-8601"
}
```

Third parties and identities (CTEM-29): a `third_party` subject resolves to the
profile asset row that names the tracked organization and, through a primary
asset's `asset_names`, to that primary asset; a primary asset named in
`evidence.primary_assets` and OpenCRQ supporting assets in
`evidence.opencrq_asset_ids` count too. Unresolved, it goes to the watchlist
(`no_dependency`), never to "to validate". An `identity` subject
(`name@domain`) resolves when its domain, or a parent of it, is one of the
profile's `owned_domains`; its scope criticality is the policy's
`identity_criticality` (default high). Evidence saying the account is disabled
(`account_disabled` true or `account_enabled` false) discards it "not exposed"
(`account_disabled`). A `credential_leak` signal never stores a secret: every
secret-named evidence field (`password`, `token`, `secret`, `credential`...) is
kept as its SHA-256 fingerprint, whatever the intake.

Repository not imported (#4205): the GitHub repository listeners (Dependabot,
repository advisory, secret scanning, code scanning) write `repository_fork` /
`repository_archived` true in the evidence when the delivery's repository is a
fork or archived. An unresolved GitHub signal so flagged, whose kind every
enabled GitHub assets sync leaves out (`include_forks` / `include_archived` off,
the sync defaults when there is none; `inventory/connectors/code.py`, `left_out_kinds`),
is discarded `repository_not_imported` with `{reason: fork | archived}`, never
`to_validate`: the sync never imports it. With the switch on, the repository is
imported and the signal resolves to it as any other; a non-flagged repository
not imported yet stays `subject_unresolved`. Turning the switch on re-decides
the discarded ones: every GitHub `assets` sync run that wrote takes, beside its
`subject_unresolved` signals (`recheck_source_unmatched`), the `discarded` /
`repository_not_imported` signals of a kind some enabled sync now includes
(`repository_kinds_included`); a kind still left out is never read again. The signals recorded before the
flags are repaired once by `POST /api/v1/ctem-signals/repair-repository-scope`
(administrators, `dry_run` by default; `repository_scope_repair`), which
reads each named repository once with the administrator's GitHub credential.

`reason` is the English line agents and logs read. The UI never draws it: it
translates `reason_code` with `reason_params` (one code per outcome branch of
`decide`, sentences in `frontend/src/pages/xtm-one/ctem/loop/DecisionReason.tsx`
and the four catalogs), and lists `reconcile`, `scope` and `policy_checks` as
the labelled inputs of the loop trace. A new branch adds its code, its
sentence and a case in `test_every_outcome_carries_a_reason_code_the_frontend_translates`.

`scope` is `null` when the gate stopped at reconcile. The case step opens a
case for a signal in state `confirmed` whose decision outcome is `case`, and
reads `severity` and `sla_hours` from here.
