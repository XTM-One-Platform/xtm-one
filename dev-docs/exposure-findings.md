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
  `ctem_code_findings.record_findings(..., integration_id=...)`:
  `exposure_findings.rows_of_read` builds the rows from the same
  `FindingSpec.fields` the signal uses, `exposure_findings.record` upserts them
  before the routing check.
- Webhook deliveries through `ctem_signal_listeners.note_event`: the intake is
  checked first, the routing next; the finding the delivery carries is written
  either way (`_keep_finding`), a resync replay writes nothing.

## Rows

One row per `(organization, source provider, integration, asset key, finding
key)`. The finding key is the CVE, else the scanner's check id, else the code
rule and location (`finding_key`). `kind` follows the CTEM path the reader
routes to (`PATH_KINDS`); a threat, a rating or a stale asset is not a finding.
A secret is kept by `secret_fingerprint` (sha256 of the name the source gives
it), never its value. `asset_quality` is `stable` when one identity key is a
key a scope gate resolves without a name match, else `weak`.

## Close and cut reads

`record(complete=False)` writes and closes nothing: a cut or failed read never
marks a finding fixed. Only an asset a sync read covered whole has its
no-longer-listed findings marked `fixed`. A delivery (`close_gone=False`)
closes nothing.

## Retention

`last_used_at` moves when a path routed the finding (or, from S2, a
destination took it). The `exposure findings retention` background pass
(hourly) deletes the findings not seen and not used for
`EXPOSURE_FINDINGS_UNUSED_RETENTION_DAYS` (30 by default, 0 keeps them).

## Read API

`GET /api/v1/exposure-findings` (administrators, XTM One mode): one page,
newest sighting first, keyset cursor `<last_seen_at>|<id>`, the total of the
filter. `GET /intake` lists each finding-source integration with its switch,
its status, the finding kinds and trigger paths its provider feeds, its open
findings seen in 30 days and its last sighting (`intake_counts`, one grouped
query); `PUT /intake/{integration_id}` `{"enabled": bool}` switches it. The
filter (`FindingFilter`, `filter_clauses`) is the one the distributors'
preview and push use.

## Configuration page

`/ctem/signals/configuration/<tab>` (frontend `SignalsConfiguration`), opened
by the Signals header button "Configuration" (a red dot on a path or an
intake integration in error, amber when a webhook waits for its secret):
Sources (the `GET /intake` rows and their switch, administrators), Paths (the
trigger paths and their routing, the former `/ctem/signals/sources`, which
redirects there with its query) and Destinations (OpenCRQ, OpenCTI, OpenAEV,
off by default until each distributor ships).

## OpenCRQ distributor (S2)

`exposure_distribution_opencrq` rides the OpenCRQ `assets` outbound sync:
`filters.findings` on (off by default) pushes the findings on the assets
that run pushes, as OpenCRQ evidence (`upsertPushedEvidence`, opencrq
evidence route), assets first, batches of 200, run as the sync's owner (its
OpenCRQ token writes). Selection: open findings on a stable asset key with a
CVE, kinds `vulnerability` and `code_flaw` unless `finding_kinds` says
otherwise (never `secret`), plus `finding_providers` (the Sources of the
Enable dialog, #5007; lower-case provider keys, none = every source),
`finding_severities`,
`finding_kev`, `finding_min_cvss`, `finding_min_epss`; a finding whose source
leaves `finding_providers` is withdrawn at the next whole read. A finding resolves to
the one pushed asset whose identity value equals its `asset_key` or one of
its `identity_keys`; none or two is skipped and counted. OpenCRQ keys the
evidence on `(source, externalId)` = (provider, XTM One finding id) and
merges it with its own connectors' report of the same asset and CVE.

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
pushed, no error is counted, the AI targets still sync and the next cycle
checks again, so the push starts by itself on an OpenAEV release that ships
the routes. The pushed keys live in `outbound_ids` as `aevf:<source>:<id>`.

Decay, never closure: XTM One never calls `.../findings/external/close`.
Each run re-sends the findings still selected, which refreshes their last
seen in OpenAEV (`observed_at`); a finding fixed, purged, out of the filters
or left behind by switching `findings` off is simply no longer sent and ages
in OpenAEV by its last seen from the last run that sent it. After a whole
read and a clean push the `aevf:` keys kept are the findings that run sent;
a cut read or a failed push keeps the previous keys. The plan counts `push`,
`refresh` (pushed again) and `stale` (no longer sent); the run's
`distribution` block counts `pushed` and `refreshed`, `withdrawn` stays 0.
The preview answers the plan under `evidence`.
