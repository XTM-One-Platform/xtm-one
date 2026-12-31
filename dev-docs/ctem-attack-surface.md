# CTEM outside lens: the attack surface pass (CTEM-26)

The first version of the outside lens. It reads what the Internet reaches of the
organization through an attack-surface provider XTM One already connects, and
records each difference as a CTEM signal. The spine (reconcile, scope gate,
cases: `ctem-signals.md`, `ctem-scope-gate.md`) decides what each signal becomes.
No model call and no human gate on this path. The native OpenAEV capability
(asset freshness and reachability assertions, CTEM-27) feeds the same paths
(section 2ter).

## 1. Profile

| Field | Meaning |
|---|---|
| `owned_domains` | The DNS and email domains the organization owns (shared with CTEM-29). |
| `address_ranges` | The public address ranges it owns, as CIDR blocks (normalised; a bare address is its /32 or /128; anything else is refused at save). |
| `attack_surface.enabled` | Opt-in, off by default. |
| `attack_surface.integration` | The id of a provider integration the pass reads (section 2bis lists the providers). |
| `attack_surface.integrations` | More provider integrations read in the same pass (up to 10), merged per host. |
| `attack_surface.cadence_hours` | Hours between two passes (24 by default). |
| `attack_surface.stale_after_days` | A host unseen for this many days is a stale asset (30 by default, set in CTEM > Inventory > Configuration). |
| `attack_surface.drift_exposure_max_age_days` | A passive sighting older than this many days no longer keeps a declared host's drift case open nor reopens it (14 by default). Its exposure is judged on the latest observation: the newest conclusive validation of the case newer than the drift (an inconclusive one hides nothing), then the host's baseline row newer than the drift, then the drift evidence. A drift that recorded no port, service or CVE is judged on the validations alone, whatever the date of its last sighting: a failed one keeps the case until a newer conclusive pass (#7451). Newer evidence that no longer shows the port resolves the case `fixed` with that evidence named. |
| `attack_surface.resolved_sighting_window_days` | Days after a resolved case's closing proof (its newest conclusive passing validation, else its close) during which a passive sighting of its key with no port, service or CVE its members did not record opens no case (90 by default, #5618). The signal goes to the watchlist with reason code `resolved_no_new_fact` and the resolved case records the sighting as a `signal` event, no state change, no gate. A passive sighting whose provider date predates the proof is never a new fact; with no provider date, the recording time counts. An active read, a new port, or a sighting past the window opens a case as before. Holding resolutions: `not_exposed`, `fixed`, `closed_by_decision`. |

These are exposure fields: read by the pass, never dumped into the always-on
profile block, not contract fields. Per-asset expectations stay out of the
profile: `assets_exposure[].internet_facing` is the only declaration;
reachability assertions belong to OpenAEV (CTEM-27).

Settings > Organization > Exposure edits them in the card "Owned domains and
outside lens" (`OrganizationOutsideLensCard.tsx`, #1140 slice 2; administrators,
like the PUT): the domains and ranges are normalised in the page exactly as the
backend does (`normalizeDomain`, `normalizeAddressRange` in
`frontend/src/lib/organization-profile.ts`), a refused range blocks Save. The
provider picker lists the connected integrations whose provider is in
`SUPPORTED_PROVIDERS`, read from `GET /api/v1/organization-context/attack-surface/providers`,
so a new reader shows up there with no frontend change. Every other profile
save carries the four fields whole (`toForm` / `fromForm`).

