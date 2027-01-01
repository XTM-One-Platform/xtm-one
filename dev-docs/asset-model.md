# Asset data model across the XTM Platform

Status: reference, #11781 (14 Nov 2026). Read from the live code of each product on that date:

| Product | Source read |
| --- | --- |
| OpenAEV (the reference) | `openaev-model/.../database/model/Asset.java`, `AssetCategory.java`, `AssetSubCategory.java`, `AssetCriticality.java`, `AssetGroup.java`, `Endpoint.java`; migration `V5_31__Add_asset_categorization` (#6452) |
| OpenCRQ | `module/src/modules/supporting-assets/schema.ts` (`supporting_assets`, `supporting_asset_sources`, endpoint facts) and `constants.ts` |
| OpenCTI | `opencti-graphql/src/modules/attributes/stixDomainObject-registrationAttributes.ts` (`System`, an Identity) |
| XTM One | `backend/app/services/organization/profile.py` (`AssetEntry`, `AssetGroupEntry`, `AiSystem`) |

XTM One keeps its organization profile in OpenAEV's vocabulary, lower-cased as OpenCRQ already stores it, so an
asset moves between the three without a lookup table beyond the case.

## 1. Type: category and subcategory

| | OpenAEV | OpenCRQ | OpenCTI | XTM One |
| --- | --- | --- | --- | --- |
| Field | `asset_category`, `asset_subcategory` (enums, upper case) | `category_id`, `subcategory_id` (text, lower case) | none (`System` only; `identity_class` is free) | `category`, `subcategory` |
| Categories | 12: HOST, CONTAINER_WORKLOAD, CLOUD_RESOURCE, WEB_APPLICATION, NETWORK_DEVICE, MOBILE_DEVICE, IOT_OT_DEVICE, IDENTITY, SAAS_APPLICATION, AI_TARGET, SECURITY_PLATFORM, GENERIC_ASSET | 12: the same, lower case (`security_platform` rows are kept out of every CRQ reading: no technique, no family gap) | none | the 12 of OpenAEV, lower case |
| Subcategories | 80, each bound to one category | 80: OpenAEV's, lower case | none | the 80 of OpenAEV; a subcategory must belong to the row's category |
| Unclassified | GENERIC_ASSET | `generic_asset` (the to-classify bucket) | n/a | `generic_asset` (the default) |

Conversion: XTM One to OpenAEV is `upper()`; OpenAEV to XTM One is `lower()`. XTM One to OpenCRQ is identity,
`security_platform` and its subcategories included (OpenCRQ-Platform/opencrq#3152).

Source code (#1233, 22 Nov 2026): a 13th category, `source_code` "Source code" (a code repository, pipeline or
package the teams build and ship), with 5 subcategories: `code_repository` (a Git repository; its SBOM is attached
to it), `ci_cd_pipeline`, `package_registry`, `software_package` (a library or artifact the organization publishes)
and `code_other`. XTM One counts 13 categories and 85 subcategories. Not assets: a third-party dependency (it is the
software of the repository, section 9), and a GitHub organization or GitLab instance (`saas_application/saas_tenant`,
a host or a web application); container images, registries and IaC templates keep their category. The value is added
in OpenCRQ, OpenAEV and OpenCTI by their own pull requests: an import reads `SOURCE_CODE` as `source_code` as soon
as a product sends it, and `manage_openaev_asset` sends `GENERIC_ASSET` with no subcategory when the connected
OpenAEV refuses `SOURCE_CODE`, the exact category staying on the XTM One row. Nothing fails and nothing is lost.
The fallback runs only when the update itself sets `SOURCE_CODE` on an endpoint not already on it and OpenAEV
answers a 400 or 422 naming the category; any other error (a 5xx, a timeout, another field refused) is
answered as it is, so an endpoint is never downgraded by an unrelated failure.
The OpenAEV write tools read before they write (xtm-one #1702): `manage_openaev_asset`, `manage_openaev_asset_group`
and `manage_openaev_inject` `update` read the stored object and send it back with only the asked fields changed,
since OpenAEV's PUT replaces the whole object. An explicit `clear` list on the asset `update` unsets a field (`url`
alone on `bulk_update`; `bulk_update` sets `internet_facing` true or false with OpenAEV #9936, and an older
OpenAEV that refuses or drops it is answered as such, never as applied), and `get_openaev_asset` prints every field the write sets (category, subcategory,
criticality, internet-facing, URL, external reference), so a write can be read back.
OpenCTI to XTM One: a `System` is `generic_asset` until a person classifies it.

`ASSET_TAXONOMY` in `services/organization/profile.py` is the one copy in XTM One; the backend validates every row against it.

## 2. Exposure

| OpenAEV `asset_internet_facing` | OpenCRQ `exposure` | OpenCTI | XTM One `internet_facing` |
| --- | --- | --- | --- |
| `true` | `internet_facing` | none | `yes` |
| `false` | `internal` | none | `no` |
| `null` | `unknown` | none | `unknown` |

XTM One keeps the three-valued yes / no / unknown: it says "unknown" where OpenAEV has a null, which the
prioritization policy (`internet_exposure_required`) must tell apart from "no".

### 2.1 Reachability: the rule of the Exposed layer

The Exposed layer of the CTEM prioritization funnel keeps a vulnerability when it sits on a reachable
asset. `backend/app/services/asset_reachability.py` (`asset_reachability`) is the one implementation; the
rule is normative:

1. Exposed removes a vulnerability only when every asset it sits on is proven unreachable. In doubt it stays in.
2. A user endpoint is always reachable, whatever `internet_facing` says: category `host` with subcategory
   `workstation`, `laptop` or `thin_client`, and every `mobile_device` (`smartphone`, `tablet`); a legacy
   `endpoint` row is read as `host` / `workstation`. Users open email and browse the web on them: phishing,
   the browser and removable media reach them, and local privilege escalation is the second step of most
   intrusions.
3. `internet_facing` `yes` is reachable; `unknown` stays in, never filtered.
4. Only `internet_facing` `no` on an asset that is not a user endpoint (a server, a virtual machine, a network
   or OT device...) is unreachable, and only when nothing else marks it reachable: an asset group with
   `internet_facing` `yes` it belongs to makes it reachable.
5. "Internet-facing only" is the opt-in policy `internet_exposure_required` (off by default and in the
   recommended policy), never the meaning of Exposed. Turning it on drops the findings on user endpoints too.

| Asset | `internet_facing` | Verdict | Reason |
| --- | --- | --- | --- |
| host / laptop, workstation, thin_client; mobile_device | any | reachable | `endpoint` |
| any other | `yes` | reachable | `internet_facing_yes` |
| any other, in a group marked `yes` | `no` or `unknown` | reachable | `group_internet_facing` |
| any other | `unknown` | unknown (kept) | `unknown` |
| any other | `no` | unreachable | `proven_unreachable` |

The device inventory's part of the layer is read by `backend/app/services/inventory/exposed_products.py`: the
assets proven unreachable first, one row per asset from the fields the rule reads (`REACHABILITY_FIELDS`), then one
index probe per product that stops at its first installation elsewhere. Never join the installations to
`organization_assets.fields`: PostgreSQL unpacks that record once per installation, and the posture build then waits
for the statement timeout.

The layer is live when the counted vulnerabilities can be joined to the profile assets (an asset reference
matches a row on `source` and `external_id`, else on its name). The join (`_exposed_join` in
`metrics_collector.py`) reads OpenAEV's CVE findings (`/api/findings/search`, `finding_type` `cve`,
at most 2,000): each names the assets a CVE was found on. Exposed counts, through OpenCTI (the names under
the last live layer's filter), the layer's CVEs found on at least one asset not proven unreachable
(`unreachable_keys` gives the others); a CVE found on no asset is not exposed (#2268): rule 1 is about the
assets a vulnerability sits on, never a pass-through for one seen on none. The layer also carries
`observed`, the layer's CVEs found on any asset, so "on unreachable assets only" (observed minus exposed)
reads apart from "not observed on any asset" (the rest of the drop). When the join cannot be made
(OpenCTI or OpenAEV not connected, findings past the cap, a tailored layer too wide to carry a filter), the
layer is `not_available` with the reason `assets_not_linked` and the reachability split of the assets read
(`reachable`, `unreachable`, `unknown`, `endpoints`); it is `not_configured`, with the "Add your assets and
exposure" call to action, only when `assets_exposure` is empty.

An OpenAEV endpoint imported without a subcategory of its own takes the one its `endpoint_platform` names
(`PLATFORM_TAXONOMY` in `organization_context_import.py`): Windows and MacOS are `host` / `workstation` (user
endpoints, rule 2), Linux is `host` / `server`, iOS and Android are `mobile_device` / `smartphone`, Container
is `container_workload` / `container`; OpenAEV's own subcategory wins, and `internet_facing` keeps OpenAEV's
value. A subcategory read this way is a guess (OpenAEV says Windows for a Windows Server too): the record says so
(`subcategory_guessed`, #7380) and it gives way to a subcategory of the same category another source states, whatever
the ranks. One OpenAEV states keeps its rank, and an organization precedence for `subcategory` is followed as written.

The endpoint connectors (Intune, Defender, CrowdStrike, SentinelOne, Tanium, ServiceNow, Tenable, Qualys, Rapid7) read
a Linux system as `server` too. Their record says so with `server_from_os` (#7380) when nothing else in it shows a
server. That mark changes neither the subcategory shown nor its source, so reachability and scoping are as before: only
`openaev.agents_offline` reads it ([platform-health.md](platform-health.md) section 4.4).

The same endpoint carries its identity and OS for the asset store: `endpoint_platform` becomes `os_family`
through the Microsoft sources' `os_family` helper (Windows, macOS, Linux: the names Intune and Defender give, so
one machine reads one family whatever its source; `Unknown` and `Generic` give none), `asset_mac_addresses`
becomes the strong `mac` key and `asset_ips` the weak `ip` key. A MAC of a virtual interface (Docker bridge,
VMware, VirtualBox, Hyper-V, QEMU/KVM, Parallels, Xen) names no machine and is dropped by the normaliser. A row
with no hostname takes its name as hostname, so an OpenAEV endpoint named `lapt-0002` and the Intune device
`LAPT-0002` are one asset.

## 3. Criticality

| OpenAEV `asset_criticality` | OpenCRQ `criticality` | OpenCTI | XTM One asset `criticality` |
| --- | --- | --- | --- |
| UNKNOWN, LOW, MEDIUM, HIGH, VERY_HIGH | `unknown`, `low`, `medium`, `high`, `very_high` (declared, or derived by a rule: `reported_criticality_rule`) | none | `unknown`, `low`, `medium`, `high`, `very_high` |

The primary assets of the profile keep their own four-level scale (`low` .. `critical`), the business view;
an asset's criticality is the technical one and maps to OpenAEV as is. When an asset is pushed to a
primary-asset-driven tool, `critical` reads as `very_high`.

## 4. Owner

| OpenAEV | OpenCRQ | OpenCTI | XTM One |
| --- | --- | --- | --- |
| `asset_linked_person` (text) | `owner_id` (a platform user) and `linked_person` (text) | `createdBy` / `objectAssignee` (references) | `owner` (text) |

Conversion: XTM One `owner` to OpenAEV `asset_linked_person`. To OpenCRQ it is sent as `ownerName`: OpenCRQ resolves it
to one tenant member (email, then display name, exact and case-insensitive) and sets `owner_id` with
`owner_source = resolved`; no match or several matches leave `owner_id` unchanged, an owner a person set is never
replaced, and the text is kept in `linked_person`. The create and update tools say which of `resolved`, `unresolved`,
`ambiguous` or `kept_manual` OpenCRQ applied.

**Owner references (#5150, epic #5147).** In XTM One an owner is a user or a group of the platform, never text:
`organization_asset_owners` holds one row per owned asset (by its `canonical_key`) or asset group (by its id), with
`owner_user_id` or `owner_group_id` (a group is a team). The effective owner of an asset
(`services/inventory/asset_owners.effective_owners`) is the owner set on the asset, else the owner of its smallest
owned asset group (fewest assets, then the name; the owners of its other groups are contributors), else the instance
default case owner, else none. Primary assets never give an owner. The `owner` an endpoint manager or an EDR reports
(Intune's primary user, the account Defender saw) is the device user, never an owner. A source only suggests an owner
(`suggest_owner`): applied when its text is an active user's email or a platform group's name, else kept as an
unresolved text for an administrator to map, and never over an owner a person set. Migration `o5150assetown01`
converts the text owners of before as suggestions (unmatched ones listed as unresolved); the text columns stay until
the readers move to the references.

Reading and setting it: `POST /organization-context/assets/owners/effective` `{asset_ids}` (at most 500, any
inventory reader) answers each asset's effective owner with its origin (`asset`, `asset_group` with `via_group`,
`default`) and its contributors, each named (a person's full name and email, a team's name and member count);
`GET /organization-context/asset-groups/{id}/owner` answers the owner set on a group, and
`POST /organization-context/asset-groups/owners` `{group_ids}` (at most 500, any inventory reader) the owner set on
each group of a list page (`null` when none), which the Asset groups list shows, exports, sorts and searches (#5310):
the owner text a source synced on a group is a suggestion only, never shown as its owner. An administrator sets or clears
one with `PUT /organization-context/assets/{id}/owner` (the asset by its id) or
`PUT /organization-context/owners/{asset|asset_group}/{key}`, body `{user_id}` or `{group_id}` (empty clears). CTEM >
Inventory shows the effective owner and its origin in the Owner column and on the asset and asset group pages for
every reader; the administrator's Change opens a picker of teams then people, never free text. An owner set on the
asset also answers `fallback`, what the asset resolves to once it is removed (the inherited group owner, else the
default): the picker names that choice ("Use the inherited owner"), "No owner" only when nothing remains.
`GET /organization-context/assets/owners/unresolved` (administrators) lists the suggested texts no account or team
matched, each with the asset or group it names (`subject_id`, `subject_name`); the inventory Configuration page lists them
with a Set owner picker per row. The device user a source reports stays its own field (Device user) on the asset page.

## 5. Groups

| OpenAEV | OpenCRQ | OpenCTI | XTM One |
| --- | --- | --- | --- |
| `AssetGroup`: its own entity (`asset_group_name`, `_description`, `_external_reference`, tags), static members (`asset_group_assets`) or dynamic (`asset_group_dynamic_filter`) | asset groups per tenant (name, external reference), static members recording their source; a push sends `groups` (name, optional external reference) and replaces only its own memberships | none | `asset_groups`: its own list (name, description, environment, exposure, owner, tech stack, tags, source, external id); an asset joins one through `group` |

Before #11781 a group was a row of `assets_exposure` typed `asset_group`. A stored profile is upgraded on read:
each such row moves to `asset_groups` with every field it had; a nested `group` (OpenAEV has no nested groups) is
kept as the tag `group:<name>`. Dynamic groups are not modelled in XTM One: a sync from OpenAEV reads their members
as resolved at sync time.

**Outbound to OpenAEV (#1982 S1).** An outbound `asset_groups` sync to `openaev` makes OpenAEV follow the groups
XTM One owns (typed, CSV, API, agent rows; a group an OpenAEV sync wrote is skipped):

| XTM One `asset_groups` | OpenAEV `AssetGroupInput` |
| --- | --- |
| `name` | `asset_group_name` |
| `description` | `asset_group_description` |
| members (`group` field and `membership_rule`) | `asset_group_assets` (`PUT /api/asset_groups/{id}/assets`): the OpenAEV asset id of each member, the member's own `external_id` when an OpenAEV sync wrote it, else the OpenAEV record of the same name; a member with no OpenAEV counterpart is reported (`unlinked_members`), never created as an endpoint |
| (not mastered) | `asset_group_tags`, `asset_group_dynamic_filter`: read before the write and sent back as OpenAEV holds them, since its PUT replaces the whole object (#1702) |

Only the groups the sync created (`outbound_ids`, keyed on the group name) are updated or deleted; a group leaving
the sync's filters (the import step's keys read on the XTM One row: `tags`, `search`, `source`, and on assets
`category`, `subcategory`, `criticality`, `internet_facing`, `environment`, `platform`) is deleted from OpenAEV only
when this sync created it. The same filters select the AI target assets an outbound `assets` sync pushes (section 7).

**Changing a sync's filters (#1982 S2).** `POST /api/v1/organization-context/syncs/{sync_id}/preview` takes the
settings the Edit dialog would save (`filters`, `batch_type`, `remove_gone`, `excluded_external_ids`) and answers
what the next run would do with them, nothing written: inbound, the rows that enter, are updated, leave (rows this
sync wrote, removed only with `remove_gone`, plus excluded ids) and are kept (another writer wrote them); outbound,
the platform rows the run would create, update and delete (only rows in `outbound_ids`). It reads with the calling
administrator's token, the one saving then makes the runs read with.

## 6. Tags, environment, external id, platform

| Concept | OpenAEV | OpenCRQ | OpenCTI | XTM One |
| --- | --- | --- | --- | --- |
| Tags | `asset_tags` (tag entities) | `supporting_asset_tags` with their origin (`tag_sources`: a person, OpenAEV, XTM One) | `objectLabel` | `tags` (names) |
| Environment | none (a tag by convention) | none | none | `environment` (production, staging, development, test, other); pushed to OpenAEV as the tag `env:<value>` |
| External id | `asset_external_reference` | `external_reference`, and per source `source_asset_id` | `externalReferences` | `external_id`, with `source` naming the origin |
| Tech stack | none on the asset (Endpoint: `endpoint_platform`, `endpoint_arch`, `endpoint_is_eol`) | endpoint facts: `operating_system`, `os_version`, `platform`, `arch`, `is_eol` | none | `products` (product names of the organization's software) |
| Network | `asset_hostname`, `asset_ips`, `asset_mac_addresses`, `asset_seen_ip`, `asset_url` | endpoint facts: `hostname`, `ip_addresses`, `mac_addresses`, `seen_ip`; `url` | none | none (the profile names assets, it is not an inventory) |
| Cloud | `asset_cloud_provider`, `asset_cloud_native_type`, `asset_cloud_region` | `cloud_provider`, `cloud_native_type`, `cloud_region` | none | none |

## 7. AI targets

Since #1501 an AI target is an asset of category `ai_target`, as in OpenAEV: subcategory `llm_model`,
`ai_agent`, `mcp_server` or `rag_pipeline`, with the `ai_target_provider`, `ai_target_endpoint`,
`ai_target_model` and `ai_target_modality` fields on `AssetEntry`. It lives in `assets_exposure`, merged and
identified like any asset; the profile has no AI list, no field, category, import section or sync scope of its own
(#1844, no alias).

- **Stored profiles**: the Alembic data migration `r1844noaisys01` turned every remaining profile `ai_systems`
  row into an `ai_target` asset (kind `agent` -> `ai_agent`, `model_api` -> `llm_model`, `assistant` and
  `embedded` keep no subcategory and carry the tag `ai_kind:<kind>`; exposure `public` -> internet facing, every
  exposure kept as the tag `exposure:<value>`; `openaev_asset_id` becomes source `openaev` with that
  `external_id`, so the OpenAEV record merges instead of duplicating), then dropped the key, with its syncs,
  drafts and locks.
- **Sync with OpenAEV**: the assets import reads `/api/ai_targets/search` beside the endpoints; the outbound
  assets sync creates and updates XTM One-owned AI target assets through `/api/ai_targets`, deletes only what it
  created, and never writes a row an OpenAEV inbound sync owns.
- **Agents** read them with `search_assets(category=["ai_target"])`;
  the fleet prerequisite is `profile:ai_targets`.
- **CTEM > Inventory**: no AI tab; the Assets tab filtered on category `ai_target`.

## 8. OpenCTI Systems

OpenCTI models an asset as `System` (an Identity). Since OpenCTI-Platform/opencti#19943 a System carries the
OpenAEV taxonomy: `x_opencti_system_category` (vocabulary `system_category_ov`), `x_opencti_system_subcategory`
(`system_subcategory_ov`, its category named in each entry's description), `x_opencti_criticality`,
`x_opencti_internet_facing` (yes, no, unknown), `x_opencti_environment`, `x_opencti_owner` and
`x_opencti_platform`. It still has no group, no network or cloud facts and no endpoint facts.

The import of Settings > Organization (`backend/app/integrations/providers/opencti/systems.py`,
`opencti_system`) maps a System as follows:

| Profile field | OpenCTI attribute | Fallback |
|---|---|---|
| name | `name` | |
| category, subcategory | `x_opencti_system_category`, `x_opencti_system_subcategory` (a subcategory alone gives its category; one of another category is dropped) | the batch type the administrator picks |
| criticality | `x_opencti_criticality` | `unknown` |
| internet_facing | `x_opencti_internet_facing` | `unknown` |
| environment | `x_opencti_environment` (a value outside the profile's list becomes `other`) | empty |
| owner | `x_opencti_owner` | `createdBy.name` |
| tags | `objectLabel`, plus `platform:<x_opencti_platform>` and `marking:<definition>` per marking | |
| external_id | `id` | |

An OpenCTI without these attributes (checked by introspection of the `System` type) is read with the base
query, its taxonomy filters are dropped, and every System takes the batch type with exposure and
criticality `unknown`.

Re-import is keyed on source and `external_id`: a row this source wrote is updated, a row typed by hand
(`manual`, `csv`, `api`) is never overwritten, and a row this source wrote that the read no longer returns
is reported as gone, kept unless the administrator removes it. A truncated or failed read removes nothing.

An asset record a sync keeps is marked when a complete read of that sync comes back without it (#6723):
`organization_asset_records.missing_since` is the first such read. Only the records the sync wrote itself
(`sync_id`) are marked, the rule of its removals: a record of another sync of the same source, of an import or
of a person never is. Any read that returns the record clears the mark, which stays on the record through a
rebuild or a merge of its asset. Marking is no edit: no row version, no change log entry. The run's result and
its history entry carry the number of records newly marked (`missing`), so a changed filter or a lost permission
shows as a sudden number. The mark removes and closes nothing by itself: a CTEM patch case reads it to say that a
Windows build is an old reading (`ctem-cases.md`).

### The import runs in the background

The import dialog starts a job (`POST /organization-context/import/jobs`,
`backend/app/services/inventory/import_jobs.py`) and closes at once. The job holds one Redis record per
section and source (a second start answers the running one), runs `apply_import` (the save
`POST /import/apply` still runs inline for short reads) on the worker, or in the web process when it holds the
background work, under a hard timeout of 30 minutes, and writes its progress (`import_progress`: the phase,
pages and rows a reader ticks) every few seconds. `GET /organization-context/import/jobs` lists the jobs of the
last day; Sources and syncs draws each one on its source row (running with its progress, done with its
counts, failed with its reason and Retry). A job whose run lock lapsed (a worker that died) reads as failed.
The person who started it gets a bell notification at the end. The Microsoft pager ends a read whose next
page link repeats a page already read, instead of reading it forever.

### First and last seen (#7460)

`asset_identity.seen_span` is the one rule: first seen is the earliest `first_seen` of the asset's records, last seen the
latest `last_seen`, both the source's own dates. No source date means none (`null`, said on the asset page): the import
date never stands in. `GET /inventory/assets` answers both per asset and sorts on them (`sort`, `order`; no date last).
The sources that give a first seen date: Defender (`firstSeen`), CrowdStrike (`first_seen`), Tanium (`eidFirstSeen`),
ServiceNow (`first_discovered`), runZero (`first_seen`), Tenable (`first_seen`), Qualys (`FIRST_FOUND_DATE`) and OpenCRQ.
An enrolment, registration or creation date (Intune, SentinelOne, a repository, a cloud resource) is not a sighting and
is not read as one.

### Outbound to OpenCRQ (#4230)

An outbound `assets` sync to `opencrq` (`backend/app/services/inventory/outbound_opencrq.py`)
pushes one OpenCRQ supporting asset per merged XTM One asset, keyed in `outbound_ids` on the XTM One asset id
(a rename updates the same OpenCRQ asset). Mapping: name, category / subcategory (the taxonomy is OpenCRQ's),
criticality and exposure (`unknown` never sent), owner, URL, tags, group, and `properties` with every identity key
the merged records hold (hostname, FQDN, cloud resource id, directory device id, hardware UUID, MAC, IP, AI
endpoint URL). The OS name and version (`operatingSystem`, `osVersion`) go with them when the connected OpenCRQ
declares the fields in its push input (`served_features`, OpenCRQ #1044), each the value the field precedence below
picks among the non-OpenCRQ records; without the declaration, or without a known version, they are left out. The
findings push sends the same two values: OpenCRQ writes the block whole, so omitting them would erase the version.
`firstSeenAt` and `lastSeenAt` (#7460, OpenCRQ #1097) follow the same rule in both pushes: sent only when declared, the
earliest first seen and the latest last seen of the non-OpenCRQ records (`asset_identity.seen_span`), ISO 8601 with its
zone; an unreadable date is left out, since OpenCRQ refuses the whole batch on it. Read back, a supporting asset takes its
dates from OpenCRQ's other sources only (`supporting_assets.own_sightings`), never from the source keyed `xtm_one:<id>`:
a date XTM One pushed is no new sighting and never keeps a gone asset alive.
A merged asset whose only source is `opencrq` (the inbound side, #4193) is never pushed back.

Deduplication: the write goes through `supportingAssets.upsertPushedAssets` (OpenCRQ #669), which resolves each
asset with OpenCRQ's identity matcher and answers the canonical id. Each pushed asset names in `sameAs` the connector
records behind it (`source`, `external_id` of every non-OpenCRQ record): XTM One reads the same OpenAEV assets OpenCRQ's
connector reads, so OpenCRQ joins the asset holding that record before any matcher tier (OpenCRQ #767). A run on an
OpenCRQ that does not serve the push taking `sameAs` (or its withdrawal `supportingAssets.withdrawPushedAssets`) is
refused and writes nothing, never falling back to `createSupportingAsset`. Before any create the planner also links a
new asset to the OpenCRQ asset holding one of its connector records, else to the one a strong identity key (hostname
/ FQDN, cloud resource id, device id, hardware UUID, normalised URL) names exactly; a name alone never links. An asset leaving XTM One or the filters withdraws XTM One's observation only.

Merged ids (OpenCRQ #769): OpenCRQ's dedupe folds a copy into its survivor and moves XTM One's observation with it.
Before it plans, a run reads `supportingAssets.resolvePushedAssets` (when served) for every stored id, in batches whose
encoded GET query stays under `RESOLVE_QUERY_BUDGET` characters (#5223: 200 ids in one query overran the ingress request
line, HTTP 414), and re-points one
OpenCRQ merged away to the asset now holding the observation (`repointed` in the plan); a stored id OpenCRQ no longer
holds with no redirect is dropped (`missing_targets`) and the asset is matched again (`linked` or `create`), never
updated on the id gone. `run_organization_sync` with `preview` and `page` 1 and on names every row of each plan list,
500 a page, with `next_page`; without `page` it samples 20.

### Outbound to OpenCTI (#1982 S3)

An outbound `assets` sync to `opencti` (`backend/app/services/inventory/outbound_opencti.py`)
writes the STIX model OpenCTI's own rule `vulnerability_software_to_system` reads, so a vulnerability OpenCTI
knows on a software reaches the systems that run it:

| XTM One | OpenCTI | Written |
|---|---|---|
| asset | `System` (Identity) | `name`; with the #19943 taxonomy: category, subcategory, criticality, internet facing, environment, owner, platform (`os_family`); `unknown` and empty values never written |
| software installed (asset store, else the row's `products`) | `Software` observable (STIX 2.1 SCO) | `name` (product), `vendor`, `version`, `cpe`; one per vendor, product and version |
| installation | `uses` relationship, System to Software | |
| asset group | not written | OpenCTI has no group of Systems yet |

Only what the sync created is touched (`outbound_ids`: `system:<name>`, `software:<vendor>|<product>|<version>`,
`uses:<name>|<software>`); a System OpenCTI's connectors wrote is never updated or deleted, an asset whose
source is `opencti` is never pushed back. The outbound filters select the assets; an asset leaving them has its
System deleted (its relationships with it). A Software observable is never deleted, OpenCTI deduplicating
observables on their STIX id: a software no asset runs any more loses its `uses` relationships and leaves the
keys. An object deleted in OpenCTI is forgotten and created again on the next run. When the assets the filters
select hold more than 5,000 installations, the run writes nothing and says so (only the selected
assets' installations are counted, so narrowing the filters lowers the count).

**No direct write (#4648).** The run never calls a knowledge mutation. XTM One registers itself on the OpenCTI
as an `EXTERNAL_IMPORT` connector named `XTM One` (`registerConnector`, one connector id per XTM One instance,
derived from the Instance ID), opens one work per run (`workAdd`) and sends STIX 2.1 bundles through
`stixBundlePush(connectorId, bundle, work_id)`; OpenCTI's workers ingest them from the connector's queue. Every
object carries the deterministic STIX id OpenCTI derives itself (System: name lower-cased and `identity_class`;
Software: name lower-cased, cpe, swid, vendor, version; `uses`: type, source and target), so a re-sent object
updates the one in place and a Software merges with the one a connector reports. A deletion is the object with
OpenCTI's extension `opencti_operation: delete`, sent after the upserts. `outbound_ids` holds the STIX ids; an
internal id an earlier run stored is replaced by its object's `standard_id` at the next read. An OpenCTI without
the connector API answers "not supported".

**Bundles (#5270).** A bundle holds at most 300 objects and 512 KB, and is self-contained: a relationship or a
Note travels with the System, Vulnerability, Software and author it points at, copied into each bundle that needs
them (an upsert on the standard id, never a duplicate). Measured on 1,000 Systems with 19 CVEs each (19,000
findings, about 580 bytes each): 72 bundles of at most 160 KB instead of 5 of 2.8 MB. A `stixBundlePush` gets a
120 s timeout (reads keep 30 s) and is sent once more after 5 s on a timeout or a 5xx. A bundle that still fails
never stops the others: the keys of the objects it alone carried go back to their value before the run, so the
next run plans them again, and the destination counts the findings of the failed bundles as rejected, the others
as pushed. The destination's last run carries `error_kind` (`timeout`, `overload`, `auth`, `connection`,
`other`), `bundles_total`, `bundles_failed`, `bundle_errors` (`{bundle, error, at}`, the first 20) and `volume`
(objects, bytes, findings by source and by kind); only `auth` and `connection` point at the integration's Base URL
and token.

**Findings (#4648).** With the sync filter `push_findings: true` the same run sends the open
vulnerability findings (`exposure_findings`, kind `vulnerability`, a CVE key) of the Systems it pushes: a
Vulnerability (standard id from the CVE name) and a `has` from the System, both with `created_by_ref` the
`XTM One` organization identity (the loop guard's author name, so OpenCTI never sends them back as a signal),
the marking definitions of the filter `markings` (STIX ids) and, on the `has`, the external reference `xtm-one`
with the CVE, the source and the finding's link. A finding is matched to a System by its asset key or one of its
identity keys. A fixed or gone finding, or the push turned off, withdraws the `has` this sync created through a
delete operation; the Vulnerability is shared and never deleted; a deleted System takes its `has` with it.

**Deletions (#7292).** A relationship is deleted with its type, `source_ref` and `target_ref`, read from OpenCTI:
its bundle splitters raise on a relationship without them (the whole bundle is lost) or drop it.
`stixBundlePush` accepts a bundle before anything is applied, so a deleted object keeps its key, with a mark
`deletion:<times sent>|<key>`, until a later read no longer finds it. The run tells apart `deletions.sent`,
`confirmed` and `refused` (sent 3 times or more and still there): a refused one is the error of the inventory
push, and of the health check `xtm_one.distribution_destination` for the findings push. An object wanted again
while its deletion waits is sent again, after that deletion.

Only what XTM One alone wrote is deleted (`outbound_opencti_deletions.py`, `ours_alone`): OpenCTI merges two
writers of one relationship, so a creator other than the integration's current user, another author, an external
reference of another source or an inferred relationship keeps it, and a System that carries such a relationship is
kept too. An object someone else wrote before the first push is marked `shared:<key>` for as long as it exists. A
kept object loses its key and is counted (`kept_shared`).

The findings closed before #7292 left objects without a key. After a whole read, the findings push rebuilds
their ids from the closed findings the store holds (`exposure_findings_opencti_orphans.py`), 120 s a run, from the
cursor kept in the run's `distribution.orphans`, once. It withdraws those with XTM One's own mark and counts the
others as `left`. A `uses` pushed before #7292 carries no author: one no key tracks is left and counted
(`untracked_uses`).

## 9. One thing across sources (#1178)

`backend/app/services/inventory/asset_identity.py` is the pure rule (no I/O, no model call) that turns the
records several sources hold on one thing into one canonical thing; the store of the next slices persists it.

- Identity: strong keys in a configurable order (`DEFAULT_KEY_ORDER`: serial, cloud resource id, repository,
  device id, MAC, FQDN, hostname), each normalised (placeholder serials and null MACs dropped; a hostname drops apostrophes of
  every kind and spells blanks and underscores as hyphens, so the device name `Amani’s MacBook Pro` an endpoint
  manager sends and the hostname `Amanis-MacBook-Pro` macOS derives from it are one key). An IP address is weak: it never
  merges, it is answered as a possible match. No merge when one source holds two ids, when a higher-ranked key
  differs on both sides, or when an administrator split the pair; an administrator's merge wins over the keys.
  A MAC address merges on a shared value but never vetoes (`MERGE_ONLY_KINDS`, #4229): each source sees its own
  subset of a machine's adapters, so two MAC lists with nothing in common do not split a host matched on its
  hostname. A strong-key match a higher-ranked key refused (two serials under one hostname) is kept as a possible
  match of that kind (`{kind: "hostname", value, with}`) on both assets, so an administrator can merge the pair.
  A shared serial, device id or MAC address (`MACHINE_KINDS`) is kept as a possible match whatever refused the
  merge (#6616), with `reason: "same_source"` when one source lists both assets under different ids (a renamed or
  re-enrolled laptop); a hostname refused for that reason alone is not, since a name proves no machine. The matches
  of a value are chosen among all its holders once the groups are final, at most `MAX_VALUE_MATCHES` (10) per asset
  and value, the assets sharing a name first: a VPN client's fixed MAC address sits on every laptop. A pair an
  administrator split is never a possible match, on a key, a name or an IP address, and neither is the null device
  id an unjoined Entra device answers (`NO_DEVICE_IDS`).
  The answer does not depend on the order of the records and says why (`merged on serial`).
- A website and a device are two things unless more than a short name says otherwise (#7272): a record of category
  `web_application` joins a record of any other category on a shared FQDN or a stronger key, never on the hostname
  key, which is only the first label of the website's address (`dell` and `dell.apps.example.io`). Both assets name
  the other as a possible match of kind `hostname`, at most `MAX_VALUE_MATCHES` each, never two that one source
  lists. The category read is the one the record itself states, never the merged asset's; `generic_asset`, which
  the inventory writes when a source states none, says nothing, so such a record still joins either side, a device
  before a website. A short name both kinds share is matched among the other records first and among its websites
  next, so the answer never depends on whether a source's name sorts before the website's. Between machines nothing
  changed: a computer known by its short name alone joins the first machine of that name by source and id, and the
  others are possible matches. Known limit: a server listed as `kibana` and its site `kibana.example.com` are two
  assets until a source gives the server's FQDN or an administrator merges them.
- A dot does not make a domain (`split_host_name`, #7272): a name is read as a first label and a domain only when it
  is a host name. A display name such as `sam.doe_AndroidForWork_11/2/2026` has no hostname key, so the device is
  never taken for the one named `sam`. The endpoint, scanner and cloud imports split names with the same function.
  An open case whose stored gate decision matched such a device on that piece of its name stops listing it at the
  next view build (`primary_assets.without_misread_names`).
- One computer its EDR recorded again (#6627): the one case where two ids of one source are one thing. All the
  records of an EDR with the same device id are compared together (`replacement_chain`); when each one's last report
  is at or before the next one's first, they are one asset. A missing date or any overlap (two live clones of an
  image) joins nothing and the possible match stays. The chain brings along every record of any source with that
  exact device id, and the OpenAEV assets whose `asset_external_reference` (`edr_reference`, a link and never a
  merge key) is the machine id of one of its EDR records; nothing joins on a name, a MAC address or a serial alone.
  An administrator's split of any two of them, or two different serials or cloud resource ids, refuses the whole
  chain, and so does another EDR that lists the id more than once without following the rule. It needs the first-seen
  date: Defender (`firstSeen`) is covered; CrowdStrike, SentinelOne and Tanium store none, so nothing joins there.
  A chain has no bound of its own: a computer re-enrolled ten times is one asset of ten EDR records. Known limit:
  two machines used one after the other with the same device id and no known serial are joined; an administrator's
  split parts them.
- A replaced record (`replaced_refs`: an EDR record another of the same asset followed, and the OpenAEV asset that
  references it, after an administrator's merge too) is history: it gives a field only when no current record knows
  it, never its state (`STATE_FIELDS`), and its software, the list its source wrote for it and its findings are left
  out of the asset (an SBOM or a person's list anchored on it stays). `organization_asset_sources.fields` says
  `replaced`. It raises no `stale_asset`: only the current record can be stale.
- When assets join or part (`_follow_moves`), the owner a person set and the findings follow the records: the asset
  that keeps its key keeps its own owner, else takes the other's, and a later split gives it back. Links to primary
  assets, decisions and SBOMs sit on the records. An open sensor gap of an asset that is gone is judged on the asset
  its record is in now, and a case opened on the name of a replaced record finds the joined asset by that name
  (`case_assets.lookup_names`).
- The all-zero device id is dropped by the normaliser for every source (#6627), so it never merges two records.
- A record's own id is not a device id (`OWN_RECORD_ID`, #7442). For some devices Intune answers its own record id in
  `azureADDeviceId`, where the Entra device id belongs, and the value spreads to what copies it. A device id equal to
  the id of a record (`own_record_ids`: any source but a person, a file or the API, whose ids are chosen by hand) is
  held as `own_record_id` instead: the record and its copies stay one thing, and it never refuses a match. The
  Entra id of that thing is then unknown, so a match two different device ids used to refuse asks for more
  (`unproven`): the shared FQDN or hostname has to name a single device (no source lists two, and no key, split or
  category tells two of its holders apart), and a shared MAC address also needs a common host name (a dock lends its
  address, #5617). Without that proof the assets stay apart, each a possible match of the other. Every other match is
  unchanged, a record given no device id at all included.
  The answer is computed from the records alone, so the order of the syncs never matters: when a second device of the
  name appears, the pair parts again and becomes a possible match; an administrator's merge keeps it whatever comes.
  The connector writes the id in the record's `own_record_id`; a record stored before is read the same way. The keys
  table holds it under the kind `own_record_id` (`asset_records._settle_own_ids`), so a reader of the `device_id`
  keys never sees it. Records of such an asset share no device id: `live_devices` reads the newest record of the asset
  and of the other assets holding a copy of that record (`computers.assets_by_own_id`, #7449: a source listing several
  copies keeps them on several assets),
  so a computer silent in one source and seen by another is not stale. `ctem/assets/computers.py` (#7440) asks the same
  question (`device_id_unknown`): a MAC address never makes one computer of two assets when one id is unknown,
  and the own id makes one computer of the assets of the record and of its copies, unless a person split them or their
  serial numbers, cloud resource ids or device ids differ (#7449). A copy
  is no second machine of its source next to a record of its own (`_copy_refs`): a platform fed with both assets of the
  computer lists two, and they join.
  Known limits: a source that lists the computer twice by itself (an old EDR record under another device id) holds two
  devices of the name, so the pair stays apart; a copy whose record left the inventory is a device id again.
- Code repositories (#1554): a row of category `source_code` and subcategory `code_repository` is keyed
  `repository`, `host/owner/repo` (GitLab `host/group/subgroup/project`) read from its URL, else from a name shaped
  `owner/repo` (read on github.com, the only host guessed, and only for two segments), lower-cased with `.git`,
  scheme, `www.` and web sub-pages dropped. OpenAEV's `OpenCTI-Platform/opencti` and GitHub's repository are one
  asset (`merged on repository`); a row of any other category never carries the key, and two repositories with
  different numeric ids (`cloud_resource_id`, ranked above) never merge on the path. Its `last_seen` is the day of
  the GitHub or GitLab sync run that read it, never its last push (`pushed_at`, `last_activity_at`), which is the
  `last-activity:<day>` tag: a quiet repository is not an unseen one, so `stale_asset` (path 6) fires only when the
  sync stops reporting it; a complete daily pass closes the open `stale_asset` cases of repositories seen again
  through the case re-scope, limited to the `github` and `gitlab` records (#4210).
- Fields: each field keeps every source's value; the value shown follows a per-field precedence of source classes
  (`DEFAULT_PRECEDENCE`: endpoint manager and EDR for OS and software, OpenCRQ for criticality, OpenAEV for
  exposure, except a `code_repository`, whose `internet_facing` and `status` come from its source control system
  first, `SUBCATEGORY_PRECEDENCE`, #2703), customisable (an organization precedence wins over both); `unknown`
  never wins over a known value; local fields come from hand sources only. A criticality OpenCRQ derives (#7321,
  section 10) is not a statement: the declared and typed levels are settled first, then the derived one is shown
  only when it is strictly higher and a person's level did not settle it (`_raising_record`), so it never lowers
  another source's, and a person's level that OpenCRQ's declared one outranks never hides it (#7355); the field then
  carries `derived` (`declared`, `criterion`, `primary_assets`, `primary_assets_total`). An organization precedence
  for `criticality` is followed as written, derived or not. The defaults are built from the places
  of the classes (`CLASS_RANKS`) and the rank a source declares per field in `inventory/source_catalog.py`
  (`InventorySource.ranks`, 1 the most trusted), which also declares its class, its name, its record pages and what
  is pushed to it (#6761).
- What a person types on a synced record (#7355). `platform_import.person_fields(section)` is the one list of the
  fields a person may set on a synced row: those its source never sends (`SOURCED_FIELDS`) and, on an asset, its
  `criticality` and its `tags`. `GET /api/v1/inventory/editable-fields` serves it to the page (the form and the bulk
  edit hold no copy) and `_synced_change` refuses every other field (422, with the source and the field).
  `inventory/person_values.py` keeps the typed level and the added tags in the row's `set_by_person`, beside the level
  the source sends (`source_criticality`, `source_derived`): `typed` on a hand write, `keep` on every sync, whose
  `unknown` therefore never erases them. The row's own `criticality` is the one the precedence picks between the two,
  so every reader of a row sees the level that applies; `resolve_fields` weighs the typed value as a record of the
  hand class (`_person_apart`). `unknown` typed gives the source's level back; a tag the source sends stays.
- What an agent changes on a synced record for an administrator (#7561). `upsert_inventory_rows` is a partial update of
  a stored record: a field not sent stays, a field sent empty is emptied, and the preview and the answer list the fields
  that change (`changes`). On a record a sync owns (`sync_id` set), a row that changes only `person_fields("assets")` is
  written through `update_records` with the origin `agent`, a hand write: tags and criticality go to `set_by_person` and
  outlive the syncs. A row that changes anything else is the source's own (origin `agent:<source>`), and `until` says the
  next sync writes over it. Raw platform rows (`rows_format`), new records and records no sync owns are the source's too,
  never a person's. The change log names both: `agent:<name> for <user id>`.
- A tag an agent wrote as the source's (before #7561, or in a row of the source) is told from the source's by the change
  log alone (`asset_records.agent_tags`: the newest change that added it has an `agent:` origin). A write that names the
  tags makes it the person's when it is sent, and removes it when it is not; nothing is rewritten in bulk.
- The lifecycle tags (`inventory/lifecycle.py`: `archived`, `decommissioned`, `retired`). An asset whose every record
  carries one reaches a primary asset by its own name alone (`PrimaryAssetIndex.ended`): the products it ran put no
  signal about another asset in scope. Nothing lifts a mark: when a source sees the asset after a person or an agent
  marked it, the asset detail (`GET /inventory/assets/{id}`, `get_asset`) carries `seen_after_mark` with the tags, both
  dates and the source.
- Software: one entry per vendor, product and version across sources, with first and last seen; an unknown
  version is `unknown`, never empty.
- Endpoint sources (`organization_context_microsoft`): Microsoft Intune (Graph v1.0 `managedDevices`, and beta
  `managedDevices/{id}/detectedApps`: v1.0 has no such relationship and answers 400; permission `DeviceManagementManagedDevices.Read.All`) and Microsoft Defender for Endpoint
  (`/api/machines` and `SoftwareInventoryByMachine`, `Machine.Read.All` and `Software.Read.All`; with the opt-in
  `include_owner` filter (#4911) `/api/machines/{id}/logonusers` per machine, `User.Read.All`, `MAX_OWNER_READS`
  machines at most, the owner ranked last in `DEFAULT_PRECEDENCE` so an Intune primary user wins, an empty owner
  tagged `owner:none_seen` or `owner:unread`) feed the
  `assets` section like any import source, scheduled through the section syncs. A device row carries its
  identity keys (serial, Entra device id, hostname, FQDN, MAC, IP), its OS and its last-seen date; its software
  is stored as a document anchored on that row (`replace_endpoint_software`, `document_key` the source, replaced
  at every run, removed with the device on a complete read), so it ranks by the source's class: `intune` is
  `mdm`, `defender` is `edr` (`BUILTIN_SOURCE_CLASSES`). Reads are paged, a 429 or 503 is waited out with its
  `Retry-After` (bounded), and a refused permission is answered with the permission to grant. A software read
  that fails while devices sync is said in the sync's run status (`software_unread`, the first names in
  `software_unread_names`, `software_error`), never a silent zero. An Intune device still throttled after its
  waits is read again in a slower second pass, back at the end of the queue each time it is throttled, until
  `_APP_RETRY_BUDGET_S` is spent (#6836); a device left then is unread, keeps its stored software, and the whole
  sync is retried within the hour. A Defender
  read without the software permission still syncs the machines.
- Software: built from asset software (Software entities, section 9.3), one item per vendor and product with the
  versions seen and the assets running each; typed SaaS and cloud rows stay, without versions. The CPE comes
  from an administrator's override (kept across syncs), else a source that reported it, else a dictionary
  lookup with its confidence, else `unresolved`: never guessed.
- Sections: asset groups (external reference, then name) and the name-keyed sections (tech stack on CPE then
  vendor and product, primary assets, PIRs, tracked organizations) use the same matching.
- Settings: the profile part `asset_identity` (`AssetIdentity`, an `EXPOSURE_FIELDS` part, never dumped into the
  always-on block) holds the organization's `key_order` (strong keys, most reliable first; a key left out never
  merges; empty: `DEFAULT_KEY_ORDER`) and `precedence` (field to sources or source classes in order, `*` any
  other; a field left out keeps `DEFAULT_PRECEDENCE`). Saved with the profile (administrators,
  `PUT /organization-context`); every rebuild of the store reads it (`organization_asset_store.identity_settings`;
  a stored value that no longer parses keeps the defaults). `GET /organization-context/assets/identity` (any
  signed-in user) answers the saved settings, the defaults and the effective order and precedence, for the
  Sources panel.

### 9.1 The store (S2)

`backend/app/models/organization_asset.py` keeps the engine's answer per organization, so the asset list is no
longer bound by the profile JSON (5,000 rows) and an asset can carry hundreds of software entries:

| Table | One row per | Unique | Index |
|---|---|---|---|
| `organization_assets` | canonical asset: name shown, `fields` (value, source, every source's value), `merged_on`, `possible_matches`, `profile_version` | `(organization_id, canonical_key)` | `(organization_id, name_key)` for the list and its search |
| `organization_asset_sources` | source record: source, its id there, identifiers, fields, last seen | `(organization_id, source, external_id)` | `asset_id` |
| `organization_asset_software` | vendor, product, version on an asset (`unknown` when no source knows it), CPE, PURL, install date, first and last seen, sources | `(asset_id, vendor_key, product_key, version)` | `(organization_id, product_key, version)` for "assets of a software" |

The migration (`o1178assets01`) creates the tables and backfills nothing. `organization_asset_store.ensure_built`
builds an organization's store from its current profile on the first read and rebuilds it when a newer profile
version is saved (one advisory lock per organization, so two first reads build once). An asset whose canonical key
is unchanged keeps its id across rebuilds, so an id read from the API stays valid after an unrelated save. The
profile stays the source of the rows and the store is its canonical view (S3: refreshed at every save, 9.2).

Read API (any signed-in user, primary organization, every list paginated, `limit` at most 200):

- `GET /api/v1/organization-context/assets?q=&offset=&limit=`: canonical assets by name, each with its sources and
  software count.
- `GET /api/v1/organization-context/assets/{id}?software_offset=&software_limit=&software_q=`: one asset, each field with the
  source that set it and every source's value, the merge explanation, its records and a page of its software;
  `software_q` (#4040) keeps the software whose vendor, product, version or purl holds it (case-insensitive) and
  `software.total` counts the matches. Each record carries `url` (#4299, `services/inventory/asset_links.py`): its
  page in the product it came from, the URL the source sent (`fields.url`, a repository's web URL) first, else the
  product's route from the module's registered `platform_url` (OpenCTI `/dashboard/id/{id}`, OpenAEV
  `/admin/assets/{id}`, OpenCRQ `/{tenantId}/assets/{id}` #4659) or the portal device page (Intune admin center,
  Defender portal `machines/v2/{id}`); `null` when no reliable address is known, never a guessed one. An OpenCRQ
  record (`opencrq`, legacy `opengrc`) needs its tenant: the one the OpenCRQ syncs name in `filters.tenant_id` when
  they name exactly one, else the sole tenant the reader's OpenCRQ connection reaches (`opencrq_tenant`); several
  tenants or none, no link. Its `fields.url` is the supporting asset's own address, never its OpenCRQ page. The
  frontend pivot `modulePivotUrl("opencrq", base, id, "asset", tenant)` builds the same route.
- `GET /api/v1/organization-context/assets/by-software?product=&vendor=&version=`: the assets running a software,
  with the version each runs.
- `POST /api/v1/organization-context/assets/lookup` `{keys: [...]}` (at most 200): the cross-product pivot of
  OpenCTI, OpenAEV and OpenCRQ (contract v3, the XTM One emblem). Each key is read as an FQDN and its hostname, a
  hostname, a MAC or an IP address (never a serial or a cloud id), normalised as the identity engine compares them,
  and matched against every source record of the primary organization, then the asset's name. A key of the form
  `<source>:<external id>` (`openaev:<asset id>`) is a source reference: it is matched exactly on the source and
  external id of the records and, when found, wins over every weak reading of the same key, so a product that
  imported the same OpenAEV asset finds it whatever its name or addresses. The readings are ranked, never
  unioned (#2803, `organization_asset_store.MATCH_TIERS`): source reference or record id, then exact FQDN, exact
  asset name, hostname, IP, MAC; the first tier holding an asset answers. A key that is an FQDN never falls back to
  its bare first label (`kibana.b.example.com` never answers `kibana.a.example.com`): no asset holding the FQDN or
  that name leaves it unanswered, and the inventory tool `lookup_assets` lists the hostname's assets under
  `possible_matches` only. The answer holds one item per key found:
  `{key, id, name, category, criticality, internet_facing, owner, matches, match_kind, ambiguous, url}`, `url` the
  asset's page `/ctem/inventory/assets/{id}`, `matches` the number of assets of the answering tier (the first by
  name answers), `ambiguous` true when it is more than one. `get_asset` answers the same `match_kind` (`id` for an
  asset id or prefix) and `ambiguous`/`matches` when the tier is shared. The platforms call it with the user's own cross-platform token, so a user reads what the inventory list
  answers him.
- The OpenAEV assets import reads `/api/endpoints/search` (endpoints with hostname, IPs and MACs), then
  `/api/assets/search` for the rest of the inventory (web applications, cloud resources, SaaS, network devices
  created as generic assets; AI targets keep their own read). A `platform` filter names endpoints alone and skips
  the second read.

### 9.2 Writes through the store, merge and split (S3)

- **Every save refreshes the store.** Since #1543 `organization_context.save_version` turns the asset and
  group lists of the saved profile into row writes (`organization_asset_records.apply_profile_lists`), each
  re-matching its own identity cluster, so a sync run, an import, the form and a proposal leave the store
  current in the same transaction (the agent row tools write the records directly, section 9.2bis). A store
  never built is built on its first read (`ensure_built`).
- **One asset, several records.** In the `assets` section only (`MULTI_SOURCE_SECTIONS` of
  `organization_context_import` and `organization_context_rows`), a row whose name matches a row of another
  source is added beside it as a second record instead of being skipped (import, sync) or refused (agent
  upsert). The other row is never overwritten: an agent still cannot change a platform-sourced row, and a row of
  its own source is still keyed on `source` + `external_id`. The store then joins the records on their
  identifiers (section 9). Asset groups and the name-keyed sections keep one row per name.
- **Merge and split.** `organization_asset_decisions` (migration `o1178assetdecisions01`) keeps an
  administrator's `merge` (two to 50 records that are one asset) or `split` (two records that are never one
  asset), applied by every rebuild through `identity.Decisions`. API, administrators, audited
  (`entity_type organization_context`, `entity_name asset_decision`):
  - `GET /api/v1/organization-context/assets/decisions` (any signed-in user): the decisions, newest first.
  - `POST /api/v1/organization-context/assets/decisions` `{kind, records: [{source, external_id}], reason}`: 201
    with the decision; 422 for a record the store does not hold, a wrong record count, a decision already
    recorded, or a record addressed by its position (`row-<index>`, a row typed by hand with no `external_id`:
    the address moves when a row above it is removed, so the row gets an `external_id` first).
  - `DELETE /api/v1/organization-context/assets/decisions/{id}`: 204; the keys decide again.

### 9.2bis Asset records as the source of truth (#1543)

`organization_asset_records` (one row per record per source, unique `(organization, source, external_id)`),
`organization_asset_identifiers`, `organization_asset_groups`, `organization_asset_group_members`,
`organization_primary_asset_assets` and `organization_asset_changes` (migration `r1543assetrecords01`) hold
the assets and groups; `services/inventory/asset_records.py` is their only writer. A write re-matches the
identity cluster of the rows it touches (`identity_closure`, `refresh_clusters`), never the whole store, and
appends one row per changed record to the change log. `save_version` turns an old client's `assets_exposure`
and `asset_groups` into row writes (`apply_profile_lists`). Row API, administrators, audited
(`entity_type organization_context`):

- `POST /api/v1/organization-context/assets` (an `AssetEntry` row): 201 with the record (`id`, `asset_id`,
  `row_version`, audit columns); 422 names the bad field or a group that does not exist.
- `GET /api/v1/organization-context/assets/records/{id}` (any signed-in user): the record, its `row_version` and the
  asset `groups` of its asset with the criticality each gives (#7355).
- `PATCH /api/v1/organization-context/assets/records/{id}` (the fields to change; `If-Match: <row_version>`
  optional): the record; 409 on a stale `If-Match`, 422 when a hand write changes a field a sync owns (#1367).
- `DELETE /api/v1/organization-context/assets/records/{id}` (`If-Match` optional): 204.
- `POST /api/v1/organization-context/assets/bulk-delete` `{ids}` (at most 1,000): `{removed}`.
- `POST /api/v1/organization-context/assets/bulk-update` `{ids, patch}` (at most 1,000, #4129): the same fields set
  on every record in one write (one lock, one cluster refresh): `{written, refused: [{id, reason}], records}`; a
  record whose sync owns a field of the patch is refused alone, the others are written. `owner` is a local field
  (`DEFAULT_LOCAL_FIELDS`): the owner a person sets on a synced record is the asset's owner.
- `POST /api/v1/organization-context/assets/records/batch` `{rows}` (at most 10,000, matched on
  `(source, external_id)`): `{created, updated, removed, unchanged}`; a row equal to its record is not written.
- `POST`, `PATCH /{id}`, `DELETE /{id}` on `/api/v1/organization-context/asset-groups`: the same for groups; a
  deleted group's records stay and lose the group.
- `GET /api/v1/organization-context/asset-groups/{id}/members?limit=&after_name=&after_id=` (any signed-in
  user): one keyset page of the group's member records by name, each with `via` (who put it there: `record`,
  `manual` or the group's source), the group itself (`member_count` comes from the list) and `next`.
- `GET /api/v1/organization-context/asset-groups/{id}` (any signed-in user): the group's row with
  `member_count` (distinct assets), `unresolved_members` and `members_synced_at`; 404 for an unknown id.
- `GET /api/v1/organization-context/assets?group=<id>` (repeatable) keeps the canonical assets one of whose
  records is a member of one of the groups (a value that is not an id keeps none); `GET .../assets/facets`
  answers `group` as `{value: id, label: name, count}`; `GET .../assets/{id}` lists the asset's `groups`. The
  group page `/ctem/inventory/asset-groups/:id` reads its members through that filter, paged on the server.
- Filter panels (#5261): `GET /api/v1/organization-context/software/facets` answers `type`, `origin`, `source` and
  `cpe_state` as `{value, count}` lists, each count applying the search `q` and every other facet picked
  (OR within a facet, AND across), the filters `GET .../software` takes (`source` repeatable since #5261).
  `GET /api/v1/organization-context/asset-groups/facets` answers `source` (empty reads `manual`), `environment`,
  and `internet_facing` (none stored reads `unknown`) the same way, and `GET .../asset-groups` takes them as
  filters. No `owner` facet: the Owner column shows the owner set on the group (#5310), never the synced
  `fields.owner` text. The Software and Asset groups tabs draw these facets in the Assets tab's left panel, the top filter
  dropdowns gone. A software import (OpenAEV security platforms) creates declared Software (`origin` `manual`,
  `sources` `[openaev]`), never a profile row. `POST .../software` (Add a software, administrators) takes an optional
  `version`, stored as a version of the new software; the same vendor and product twice answers 409, and the form
  opens the software already held.
- `PUT /api/v1/organization-context/primary-assets/{name}/links` `{names}`: the records and groups a primary asset
  covers; 404 for an unknown primary asset, 422 naming what matches nothing.
- `GET /api/v1/organization-context/primary-assets/link-counts`: per primary asset key, the stored links counted
  `{total, manual, opencrq, rule}` (removals left out, one grouped query, #1978 S2). The Assets column of the primary
  assets table reads it: a synced link shows as a count, never as a list, the profile's `asset_names` holding only
  the names a person typed.
- `GET /api/v1/organization-context/primary-assets/{name}?q=&offset=&limit=&through=&source=&sort=&direction=` (#1980 S2): the primary asset's page.
  `primary_asset` is its profile entry (404 for an unknown name); `supporters` is one page (at most 200) of the
  records that support it, linked directly (`through_kind` `asset`) or as members of a linked group (`asset_group`,
  `through` the group's name), each with the link's `source`, `roles`, `inherited_needs` and `via`, searched on the
  record or group name, filtered on `through` (`asset`, `asset_group`) and `source` (values with a comma between them),
  sorted on `name` or `criticality` (`direction` `desc` reads very high first; any other sort answers 422), with
  `total` and the whole primary asset's `counts` by path and by source (removals left out), which the page's Reaches it
  and Link source filters offer as their values.
  The page `/ctem/inventory/primary-assets/:name` reads it, opened from a row of the Business tab's primary assets
  table, from an asset page's "Primary assets it supports" and from a case's "Primary assets reached"; its open cases
  come from `GET /ctem-cases?primary_asset=<name>` (the cases one of whose visible issues reaches it).
- The asset page's "Primary assets it supports" (#6623) reads the stored links `GET /assets/{asset_id}` answers in
  `primary_assets` (one per path and source), one row per primary asset with its paths, then adds the primary assets
  whose `asset_names` holds the asset's name with no stored link ("Named by a person"). A link holds the primary
  asset's key, so the page shows the name of the profile entry with that key (`primaryAssetLinkKey` folds and cuts
  like `primary_asset_key`); a key the profile no longer holds is shown as text, with no page to open.
- The profile API never writes a row once the records are imported (#1752): `PUT /api/v1/organization`
  and `POST .../versions/{v}/restore` ignore `assets_exposure`, `asset_groups` and `ai_systems` (the stored
  lists are kept, so `save_version` applies no row write and the synced-row lock never judges a
  profile save); a restore naming only row fields is a 422
  (the rows keep their own history, restored from `/changes/restore`). Links of primary assets and asset groups
  are judged against the records. `GET`, `PATCH`, `PUT` and the restore answer profile fields only, never the
  `assets_exposure` or `asset_groups` list nor their count (#5251 S4a: `row_counts` and `ignored_row_fields`
  are gone; the counts are the Inventory API's), and a `PUT` that leaves a row list out keeps the stored one
  (before the import too). Once the records are imported, the stored profile JSON holds no copy of the two
  lists (#5251 S4a: `save_version` leaves them out, migration `s5251domset01` strips them, and the records'
  catch-up never applies a stored profile that lacks them). The primary assets, the typed software rows and
  the shipped products are stored in `inventory_entries` (#5251 S4b, `services/inventory/entries.py`: one
  row per entry, in list order); the profile JSON holds none of them, the profile readers get them laid over
  it and a save writes back only the lists that changed. The payload
  size does not grow with the inventory. Ignore, not 422: an older client or agent keeps saving its profile
  fields during a rollout. A sync holding the organization's row lock never blocks or refuses a profile save
  (`test_organization_context_save_during_sync_postgres.py`).
- `GET /api/v1/organization-context/changes?entity_id=&since=&before_id=&limit=`: the change log, newest first;
  `POST /api/v1/organization-context/changes/restore` `{change_ids}`: a delete comes back, an update gets its
  `before` fields, a create goes.
- `PATCH /api/v1/organization-context` `{fields, revision}` (administrators, #1738; `revision` since #5187): the
  profile with those top-level fields set, every other field as stored, saved in place at the next revision; 422
  for `assets_exposure`, `asset_groups` or an unknown field, 409 on a stale revision. The settings cards that edit
  non-row fields (owned domains, address ranges, outside lens) use it, so no asset row travels with them. `PUT`
  judges the synced-row lock (#1367) against the profile `GET` answered (rows from the records), never the stored
  profile JSON: a sync that moved `last_seen` since no longer refuses a save that did not touch it.

Group memberships kept in sync (#1556): a group source answers each group's members (OpenAEV: static and
dynamic, a dynamic group stored as its resolved members), and `organization_asset_records.sync_group_members`
sets the memberships that source owns to that answer at every import or sync run: added and removed, a hand
(`manual`) membership and a record's own `group` (`record`) left as they are. A member binds to the record of
the member source with that id, so it lands on the merged asset whatever source created it; one no record holds
is counted on the group (`unresolved_members`, "not in the inventory"), never dropped silently.
`members_synced_at` is the last whole read. A group absent from the answer keeps its memberships.
An OpenAEV `assets` import or sync reads the same memberships and writes them after its own records, so a
record it creates joins the groups already in the inventory in the same run, whatever the order of the two
syncs; a failed member read there keeps the stored memberships and never fails the assets run.

The other group sources (`inventory/connectors/groups.py`, one reader per source; #1556) answer members in their own asset ids, so
they bind to the asset records the same source wrote: Microsoft Intune (Entra security groups holding Intune
devices, `deviceId` mapped to the managed device through `azureADDeviceId`, a member it does not name bound to the
Intune record of the asset holding that Entra id, else counted in `unresolved_members`, #7442; user groups left out; device
categories not used, one hand-set category per device being coarser than the groups Intune targets; Graph
`GroupMember.Read.All`, `Device.Read.All`, `DeviceManagementManagedDevices.Read.All`), Tanium (Gateway
`computerGroups`, members by `endpoints(filter: {memberOf})`), CrowdStrike Falcon (host groups, members from
`host-group-members`; Host groups: Read) and ServiceNow (business services `cmdb_ci_service`, members the
hardware CIs a `cmdb_rel_ci` names as their children). A group whose member list failed or passed 20,000 is
answered without members and keeps the stored ones.

The agent row tools write the records too: `upsert_inventory_rows` and `remove_inventory_rows` on
`assets` or `asset_groups` plan against the records the call addresses (`organization_context_rows.
plan_record_upsert` / `plan_record_remove`, keyed on `(source, external_id)`, a field the source does not send
kept from the record) and write through `organization_asset_records.write_rows` / `remove_rows` with origin
`agent:<source>`: no profile version, no 5,000 cap, each changed row in the change log with the agent as actor,
one audit entry per call. A row of another source with the same name is added beside it (the store merges
them); a row of the same source with the name of another record is refused. Tech stack rows
stay on the profile path until they move to records (#1514, the Software entity).

Imports and syncs of `assets` and `asset_groups` are planned on the records too
(`organization_context_import.preview_import` -> `plan_record_import`, the merge rules of `_merge_sourced`:
local fields a person set are kept, a new row named like another record of the source is skipped, a sync removes
only the rows its own `sync_id` wrote, a truncated or failed read removes nothing) and applied by
`apply_record_import` in batches of `MAX_BATCH` with origin `sync:<id>` or `import`. The stored rows are read by
ref (`rows_by_ref`) and the gone rows by three indexed columns (`source_refs`): no profile version, no 5,000 cap,
only the changed rows logged and re-matched. The sync result says `rows_written` instead of `version`; the
one-off import (`POST /organization-context/import/apply`) and the agent's import tool answer `applied`
without a version. The other sections keep the profile plan.

Assets nobody sees any more (#7459). `attack_surface.stale_after_days` (30 by default) is the one threshold: past
it an asset is stale, in the list (`stale`, its filter and facet on `GET /inventory/assets`), the agent reads and the
path 6 signals alike. `asset_retention` (`enabled` true, `remove_after_days` 90) then removes it. Both are set in
CTEM > Inventory > Configuration, and the profile refuses a removal age not above the stale one. The migration
`a7459removal1` turns a stored 14, the former default every save wrote, into 30.

`services/ctem/assets/asset_removal.py` runs at the start of the daily inventory evaluation, asset by asset in batches
of 200 under the inventory lock, each committed, resumed from a cursor in Redis when the deadline cuts it. The age is
the newest `last_seen_at` of all the asset's records, and an asset no source dates is never read. `why_kept` names why
an old one stays:

| Reason | The asset stays because |
|---|---|
| `typed` | a person, a CSV or an agent wrote one of its records |
| `listed` | a source that lists what exists (classes `cmdb`, `cspm`, `idp`, `scm`) still answers it: a quiet repository is not a gone one |
| `undated` | a source, a Filigran platform apart, answers it with no date |
| `not_looked` | the sync of a record failed, paused, is off or has not run since (`source_looks.withheld`) |
| `seen_elsewhere` | its source gave a finding or a signal on it since, or its device is live under another record |

The records go through `delete_records` with origin `retention`, so cases and findings end as for an asset its source
no longer returns and the outbound syncs send the same withdrawal as for any asset that leaves the inventory. What the
platform then does is its own rule: OpenCRQ keeps a withdrawn asset that carries tags XTM One pushed, until
OpenCRQ-Platform/opencrq#1099. A `stale_asset` case whose every asset went this
way closes by itself, its pending decision cancelled; a case with other devices stays open. One audit row
(`retention_purge`, entity `asset`) carries the count, the records per source and up to 50 names; the change log
holds every row (`origin = 'retention'`) and restores it.

`organization_asset_removals` (`services/inventory/asset_retention.py`) keeps each removed record out while its source
still lists it: `upsert_records` writes it again only with a last seen date newer than the asset's at its removal. No
date is not a newer one, so the copy OpenCRQ, OpenCTI or OpenAEV holds of the asset never brings it back, the copy an
outbound sync pushed and no read answered yet included. On the return the owner, groups, primary asset links and
local fields people had set are given back. A row with nothing kept goes once a complete read of its own sync no longer
lists the record; one with something kept lasts 365 days more. A new id at the source is a new asset. Raising the
age, or turning removal off, lets what the setting no longer removes come back at the next sync.

### 9.3 Software of the organization

The software the assets run is read as Software entities (`organization_software_store`, #1495): one
Software per vendor and product (keys case-folded), its versions with the number of assets running each, its
installations, dependencies and sources, and the CPE with its confidence (`resolve_cpe`: an administrator's
override, kept across syncs; then a CPE a source reported; else `unresolved`). The derived tech stack read
(`derive_tech_stack`, `tech_stack_inventory`, `GET /organization-context/inventory/tech-stack`) is retired:
the Software tab and `GET /organization-context/software` replace it, and `GET /assets/by-software` lists the
assets running a product.
- `search_software` answers the organization's Software entities (synced and hand-typed, with
  versions, CPE and asset count); `get_organization` refuses the former `software` category. A text search
  that finds nothing answers, beside its `hint`, the `coverage` block of `find_assets_running` (#7176): the
  asset categories no connected source inventories. The block is about the inventory, not about
  the product searched: in the threat relevance check, a product no call searched stays `not_run` whatever it says.
  The `hint` says why the answer is empty (#7559): `without_filters` counts, per type, the software the text matches
  once the filters are left out; `operating_system` gives the family the text names, the number of assets holding it
  in `os_family` (every release and edition) and the `os_family` values to pass to `search_assets`. A product that
  is neither keeps the plain hint.
  When neither explains the zero, this search and `find_assets_running` on a product name look for the product in the
  asset names (#7562): `assets_named` gives the exact `total`, the count per category, the `words` found and the
  first five assets (id, name, category; code repositories, identities and SaaS applications last). The whole text
  is looked for first, then each of its words that no recorded software carries: `VMware ESXi` finds `esxi-001`
  through `esxi`, and `Server` is no lead where another product is named so. The owner and the device user are never
  read. A name is a lead: `total` stays 0, and the threat relevance check reads the call as no row.
  The name `tech_stack` is retired with no alias (Sam, 24 Nov 2026): the category, the rows section, the
  import and sync section and the outbound pairing are all `software`. `s1495swprofile01` turned each profile
  tech stack row into a hand-typed Software (a hand CPE kept as the override) and renamed stored category
  selections; `s1495swsection01` renames the saved syncs' section and any selection still naming it.
  `s1495swfield01` renamed the profile field itself to `software`; `s1495products01` renames the product list
  each asset and asset group carries (`assets_exposure[].products`, `asset_groups[].products`, the inventory
  store's `fields.products`, the CSV column `products`) and the scope gate's `reconcile.products`.
- `upsert_inventory_rows(section="software")` writes Software entities, not profile rows:
  a row whose vendor and product a software already carries is reported `unchanged` and never overwritten;
  a new one becomes a hand-typed Software (`create_software`, its typed version stored as a version). Rows are
  never removed by source (`remove_inventory_rows` refuses the section). Before the organization has a
  profile (no asset store yet), the rows land in the profile as before.

### 9.4 SBOM import

An SBOM (CycloneDX JSON or SPDX JSON) is one more source of an asset's software: it describes one
application or one image running on the asset. `services/sbom_parser.py` (pure) reads it: CycloneDX nested
`components` give the bundling parent, SPDX `CONTAINS` and `CONTAINED_BY` relationships give it, SPDX
`externalRefs` give CPE and PURL; a missing, blank or `NOASSERTION` version is `unknown`, never an empty string;
over 10,000 components (or 20 MB) the file is refused, never cut.

`organization_asset_sboms` keeps each document, anchored on a source record of the asset (its first record by
source and external id), not on the asset row: every rebuild of the store (a newer profile, a merge or a split)
adds its components, as source `sbom`, to whichever asset holds that record, through `merge_software` like any
other source (precedence, first and last seen, sources). One row per document (`document_key`: CycloneDX
`metadata.component`, SPDX `name`, else the file name): the same document again replaces its components,
another document adds to them, and components a newer SBOM no longer lists stay with the documents that list
them. `organization_asset_software.bundled_in` keeps the bundling component (`ingress-nginx-controller 1.15.1`).
The tech stack inventory (9.3) counts SBOM software like any other.

- `POST /api/v1/organization-context/assets/{asset_id}/sbom` (administrators, multipart `file`, audited): 201
  with the format, the document, the component count, the unknown versions, the bundled ones and whether it
  replaced an earlier import; 404 on an unknown asset; 422 on a file refused. The upload in the UI comes with the
  asset sources panel.

### 9.5 Software as an entity (#1495)

Software is a first-class object of the store, aligned with the STIX 2.1 Software SCO (name, vendor,
CPE, plus `x_opencti_product`) so a later pivot to OpenCTI converts it field for field. Three tables,
kept across the rebuilds of the store (their ids are stable), filled by `organization_software_store.sync_software`
at the end of every rebuild, and of every row write that replaces or writes an asset with software (#6822):

- `organization_software`: one per organization, vendor, product (case-folded keys) and `ecosystem`: the purl type
  of a language package (`npm`, `cargo`, `pypi`...; empty for any other software), so same-name packages of two
  ecosystems are two software, each with its own versions and asset counts. A record stored before the ecosystem
  was a key is split by the next rebuild (`ensure_built` probes for one). `get_software` takes `npm:tar` or a purl;
  an ambiguous bare name answers its candidates. The vendor key is the folded publisher (#4119,
  `inventory_rows.publisher_key`): `Google LLC`, `Google, LLC` and `Google` are one software, and an empty
  vendor joins the single record of the same product and ecosystem whose vendor is known (two publishers sharing
  a product name stay two). Twins synced before the fold are merged by the next rebuild (`ensure_built` probes
  with `has_unfolded_publisher_record`): a hand-typed record is kept first, else the one already keyed by the
  folded publisher, its id, type and CPE override stay; the merged ids are logged (`twin->kept`), every
  installation is relinked and nothing is lost, so a second run merges nothing. A Store / MSIX app an endpoint
  source reports with its signing certificate subject as publisher and its package identity as name (#4148,
  `software_names.normalize_software`, applied by `intune_software` and `merge_software`) is stored readable:
  the vendor is the subject's `O=` else `CN=`, a Store publisher id takes its vendor from the identity prefix
  (`PACKAGE_VENDORS`) else none, the product is read from the identity (`Microsoft.MicrosoftEdge.Stable` reads
  `Microsoft Edge`, so it folds with the Win32 install); the installation keeps the reported strings as
  `raw_vendor` / `raw_product` (the asset page tooltip, the software filter). A store built before is renamed and
  merged by one rebuild (`has_certificate_publisher_record`). `get_software` by name reads
  the shown name and the product together: several records answer as candidates, never one silently.
  `search_software` ranks exact product or name, then whole word, prefix and contains, then asset count.
  The CVE matcher still reads one entry per vendor and product,
  across ecosystems (`matcher_software` merges them). Type (`application`,
  `operating_system`, `library`, `firmware`, `container_image`, `saas`), product-level CPE 2.3 (version `*`) and
  its state (`override`, `reported`, `high`, `medium`, `low`, `unresolved`, the `resolve_cpe` rule: never guessed),
  the administrator's `cpe_override`, product PURL (no `@version`), sources, first and last seen. A synced software
  no source types is `operating_system` when `systems.named` reads its name as one behind its own publisher
  (`undeclared_type`, #7559), else `application`; a language package never is. `origin`
  `synced`: a source reports it, read-only to people; `manual`: typed by an administrator.
- `organization_software_versions`: one per software and version, `unknown` when no source gives it (never empty),
  with the version's CPE (reported, else the software's with the version set) and PURL; `eol` when known.
- `organization_software_dependencies`: a version that `depends_on` another (CycloneDX `dependencies`, SPDX
  `DEPENDS_ON` / `DEPENDENCY_OF`) or is `bundled_in` it (CycloneDX nesting, SPDX `CONTAINS` / `CONTAINED_BY`);
  scope when the SBOM gives one. A label resolves only within the asset's own software. Rebuilt whole with the
  installations, so an SBOM removed takes its edges with it.

`organization_asset_software` is the installation (a version on an asset, any category: host, container image,
code repository) and names its `software_version_id`; one store, no copy. A synced software nothing installs any
more is removed with its versions; a manual one stays. A store built before this change is linked by the next
read (`ensure_built` finds an installation without a version and rebuilds once).

**The upgrade rebuild never runs in a read (#4138).** When `ensure_built` finds a store an older release built
(`needs_upgrade_rebuild`: an installation with no version, a mixed ecosystem record, an unfolded publisher, a
certificate publisher, an asset merged on a hostname that today's rules split, #4627 and #7272, assets sharing a
serial, a device id or a MAC address no possible match names, #6616, a record
keyed on the all-zero device id, or an EDR's records in turn still on several assets, #6627, or a record keyed on a
device id that is only a record's own id, #7442), it
schedules `schedule_upgrade_rebuild` and answers at once: the read serves what the store holds. The background
task runs once per organization and process, in its own session, takes the organization lock with
`pg_try_advisory_xact_lock` (held: another writer is at work, the next read retries), reads the probes again
under the lock, rebuilds with a statement timeout of its own and commits, so a read never waits on the lock
behind a whole-organization rebuild and a read that never commits can no longer roll it back.
`rebuild_if_needed` runs the same rebuild in the caller's transaction (tests, maintenance).

Reads (any signed-in user):

- `GET /api/v1/organization-context/software?q=&type=&vendor=&source=&origin=&cpe_state=&unknown_version=&offset=&limit=`:
  one item per software with `version_count`, `asset_count` (distinct assets), `has_unknown_version`, `editable`.
  `type`, `origin` and `cpe_state` repeat for several values (any of them), as the Software tab's filters send them.
- `GET /api/v1/organization-context/software/{id}`: the software, its versions with asset counts, its
  installations (paginated), `depends_on` and `used_by` (one level, each edge with its version and kind).
- `GET /api/v1/organization-context/software/versions/{id}/assets?through_dependencies=`: the assets where a
  version is present, directly (`via` empty) or through an installed version that depends on it, transitively
  (`via` names it; the walk stops at 5,000 versions).

- `GET /api/v1/organization-context/software/export.csv` (same filters): the list as CSV, at most 50,000 rows,
  a cell starting with `=`, `+`, `-`, `@`, tab or CR prefixed with `'` so a spreadsheet never runs it.

Writes (administrators, audited `entity_type organization_context`, `entity_name software`; 404 unknown,
409 a vendor and product that exist, 422 refused):

- `POST /api/v1/organization-context/software` `{vendor, product, name, type, description, cpe, purl}`: a
  hand-typed software (`origin manual`); `cpe` is a CPE 2.3 string kept as its override (`cpe_state override`).
- `PATCH /api/v1/organization-context/software/{id}` `{name, type, description, purl, cpe_override}`: a synced
  software takes `cpe_override` only (any other field is 422: its name, type and versions come from its
  sources); the override is kept across syncs and an empty one lets the sources decide again.
- `DELETE /api/v1/organization-context/software/{id}`: 204; a hand-typed software and its hand attachments
  (422 for a synced one, which goes when no source reports it).
- `POST /api/v1/organization-context/software/{id}/installations` `{asset_id, version}`: attach a hand-typed
  software to an asset (`unknown` when no version). The attachment is a component of the asset's hand
  document, `organization_asset_sboms` format `manual` anchored on the asset's first source record like an
  SBOM, so it follows the asset through every rebuild and merge and shows as source `manual`. The same
  version again changes nothing. A synced software is attached by its sources only (422).
- `DELETE /api/v1/organization-context/software/{id}/installations/{asset_id}?version=`: remove the hand
  attachment (every version when `version` is empty); 404 when the asset holds none.
- Agents: `upsert_inventory_rows` section `software` with rows carrying `asset_id` (and `vendor`, `product`,
  `version`, or `detach: true`) attach or detach the software by hand on that asset, typing it by hand when
  no software has that vendor and product (`attach_software_by_name`); preview with `apply` false, one audit
  entry and one rebuild per call, the same 422 for a synced software. Rows with and without `asset_id` go in
  separate calls.

UI (slice 2): CTEM > Inventory has a Software tab (`/ctem/inventory/software`, the old `tech-stack` tab redirects
there) listing every software with its type, asset and version counts, CPE or its state, and sources, filtered on
type, origin and CPE state; each row opens `/ctem/inventory/software/{id}`: the identity and CPE card, versions with
asset counts (`unknown` named), the assets it is installed on (server paged), depends on and used by. Each row of
an asset page's Software section carries `software_id` and opens that page.

An administrator adds software to an asset by hand from its page (Add software, beside Import SBOM; not on a code
repository): a hand-typed software is picked (the picker searches `origin manual` only, a synced software being
attached by its sources) or typed new by vendor and product (`POST /software` then the attach), at a version, empty
for `unknown`. A Software row whose sources include `manual` carries Remove, which detaches that version
(`DELETE .../installations/{asset_id}?version=`); the software itself stays.

Next slice: the `tech_stack` profile rows migrated to manual software
and the concept retired, every reader moved to the Software entity, the CVE matcher of the CTEM case source
(`cases_source.read_open_issues`, `metrics_collector._profile_tech_stack`) included (3). Platform
events for software writes are not raised yet: no subscriber needs them before slice 3.

## 10. OpenCRQ alignment

OpenCRQ-Platform/opencrq#3152 closed the three divergences: `security_platform` and its 10 subcategories are
accepted (section 1), an asset carries groups and tags (sections 5 and 6), and an owner sent as a name is resolved
to a tenant member (section 4). The OpenCRQ tools of XTM One (`create_opencrq_supporting_asset`,
`update_opencrq_supporting_asset`) send all of them.

### Primary assets and supporting assets

OpenCRQ holds two layers. A **primary asset** is a business asset (a service, a process, a dataset) rated on four
security needs (availability, integrity, confidentiality, traceability); the profile lists them as `primary_assets`
(the name before primary assets). A **supporting asset** is the IT underneath (a server, an application, a
repository): an inventory asset, never a primary asset.

- Import (`organization_context_import._read_opencrq`): the primary-asset section reads OpenCRQ primary assets
  (`primaryAssets.getPrimaryAssets` per organization), criticality = the highest rated need, `min_criticality`
  empty by default (every primary asset). Rows an older build imported from supporting assets are superseded at
  the next sync (`ReadResult.superseded`); a row a person typed is kept.
- Assets import (`providers/opencrq/supporting_assets.py`, `_read_opencrq_assets`): OpenCRQ is an `assets` source.
  `supportingAssets.listSupportingAssets` is read page by page (500 a page), filtered on category, subcategory and
  `min_criticality` (empty: every asset, `unknown` included); `supportingAssets.getSupportingAsset` is read for at
  most 500 assets per run, the most critical first, for the identity keys of `properties` (typed
  `manualProperties` over the observed ones): `hostname` (and `fqdn` when dotted), `directoryDeviceId` as
  `device_id`, `cloudResourceId`, MAC and IP. Category and subcategory are kept as OpenCRQ writes them
  (section 1 and 3 share its taxonomy), criticality is the level OpenCRQ shows (next bullet), `exposure` maps to
  `internet_facing`. The record (`source=opencrq`, `external_id` = the supporting asset id) merges with the
  OpenAEV, Intune, Defender or GitHub record of the same thing, and `DEFAULT_PRECEDENCE` ranks OpenCRQ first for criticality: `unknown` never wins. The primary-asset
  section is unchanged; `superseded` still applies to it only.
- Derived criticality (#7321): OpenCRQ derives a level from the needs of the primary assets an asset serves
  (`derivedCriticality`) and shows the higher of it and the declared one, the declared one on a tie;
  `retained_criticality` applies that rule to the import, its `min_criticality` filter and the agent tools. The
  record's `criticality` is that level and, when it is the derived one, its `criticality_derived` says so and keeps
  the declared level; without it the level is declared, as from an OpenCRQ that derives none. Rules:
    - `effective_criticality` and the scope gate take the higher of the derived level and what the asset has
      without it (its declared level, else its groups'): a derived level never lowers a scope.
    - Nothing sends it out as declared: the OpenCTI, OpenCRQ and OpenAEV pushes and the criticality filter of a push
      read `stated_criticality`. A System that already carries a level keeps it.
    - Case routing ranks assets on the declared level, so a derived one never moves a case to another owner. The
      device versions and the supporters of a primary asset read the level the merge settled.
    - A level a person sets on the record is kept at each sync (#7355). It replaces the derived one when OpenCRQ
      declares none; when OpenCRQ declares a level, which outranks the person's by default, the derived one keeps
      applying and the person's is shown as the one that does not.
- Multi-source entity (#5263): a primary asset is an inventory entity (`inventory_primary_assets`, one per name
  within an organization, its `sources`) with one record per source (`inventory_primary_asset_records`: `source`,
  `external_id`, `sync_id`, `fields`), read and written through `services/inventory/primary_asset_store.py`.
  A typed row and an OpenCRQ row of the same name are one primary asset with two sources; `opencrq_asset_id`
  is gone (migration `p5263pasrc01` turns a row that named its OpenCRQ asset only by it into a record of source
  `opencrq`). Inventory > Business shows a Source column like Assets and filters on Source, Criticality,
  Business service, Owner and Linked assets; `list_primary_assets` answers each primary asset's `sources`.
- Renames (#6629): the links are keyed on the name, so a save says what it renamed. `renamed_primary_assets`
  (`{new name: previous name}`, on `PUT` and `PATCH` of the profile and as `renamed` on the `primary_assets` change of
  `update_organization`) is read by `primary_asset_store.plan_write` and never stored; `{}` says nothing was renamed.
  Without it, one name gone and one new name with every other field equal is a rename; anything else is a removal and
  a creation. `asset_records.rekey_primary_asset_links` moves or deletes the links in the save's transaction, one
  `organization_asset_changes` row of entity `link` each. A platform's row never renames the primary asset.
- Outbound (#5263): OpenCRQ is a bidirectional primary-asset source. An outbound `primary_assets` sync pushes
  the primary assets XTM One holds as OpenCRQ PRIMARY assets (`outbound.plan_outbound`, `createPrimaryAsset`,
  `updatePrimaryAsset`, `deletePrimaryAssets`), filters Name contains, Tenant, OpenCRQ organization and Business
  value category; it updates or deletes only the rows it created (`outbound_ids`), never an OpenCRQ-owned row,
  and the inbound read skips them (`pushed_primary_asset_ids`: no echo loop). Nothing is pushed to OpenCRQ
  supporting assets.
- Links (`organization_context_opencrq_links`): the OpenCRQ primary-asset sync, option `link_supporting_assets`
  in its filters (on unless `"false"`), imports the OpenCRQ `support_to_primary` links onto
  `organization_primary_asset_links`: `source` (`manual`, `opencrq`, `rule`), `external_id` (the OpenCRQ link id),
  `roles` (OpenCRQ `link-roles.ts`: stores, processes, reads, transmits, administers, monitors,
  supports_availability, performs, unknown), `inherited_needs` (need to `full` / `lower` / `none`, the strongest of
  the roles; `unknown` inherits everything), `via` (the supporting asset a `depends_on` chain goes through, written
  by the signals slice), `removed`. The supporting asset is the inventory record of source `opencrq` with the same
  id, else the single ASSET whose record name, hostname, FQDN or URL host is the name (candidates count per merged
  asset, so a device Intune and OpenAEV both report is one match, linked through its smallest record id), else the
  single asset of the same loose name (apostrophes dropped, hyphen, underscore, dot and space one separator,
  #1978). #2832: between the OpenCRQ record and the name, any record (of any source) whose external id is the
  OpenCRQ id; the link's derived name and hostname count as names; after the name, the `hostname` / `fqdn`
  identity keys of `organization_asset_identifiers` (#2837: a name that normalises to an FQDN gives its `fqdn`
  key alone, the `hostname` key comes from a bare name only, so `app.a.example.com` never matches the host `app`
  of `app.b.example.com`); and the links still unplaced read their supporting asset
  detail once (`supportingAssets.getSupportingAsset`, at most `MAX_DETAIL_READS` = 300 per sync) for its URL host,
  `properties.hostname` / `fqdn` / `url`, then are planned again. None or several assets are reported
  (`not_in_inventory`, `ambiguous`, the first 50 listed and the totals in `not_in_inventory_count` and
  `ambiguous_count`; #2832: `unplaced`, the first 50 with `opencrq_id`, `reason` (`no_inventory_record`,
  `several_assets`), the keys `tried` and an admin `hint`, and `unplaced_by_reason`), never created. A link already held by another record of the
  same asset is kept as it is. A manual link is never touched; a synced link a person removes through
  `PUT /primary-assets/{name}/links` becomes a tombstone the sync never adds back; a link OpenCRQ dropped is deleted
  at the next sync. The sync's run result carries the link summary under `links`. Migration `v1591pallinks01`.
- Inventory source (Sam, 24 Nov 2026): the `primary_assets` section is in the `inventory` scope of
  `organization_context_sync.SECTION_SCOPES` (and `organization_context_sources.FIELD_SCOPES`), so
  `GET /organization-context/syncs?scope=inventory` and `/sources?scope=inventory` list the OpenCRQ primary-asset
  sync next to the asset sources, on the same scheduler (no second one). Nothing is pre-provisioned (Sam,
  24 Nov 2026): an administrator adds the OpenCRQ primary-asset source from Inventory > Configuration like any other
  source, and the Primary assets card names no source. Migration `n1883nodefsync01` deleted the daily source
  older builds saved by themselves (create audit `details.default`) when no person had edited it since; the rows
  it had imported stayed, as an administrator's delete in its default `leave` mode keeps them. Manual rows and
  manual links still win over every run.
  Rows a deleted sync left (`leave`, the migration above included) keep their platform source and are listed in
  Sources and syncs as that platform with no sync (#1940). #5308 (one sync model): sources carry no kind
  (`kind_of`, `KINDS`, `SourceSummary.kind` and the release mode `RELEASED_SOURCE` are gone); such a line, like the
  rows an agent writes, has one Delete that purges (`POST /organization-context/sources/{source}/rows`,
  `{"mode": "purge"}`); a new sync of the same source and section takes the rows back, since `plan_rows` and the
  import count an unstamped row of the same source as the sync's. `plan_rows` refusing the hand source stays the
  one authority.
- One sync model (#5308): the schedule `frequency` takes `once` (migration `v5308once01`): a Once sync is queued at
  save, runs once and stays listed with no next run; editing it to hourly, daily or weekly keeps the sync, its owner
  and its rows. `POST /organization-context/import/jobs` saves (or reuses, on section, source, filters and batch
  type) a Once sync and runs it, the job carrying its `sync_id`, so every imported row is stamped; there is no
  import apart from a sync and no `keep_in_sync`. The import dialog posts once, then PUTs a repeating schedule on
  that same sync. `v5308once01` stamps the integration rows older builds imported with no sync: one Once sync per
  (section, source) owned by the last importer, else the first active administrator. Rows already released to
  `manual` cannot be told from typed rows and stay as they are. `DELETE /syncs/{id}?rows=` takes `leave` or `purge`.