Agents set them with `update_ctem_signals_settings` of the signals tile
(administrator, saved in place at once, #5187; `update_organization` refuses
them and names that write, #5222), which accepts the three
paths `owned_domains`, `address_ranges` and `attack_surface` on the primary
profile (`PROPOSABLE_EXPOSURE_PATHS` in
`services/organization/profile_changes.py`); the profile model validates them
(an invalid CIDR is refused with its reason). A tracked organization has none.

## 2. The pass

`services/ctem/surface/attack_surface.py`, called by the autonomous tick after the case
sweep, at most once per cadence window (Redis slot `ctem:attack-surface:pass`). A committed pass keeps
the slot for the cadence window. A skipped pass (no credential yet) or a failed provider read keeps it
for a backoff instead (#2613): 5 minutes after the first, doubling with each pass in a row that did not
complete (`ctem:attack-surface:failures`), never past the cadence window; a committed pass clears the
count. The purge resync (`resync_passes`) gives the slot back and runs the pass at once.

1. Read: each declared provider's reader (section 2bis) gives one observation
   per public host (address, ports that answer, certificate names, DNS target,
   whether the name resolves); with several providers, `merge_observations`
   joins them per host (ports and certificate names joined, a host resolves when
   any provider saw it resolve) and the evidence names the providers that saw it.
   A provider whose read fails (a refused credential, every query failed) no
   longer fails the pass when another provider answers (#4180): its coverage is
   one `failed` read with scope `*` (kind `credential` or `provider`, status
   `<provider>|*: failed`), the pass commits on the others and names it under
   `failed_providers` in its counts with the provider's error, and a baseline host
   whose stored providers (`source_provider`, the providers that returned that host,
   split on `+`) name it, or name none,
   is not aged into path 6 `unseen` by that pass. Only when every provider fails
   does the read fail the pass, with the backoff of section 2. Inside
   the Shodan reader each query fails alone (#2613): a 404 on `/dns/domain` (a
   domain Shodan holds no DNS data for) is an empty read; a 5xx or a rate limit
   marks that scope's coverage `failed` and the other scopes are still read; a
   refused credential (401, 403), or every query failing, fails the read. A
   baseline host under a `failed` scope is not aged into path 6 `unseen` by that
   pass, and the pass counts the scopes left unread (`unread_scopes`).
2. Diff, in code (`diff`, a pure function): against the previous pass
   (`ctem_surface_observations`, one row per organization and host) and the
   profile.
3. Record: each difference is a signal of the outside lens, subject kind
   `asset`, recorded by `system` through `record_signal`, then the scope gate
   runs on it (`evaluate_after_record`).
4. Store: the observations become the new baseline; each host keeps the signal
   keys already raised for it, so two identical passes record nothing new.

| Path | Fires when |
|---|---|
| 5 `new_exposure` | A declared asset with `internet_facing: no` answers; a declared asset answers on a port the previous pass did not see. |
| 6 `stale_asset` | A listed name that no DNS record of any type backs (a name with only MX, TXT or NS records is not dangling); a name of an owned domain points outside the owned ranges; a host an earlier pass saw is unseen for `stale_after_days`. |
| 7 `surface_drift` | A host neither declared nor seen by an earlier pass, read completely by this pass and the previous one (section 2quater; the reconcile leaves it `to_validate`); a new port on an undeclared host. |

The first pass sets the baseline: it raises paths 5 and 6 (they compare with
the profile) and no path 7. A port that closes, a name that resolves again or a
host seen again clears its key, so the same change raises a signal again the
next time it happens.

A path 7 case whose host is declared since is resolved "host declared since" by the
case sweep (`case_drift_declared.close_declared_drift_cases`), never when a
person approved its validation and the check has not run (#5144): a case in
`validating`, or whose `ctem.validation.non_readonly` gate was answered with an
option that starts the check and has no validation since, is left as it is; its
result decides. An OpenAEV drift is never declared by its own record, nor by a
merged asset whose other records were first written at the drift's sighting or
later (the same sighting). The upgrade repair `ctem-drift-validation-reopen`
reopens, once, the cases closed that way before the fix.

Nor is it closed while a check proves the host exposed (#7451): the newest
conclusive validation of the case failed, whether or not the drift recorded a
port. The case keeps its own title, and one history note names the check. A case
the sweep closed over such a proof is reopened once by the sweep
(`reopen_exposed_declared_cases`), never when a person accepted the close or a
conclusive pass is newer; the reopening raises `ctem_case.reopened`, on which the
loop files its decision again.

With no such proof, a decision of the gate catalog that waits for a person holds
the close whatever the autonomy level of the fleet (`case_asset_retire._gate_holds`):
a pinned gate, a loss above the threshold or unknown, a change past the case or
an irreversible option files a card at a level that does not wait. The close is
proposed on that card. An evidence request, or a grouped decision whose group
ended, holds a close at a level that waits only. The retired-asset, unaffected,
rescope and policy passes read the same rule.

## 2bis. Providers

Each reader is the `surface.py` of its provider package, declared with
`register_signal_sources(..., surface_read=...)` (#7208); `NOT_SUPPORTED` names the
connected providers that cannot fill an observation, with the reason. A
provider is added only when its API fills the observation from a response
shape the tests record, never approximated.

| Provider | Reader | What it reads | Limits |
|---|---|---|---|
| Shodan (`shodan`) | `ShodanSurfaceReader` | `GET /dns/domain/{domain}` paged on `more` (records and listed subdomains), `GET /shodan/host/search` on `hostname:` and `net:` paged on `total` (banners: address, port, transport, product, certificate CN) | Up to 5 DNS pages and 3 search pages per query (section 2quater); a query at its bound is a truncated read. |
| Censys (`censys`) | `CensysSurfaceReader` | Censys Platform API v3 (not the legacy Search API v2): `POST /v3/global/search/query` with CenQL `host.dns.names` or `host.services.cert.names` per owned domain and `host.ip` per range, paged on `next_page_token` up to `total_hits` (hosts: address, names, services, `scan_time`, TLS); one bulk `POST /v3/global/asset/certificate` for the CA keys of the presented chains. Token `organization_id\|\|personal_access_token` (the id bills the organization's credits). | Up to 3 search pages of 100 per query and 1,000 chain certificates per pass; a query at its bound is a truncated read; a failed chain read leaves the chains unknown. No unresolved name: path 6 comes from Shodan only. |
| Google Threat Intelligence ASM (`gti`) | `GtiAsmSurfaceReader` | `GET /asm/projects`, then per project `GET /asm/search/entities/type:Intrigue::Entity::IpAddress` (in-scope IP entities: `summary.ports.tcp/udp`, `summary.resolutions`), kept when a resolution is under an owned domain or the address is in an owned range | Up to 5 projects and 10 pages of 100 per pass. ASM lists no unresolved name: path 6 "resolves to nothing" comes from Shodan only. Needs the ASM module on the license. |
| SecurityScorecard | not supported | | Scores and findings per issue type, no host inventory with open ports. |
| SOCRadar | not supported | | The ASM digital asset list (`GET /company/{id}/asm`) carries names, source and monitoring state, no address and no open ports. |
| DomainTools | not supported | | DNS and WHOIS history, no open ports; the registrar's view, not the reachable surface. |
| Rapid7 | not supported | | InsightVM assets are the inside scan of managed assets, not the outside view. |

## 2quinquies. TLS crypto posture and drift (#3832)

`services/ctem/surface/surface_crypto.py` reads the TLS posture a provider states per port
(`Port.tls`, a `TlsPosture`): protocol versions, the key exchange group the
server picked, the post-quantum groups it accepts, the leaf key type and size,
the signature algorithm and the CA keys of the presented chain (an ECDSA P-256
authority is flagged `ca_p256`). The record of each provider is read in its package
(`integrations/providers/<provider>/crypto.py`). Shodan: the banner's `ssl` block (`versions`,
a leading `-` for a refused one; `cert.pubkey`, `cert.sig_alg`; the chain PEMs
parsed for their keys); it names no group. Censys: `tls.versions`,
`tls.key_exchange_group`, `tls.pqc_groups`, `cert.parsed` and the chain keys of
the bulk certificate read. Two providers on one port complete each other.

The key exchange class is passive and never more than the source says:
`pqc_hybrid` when the source states an ML-KEM or Kyber group, `classical` when
it states none (Censys returned `pqc_groups`, or the service answers no TLS 1.3,
which every hybrid group needs), else `unknown`, a blind spot the OpenAEV TLS
readiness injector closes with a handshake.

The posture is stored on the observation's port (`ports[].tls`) and is the
baseline of the next pass. Rules, no noise:

- A port's first crypto read joins the baseline silently, and the first pass
  raises nothing.
- A regression on a known port is a signal: a lower protocol version accepted
  (`tls_version:<v>`), a weaker leaf key by NIST SP 800-57 strength
  (`leaf_key:<label>`), a weaker signature hash (`signature:<alg>`), a new ECDSA
  P-256 authority (`ca_p256`), a post-quantum key exchange gone
  (`kex_classical`, flagged `quantum_vulnerable`). A field one pass did not
  state is no change.
- A new host whose source states a classical-only key exchange raises
  `classical_only` (flagged `quantum_vulnerable`) with its path 7 new-host
  signal; an `unknown` one raises nothing.
- Path 7 (surface drift) for an undeclared host, path 5 (new exposure) for a
  declared asset that may answer.

The signal key's detail is `crypto:<port>:<change>`; it is held while the change
still describes the port and released once fixed, so a later regression raises
again. A `quantum_vulnerable` signal is filed by the case loop under the
cryptography migration of its subject (#3824). The full inventory is never a
signal: the pass counts it in `counts.crypto` (`tls_services`,
`classical_only`, `pqc_hybrid_stated`, `unknown_key_exchange`, `ca_p256`,
`classical_only_hosts`), the input of the post-quantum readiness work.

Counted per observed endpoint (#3956). Shodan and Censys scan an address and
port without SNI, so one reading behind a shared ingress is one endpoint
(`<ip>:<port>`), whatever the number of names the provider lists for the
address: each posture carries `ip`, `provider` and `sni` (false for both
providers today), `tls_services` counts the distinct endpoints, and
`hostname_services` keeps the old per-name figure beside it. `counts.crypto.endpoints`
lists the first 100 endpoints with their provider, key exchange class and the
names behind them, so the count reconciles with what the providers returned. A
default certificate presented without SNI (a subject naming a fake or default
certificate, or listed names, the subject CN when the source lists none as
Shodan does, covering none of the hostnames) is never lent to
those names: its key and chain are dropped, its versions and key exchange kept.
A crypto change of a shared reading is raised once, on the first name behind
the endpoint, with `endpoint`, `endpoint_names` and `endpoint_names_total` in
its evidence; the readiness roll-up counts the endpoint once per group.

### Post-quantum readiness roll-up (#3939)

From the first crypto reading on, the pass (`services/ctem/surface/pqc_readiness.py`)
rolls every TLS endpoint up per readiness group: the declared asset's `group`,
else the owned domain the host sits under, else `ungrouped`. Per endpoint it
lists `classical_kex` (a classical-only key exchange the source states),
`legacy_tls` (a protocol below TLS 1.2), `cert_debt` (an RSA leaf below 3072
bits or an ECDSA P-256 authority) and `unknown` (the key exchange not stated,
listed with its reason, never a case alone). A measured verdict wins: a signal
whose evidence carries `tls_pqc: {host, port, kex_class}` (an OpenAEV `tls-pqc`
result) replaces the passive class of that endpoint.

A group with debt records one `new_exposure` signal (detail `pqc_readiness`)
carrying `pqc_readiness` (endpoints, counts, unknowns, a fingerprint of the debt
set), `quantum_vulnerable` and a `case_fix` keyed
`migrate_cryptography:pqc_readiness/<group>`. The listed endpoints, unknowns and
hostnames are halved until the evidence fits 6,000 characters (under the signal
store's 8,000), the totals (`endpoints_total`, `unknown_total`, the counts) stay
whole, so a group of any size records its finding. The key is
`migrate_cryptography:pqc_readiness/<group>`: one open "Migrate cryptography"
case per (organization, group), with its retest plan, behind the scope gate as
any signal. A pass whose debt set matches the stored fingerprint records
nothing. Severity floors the gate's: `high` (P2) on a classical-only key
exchange or TLS below 1.2, `medium` (P3) on certificate debt only. A group whose
every endpoint reads hybrid opens no case, and closes its open readiness case
on a passing rescan validation. The pass counts it in `counts.pqc_readiness`
(`groups`, `with_debt`, `unchanged`, `ready`, `endpoints`, `closed`). The drift
rules above are unchanged.

### Post-quantum compliance (#3975)

`services/ctem/surface/pqc_compliance.py` maps that readiness work to dated
requirements (`REQUIREMENTS`): NIST SP 800-52 Rev. 2 (TLS 1.2 minimum,
`legacy_tls`), Chrome's end of trust in ECDSA P-256 authorities on 15 March 2027
(`ca_p256`, counted apart inside `cert_debt` since #3975, marked on each listed
endpoint), NIST IR 8547 deprecated in 2030 and disallowed in 2035
(`classical_kex`, `cert_debt`), and NSA CNSA 2.0 for web servers and cloud
services (exclusive use by 2033, `classical_kex`). It reads the readiness
signals (system-recorded, dedupe key ending `:pqc_readiness`, newest per group),
their cases and the measured `tls_pqc` verdicts; a read, no model call and no
write. A group counts against a requirement while its case is open or no case
holds its signal yet; a resolved case clears it, an accepted risk is counted
apart. Status: `no_data` (nothing read), `ready` (no open debt covered),
`migrating`, `at_risk` (open debt, deadline within 365 days), `overdue`. A group
recorded before the `ca_p256` count marks the Chrome row `partial` until its
next pass (the fingerprint carries the P-256 mark, so that pass records it once).
`GET /api/v1/ctem-cases/pqc-compliance` answers the view;
`GET /api/v1/ctem-cases/pqc-compliance/evidence` downloads the audit export (the
view, each group's listed endpoint verdicts, the measured verdicts, and the
state, validation, gate, owner and due history of every covering case).

A deadline at risk raises a decision. The hourly case sweep (`case_sweep.sweep`,
in a savepoint) calls `pqc_compliance.sweep_deadline_risks`: for every open
readiness case that covers a requirement `at_risk` or `overdue`, it writes one
`deadline_risk` case event (`to_value` `<requirement>:<status>`, the reason in
plain words: deadline, days left or past, endpoints that still owe it) and
raises `ctem_case.deadline_at_risk` (payload: the case routing plus
`requirement`, `requirement_status`, `deadline`). The marker is one per case,
requirement and status: a replayed sweep raises nothing, a requirement that moves
from `at_risk` to `overdue` raises it again. The case listeners of both CTEM
fleets hear it and file one needs_human decision keyed `ctem:remediation:<case id>`
(accelerate, accept the risk with a review date, defer with a new date), or add
the requirement to the one already open. A resolved, accepted or demo case, and a
group with no case yet, raise nothing. No existing case flow changes.

The Governance & Risk page shows the view as the "Post-quantum compliance" card
(`frontend/src/pages/xtm-one/ctem/PqcComplianceCard.tsx`): one row per
requirement with its deadline, the days left or past, the status badge, the open
and accepted endpoints and a link to each open readiness case, and an "Export
evidence" button that saves the audit export. Before any TLS endpoint is read
the card says so and offers no export. The card never recomputes a status.

### Cryptographic inventories (CBOM, #3976)

The discovery tools an organization already runs state more cryptography than
the outside view: the parser of each, in its package
(`integrations/providers/<vendor>/crypto.py`; CycloneDX in
`services/ctem/surface/crypto_inventory.py`, with the model and the rules, pure), gives
`CryptoComponent` rows on the asset the source names (kind `algorithm`,
`certificate`, `protocol` or `key`, name, key size, protocol, certificate,
location) with a quantum verdict: `yes` for a public-key scheme Shor's algorithm
breaks (RSA, DSA, Diffie-Hellman, elliptic curves), `no` for a post-quantum or
hybrid scheme (ML-KEM, ML-DSA, SLH-DSA and their predecessors) and for symmetric
ciphers and hashes, `unknown` otherwise. A CycloneDX `nistQuantumSecurityLevel`
wins over the name; a protocol below TLS 1.3 is `yes` (it cannot negotiate a
hybrid group), TLS 1.3 alone is `unknown`.

Parsers, each tested on a document shaped like the source's output:

| Source | Input | Components |
| --- | --- | --- |
| CycloneDX 1.6 CBOM | `cryptographic-asset` components of a file imported on an asset (`POST /organization-context/assets/{id}/sbom`, administrators, audited; source `cbom`, stored on the asset's first FQDN, else host name, address, cloud id or name; the last CBOM of an asset replaces the one before; its software components still go to the software store, #4073) | algorithms, keys, certificates (key and signature by `bom-ref`), TLS protocols and their cipher suites |
| Tenable | export findings of plugins 10863, 56984, 21643, 70657 | certificate key and signature, TLS versions, cipher suites per version, SSH key exchange and host key algorithms |
| Cloudflare | zone settings and certificate packs | minimum TLS version, TLS 1.3 at the edge (hybrid key exchange), edge certificate signature |
| OpenAEV `tls-pqc` | the report (`action_output`) the injector stores on the execution trace of its finished injects, atomic testings and simulations, read through `execution_structured_output` of `/api/injects/status-all-traces` (an OpenAEV that does not expose it stops the read, nothing erased); the newest measure of a host wins; source `openaev`, asset ref the endpoint host, location `<port>/tcp` | accepted TLS versions, the negotiated key exchange group (hybrid `X25519MLKEM768` is `no`, a classical group `yes`), every chain certificate's key and signature |
| Wiz | graph entities `CERTIFICATE` and `ENCRYPTION_KEY`, which are not inventory rows (asset ref: the entity's own key as `organization_context_wiz.resource_key` writes it, the cloud id with its case kept, else `wiz:<graph id>`; joined to an inventory asset at storage by the attached resource, else the certificate's domain names) | certificate key and signature algorithms, managed key spec (a symmetric spec is `no`) |
| CrowdStrike | Falcon external assets, per service | TLS version, negotiated cipher, certificate key and signature |

The roll-up (`rollup(..., components=)`) joins each host's components to its
readiness group: the vulnerable ones are listed in `pqc_readiness.components`
(with `components_total`, `components_vulnerable`, `component_sources`), their
hosts join `hostnames`, and they enter the fingerprint and the severity (a key
exchange or a protocol is `classical_kex`, `high`; anything else is
`cert_debt`, `medium`). A group with no component keeps its evidence and
fingerprint byte for byte. The ranking of the cases is unchanged. A new
vulnerable component on a business-critical asset (criticality `high` or
`very_high`, or supporting a primary asset) is a drift (`new_vulnerable`,
`drift_evidence`, detail `cbom_drift`).

**Storage and drift signal** (`services/ctem/surface/crypto_store.py`, table
`ctem_crypto_inventories`, `models/ctem_crypto_inventory.py`): one row per
organization, source and asset ref holds the components of that source's last
complete read, replaced whole by the next one (`store_inventory`). The sync
stores once per pass, every integration of the source together: when every
integration was read (`complete`), the source's stored refs the pass no longer
reports are deleted (a decommissioned host, an output no longer emitted, an
integration taken off the source), so a gone component never stays in the
readiness roll-up. A failed or cut read never reaches the store: a pass with
one integration unread only replaces the refs it read and keeps the rest, so it
never erases an inventory. The OpenAEV read is made as the first identity OpenAEV
accepts (`openaev_events.reader_ids`, the resolution of the finding reads, #4292):
`crypto.read_integration`, which the sync uses instead of `read_crypto(token)` when a
reader exposes it. Each read is kept on its integration (`exposure_findings.record_run`,
key `crypto_read`), and the source's page says when it was made or why it was not. When
no identity has an account (reason `no_account`), the pass is no failure: the next daily
read tries again, not the one-hour backoff (#7332). The page has its own words for that
reason, for a source to update first (`outdated`) and for an exception (`unexpected`, its
class name in the logs only); any other `error` is shown as is. An asset ref
read for the first time is a baseline. On a ref read before, a new
quantum-vulnerable component on a business-critical declared asset records one
`new_exposure` signal (dedupe `new_exposure:<source>:<asset>:cbom_drift`,
evidence `cbom_drift` plus `quantum_vulnerable: true`, at most 20 components).
The readiness roll-up of every pass reads the stored components back by host
key (`load_components`) and joins them to the asset's group; an out-of-scope
host stays out, an unreadable store leaves the TLS reading alone.

**On the asset page** (slice 5): `GET /organization-context/assets/{id}`
answers `crypto` (`components_for_asset`): the stored components whose asset
ref is one of the asset's host keys (`asset_refs`: its name and its records'
FQDN, host name, address and cloud resource id, through `host_key`), every
source kept apart, the quantum-vulnerable first, then by kind and name, cut at
200 (`ASSET_CAP`) with `total` and `counts`. The Cryptography section of the
asset page (`AssetCryptoSection`) lists them with their verdict in words
(Quantum-vulnerable, Quantum-safe, Not known), the key size beside the name and
the source. Read only; nothing is recomputed in the page.

**On a post-quantum case** (slice 5b): `GET /ctem/cases/{id}` answers `crypto`
on a `migrate_cryptography` case (`_crypto_of`, `components_for_case`): the
stored components whose asset ref is a host key (`case_refs`, at most 500,
`CASE_REF_CAP`) of the assets the viewer's visible issues name or the hosts
their evidence named, never a restricted row's; the same view as the asset page,
each component naming its asset. `null` on any other case or when the store is
unreadable (the case still reads). The "Cryptographic components" card of the
case page (`CaseCryptoComponents`) lists them with their asset, verdict, kind
and source, and renders nothing when there is none.

**Readers**: the daily Tenable scanner sync (`scanner_findings_sync`) stores
the components of the same export's certificate, TLS and SSH plugin outputs
(`tenable_crypto`, open rows only) after its findings are recorded. A provider
that declares `crypto_read` (`app/integrations/signal_sources.py`) is read by the
daily pass of `services/ctem/surface/crypto_sync.py`, which names none (started on the
scanner sync tick, a Redis slot per provider and an hour of backoff after a read
that did not complete); the read is `read_crypto` of
`integrations/providers/<vendor>/crypto.py`: Wiz with a `graphSearch` on
`CERTIFICATE` and `ENCRYPTION_KEY` across every project, CrowdStrike with the
Falcon Exposure Management external assets (`/fem/queries/external-assets/v1`
then `/fem/entities/external-assets/v1`). Every connected integration of the
provider not taken off `<provider>:sync` is read with its owner's token, and
the components are stored once per pass (complete only when every integration
was read; nothing stored when none was). Cloudflare rides on the same pass
with its own provider (`integrations/providers/cloudflare/`, an API token
with Zone: Read, Zone Settings: Read and SSL and Certificates: Read): every
zone the token reads (`/zones`, 50 a page), its settings (`min_tls_version`,
`tls_1_3`) and its certificate packs, parsed by `from_cloudflare` onto the
zone name with the location `edge`. Unreadable settings stop the read of that
integration; a token without the certificate permission (HTTP 403, envelope
code 9109 or 10000) still gives the TLS settings, and any other failed
certificate read (429, 5xx past its retries, a malformed answer) stops the read
as a partial one, so the stored certificates are never replaced by none. The
switch `cloudflare:sync` is listed on the new-vulnerability path of the signal
sources drawer, on once Cloudflare is connected like the other syncs.

## 2quater. Read completeness and the pass summary (#1498)

A host missing from the baseline is only new when the previous pass could have
seen it. Each reader records what each query read (`ReadCoverage`: provider,
scope, kind, pages, records, `truncated` when the query hit its page bound);
`read_statuses` gives each `<provider>|<scope>` read a status: `failed` (a
query of the scope failed, #2613), `truncated`, `empty` (its queries answered
nothing) or `complete`. The scope is the owned
domain or range queried; GTI ASM reads per project, so its one read is `*`.

Path 7 `new_host` is raised only when (`new_host_withheld`):

- a previous pass summary exists;
- every read that saw the host is `complete` in this pass and was `complete`
  in the previous one (a read missing from the previous summary counts as not
  complete);
- the provider's own dating does not put the host before the previous pass
  (`known_since`: a Shodan DNS record's `last_seen`, a banner's `timestamp`,
  an ASM entity's `first_seen`).

Any other host joins the baseline silently; the pass counts it as
`new_host_withheld`. A signal raised carries `reads` and `previous_pass_at` in
its evidence. The first pass after this change has no previous summary, so it
raises no path 7: it records the summary the next pass compares with.

Only the organization's own hosts are part of the surface (`in_scope`): a name
under an owned domain, or a host or IP inside an owned address range (a declared
asset always counts). A provider also answers other names, such as the reverse
DNS of a shared hosting IP: such a name raises nothing on any path (5, 6 or 7),
is never stored in the baseline, is counted as `out_of_scope` in the pass
summary, and is named in `shared_ip_names` in the evidence of the owned hosts on
the same IP. A declared asset is matched by name, external id, `fqdn`, bare
`hostname` or one of its `ip` addresses (`declared_match`, #2840); the IP and
hostname keys match only the address itself or a name under an owned domain,
so another tenant's name on a declared address stays out of scope. The unseen
check of path 6 reads the address a baseline host was last seen on, so a host
in scope only through an owned range keeps it.

Credit budget per pass (Shodan): up to `_SHODAN_DNS_PAGES` (5) pages of
`/dns/domain` and `_SHODAN_SEARCH_PAGES` (3) pages of 100 matches of each host
search, so at most 8 query credits per owned domain and 3 per range. GTI ASM
keeps its 5 projects and 10 pages of 100. A short search page does not end the
read (#2969): the next page is read while `total` says matches remain, and a
search is truncated only when the page bound stops it with matches left.

Every committed pass is stored (`ctem_surface_passes`, `models/ctem_surface_pass.py`):
time, provider label, hosts observed, the coverage list, the statuses, the counts
per path (with `recorded`, `new_host_withheld`, `new_host_withheld_by_reason` (#2969: the count per
reason, which the path 7 quiet reason carries as `reasons`) and `out_of_scope`) and the time of the pass it
compared with. An administrator reads the latest ones with
`GET /api/v1/ctem-signals/attack-surface/passes?limit=N` (`truncated` true when
a read hit its bound), so a pass that found nothing is still visible. No pass
at all answers `why_empty`: the first step the schedule stops at (pass off, no
owned domains or ranges, no readable provider) or "no pass has completed yet"
(#2331). The repair's answer carries `signals`, each with its id, host,
`first_seen_at`, `observed_at` and state, so a dry run can be checked by date.

Repair: `POST /api/v1/ctem-signals/attack-surface/repair-new-hosts` with
`{"dry_run": false}` (administrators; `dry_run` true by default answers the
hosts) discards the open path 7 `new_host` signals of the outside lens that carry
no `previous_pass_at` (raised before this rule), with the verdict
`false_positive` and reason code `partial_previous_read`. The hosts stay in the
baseline; a signal that opened a case is left to the case step.

A provider added to the policy (#3950): a port of a known host is new only when at
least one read that reports it (`Observation.port_reads`, kept per port by
`merge_observations`) was complete in the previous pass; a port only reads absent
or incomplete before report (the provider just added, a scope read for the first
time) joins the baseline silently, counted in the pass as `new_port_withheld` and
`new_port_withheld_by_reason`. Port findings carry `port_reads` and
`previous_pass_at`. Rollback of a pass raised before this rule:
`POST /api/v1/ctem-signals/attack-surface/rollback-provider-added` with
`{"dry_run": false}` (administrators; `dry_run` true by default; `pass_at` names
the pass, else the latest pass whose provider set grew) discards every drift and
new-exposure signal that pass first raised (reason code `provider_added_pass`,
`confirmed` ones the paced opener had not opened included) and closes the cases
they opened as `not_relevant` once no other open member holds them, cancelling
their pending gates and timers. The baseline keeps the hosts and ports. Each
rolled-back signal ends `discarded` with its `case_id` kept as the trace; only the
signals of a case another open member keeps open stay `case_opened` (#4204). The
signal's `decision.state` is the gate's state at decision time, so `confirmed` next
to `outcome: discarded` is the history, not a contradiction. One-off repair of the
signals an older rollback left `case_opened` on a closed case:
`POST /api/v1/ctem-signals/attack-surface/repair-rolled-back-case-opened`
(administrators, `dry_run` true by default; a second run lists none).

Tombstone (#6360): the `rolled_back` evidence a rollback writes keeps the signal
out of every recheck an inventory sync or a profile save runs
(`scope_gate_store.not_rolled_back`), so a sync never decides it again;
only a new sighting, whose evidence replaces the tombstone, does.

Seen again (#7277): the baseline still holds the ports of the rolled-back pass, so
a pass that finds nothing new leaves its signals discarded. When a later pass finds
one of these ports new again (it had closed since), its signal goes back to the gate
and gets a decision of its own:

- its case was closed: the signal leaves it, and a confirmed signal opens a new case.
  The closed case keeps its member row and its history;
- another member keeps its case open: a confirmed signal joins that case again, its
  member row open again. Any other verdict leaves the member closed;
- the pass is over its cap: the signal is held for review like a new one;
- a person dismissed it since the rollback: it stays dismissed.

A signal seen again before #7277 lost the tombstone and kept the reason code
`provider_added_pass`. Its next sighting decides it, or an administrator's
`recheck` on the Signals page.

Per-pass cap (#3950): one pass sends at most `CTEM_SURFACE_PASS_SIGNAL_CAP`
(default 100; 0 or less: no cap) drift and new-exposure findings to the gate,
ranked declared assets' new exposure first, then new hosts, then ports and crypto
changes of undeclared hosts. The rest are recorded held: on the watchlist with
reason code `pass_cap_held`, no gate run, no case opened, their keys held on the
baseline. The pass record counts them (`pass_cap`, `pass_cap_held`,
`pass_cap_held_by_path`, `pass_cap_held_hosts`). An administrator reviews them as
one batch: `POST /api/v1/ctem-signals/attack-surface/release-pass-held` with
`{"dry_run": false}` puts them back to `new` for the scheduled drain, and the
cases the gate confirms open through the paced opener (`CTEM_CASE_OPEN_PER_MINUTE`,
#2570) with decision grouping as usual (a P1 case whose SLA ends within 72 hours
keeps its own card, `decision_groups.NEAR_SLA`); the rollback above
discards them instead.

Baseline re-raise (#2969): `POST /api/v1/ctem-signals/attack-surface/reraise-baseline`
with `{"dry_run": false}` (administrators; `dry_run` true by default answers the
hosts) raises as a path 7 drift, dated now, every baseline host the latest
committed pass saw that is in scope, undeclared, resolves and holds no new-host
key or mark (`baseline_findings`). A host joins the baseline silently when its
new-host signal is withheld or an older purge deleted it before re-arm marks:
without this, `diff` treats it as known forever. The purge resync's
`reraise_held` runs the same selection beside the held marks. Agents run it
through `run_ctem_pass` with `name: attack_surface_reraise` (#3079; `dry_run`
answers the hosts; an administrator only, refused during a purge), which
commits and publishes as the route does.

Delta scope (#3097): of those candidates, `reraise_baseline` raises only the
hosts that joined the baseline after the first committed pass (withheld by a
later pass, reason read from its `new_host_withheld_hosts`, else `absorbed`);
a host the first pass seeded is `known` (`seeded_by_first_pass`). A host
matching `attack_surface.excluded_hosts` (shell wildcards on the whole
lower-case name; default the review-host patterns `DEFAULT_EXCLUDED_HOSTS`,
hosted tenants added by the administrator) is `excluded` with its pattern.
The answer carries `totals` (candidates, raise, known, excluded, excluded and
raise by reason), the latest pass's reads per scope (total, records, stop),
and every host's decision and reason paged by `offset` (`RERAISE_PAGE`, 200;
`next_offset` null on the last page). The route takes no offset and answers the
first page; the agent passes `offset` to `run_ctem_pass`.

What a pass keeps on its record (#3079): besides the counts, `counts` names
`new_host_withheld_hosts` (host to its reason) and `baseline_unraised` with
`baseline_unraised_hosts`: the undeclared, in-scope baseline hosts this pass saw
that hold no drift and were neither raised nor withheld by it, which is what
the re-raise would bring back now. A quiet pass therefore never hides a host
absorbed into the baseline. Each name list is capped at `HOST_LIST_CAP` (200);
the counts stay whole. Each `coverage` row of a host search carries `total`
(the matches Shodan states) and `stop`: `provider_end` (nothing left),
`empty_page` (a page came back empty before the stated total; not truncated)
or `bound` (the page bound stopped it with matches left: `truncated`); a DNS
row carries `stop` `provider_end` or `bound`.

Agents read the passes through the `ctem` built-in group
(`list_ctem_attack_surface_passes`, `dev-docs/ctem-cases.md` section 8.1); the
repair is an administrator REST route only since #2443 (section 8.2).

## 2ter. OpenAEV feeds (CTEM-27)

OpenAEV's own outside checks reach the same paths through its provisioned
triggers, not through the pass (`services/ctem/signals/signal_listeners.py`):

| OpenAEV event | Path | How |
|---|---|---|
| `asset_stale` (Asset update filtered on `asset_status` = `STALE`) | 6 `stale_asset`, outside | OpenAEV's freshness job raises one update when an asset stays unseen past the tenant's `asset_stale_after_days`. |
| `scenario_score_degraded` on a reachability assertion (`scenario_reachability_assertion`) | 5 `new_exposure`, outside | A target that should not answer answers. The delivery does not carry the flag: the receiver reads the scenario once with the integration owner's credential (`openaev_events.stamp_reachability_assertion`) and writes `reachability_assertion` on the event and the evidence. |
| `scenario_score_degraded` on any other scenario, or the scenario could not be read | 8 `mitigation_regression`, inside | The receiver reads the assets and asset groups the scenario's injects target (`openaev_events.stamp_scenario_targets`, at most 20 and 10, four at a time), so the scope gate resolves the signal on them. |

The signal inbox and the assignment delivery path both make these reads through
`openaev_events.stamp_delivery_facts`. The OpenAEV account (the identities to try
and their connection) is looked up once per delivery and is never stored. A
recording that fails or passes its 5 s limit stores the facts it had read whole on
the inbox row's payload, so the next attempt, or the replay of a dead letter,
reads only the rest. Targets are written together once they are all read, and a
read that failed is never kept: the next attempt makes it again.
`signal_inbox.dead_letters` names the OpenAEV object of each row
(`resource_type`, `resource_id`), never the payload.

The evidence keys of the pass (section 2) are not written by these feeds: the
loop trace shows their evidence as raw lines.

## 3. Segregation

- Provider reads are system work: the credential is the one of the declared
  integration's owner (as the CTEM ticketing sync), listed in the credential
  gate (`tests/test_integration_credential_gate.py`). The token only reads the
  outside view of the owned domains and ranges.
- The signals are recorded by `system`: an administrator or a member of a
  group with a CTEM view or decide right reads them (`ctem-signals.md`,
  visibility, #2441). A person with no CTEM right sees no outside-lens signal
  and no CTEM page at all.
- The owned domains, the ranges and the pass settings are profile fields: only
  the profile edit right changes them.

## 4. Failures

A provider read that fails, when it is the only provider or every declared
provider failed, records nothing and keeps the baseline; the next try comes after
the backoff of section 2. With several providers, one that fails is reported
under `failed_providers` and retried at the next pass while the pass commits on
the others (#4180). A query that fails on one scope only
leaves that scope unread and the pass commits on the others. A missing or unsupported integration is skipped with its
reason in the log; the pass runs on the other declared integrations, and is
skipped when none is left.
