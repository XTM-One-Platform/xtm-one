# Organization profile

The organization profile describes your organization once, for every agent: what it does, where it operates, what it must protect, what it runs, how much risk it accepts and where findings become tickets. Agents read it before they rank, scope or estimate, so that a vulnerability, a threat or an exposure is weighed against your business rather than in general.

Administrators fill it in `Settings` > `Organization`. There is one profile per platform.

## How agents use it

Every agent has a read-only tool, `get_organization`, that returns the profile, in chat and in assignment runs alike. An agent that belongs to a fleet also starts each run with the profile in its context.

By default, every agent also starts each chat and each run with a short block: the organization's name, sector, regions, size and risk appetite, then one line per category of the profile with its size and the call that reads it. The categories are the long lists of the profile:

| Category | In the prompt | Read with the tool |
|---|---|---|
| Identity (name, sector, regions, size, risk appetite, currency) | Always, in the short block | The whole profile |
| `primary_assets`, `shipped_products`, `pirs`, `tracked_organizations` | Their size, in the short block; their rows only when preloaded | `category`, filtered by `query`, paged by `offset` and `limit` (up to 200 rows a page), so a list of any length is read whole |
| `enterprise_knowledge` | Its number of linked knowledge bases, never the content | Without `query`, the linked knowledge bases; with `query`, the passages that answer it, only from the knowledge bases the person the agent acts for can read |

The inventory and the CTEM settings are not categories of `get_organization`: an agent reads the assets, the software and the asset groups of **CTEM > Inventory** with the inventory tools (`search_assets`, `search_software`, `list_asset_groups` and the rest, whose filters take `category`, `os_family`, `criticality` and the other asset fields), and the prioritization policy, owned domains, address ranges and validation settings with `get_ctem_signals_settings` and `get_ctem_cases_settings`. The short block names the inventory's sizes and these tools in one line. They are never reported as missing organization context: the `Fields not filled` box, the profile API's `missing_fields` and the notice CTEM agents add to their briefs name the organization's own fields only.

A vulnerability on a product named like one of your imported GitHub or GitLab repositories (a CPE product part or a plain name, case, `-` and `_` ignored) resolves to that repository in CTEM without a `shipped_products` row; forks are left out.

`crown_jewels` and `tech_stack`, the former names of `primary_assets` and `software`, are no longer read; a saved selection naming them was renamed on upgrade. The product list of an asset or an asset group, and the asset CSV column, are named `products`.

The short block stays the same size whatever the length of the lists. An agent asked about a vulnerability reads the software inventory with `search_software`, narrowed to a vendor or a product.

You choose at three levels, the most specific one winning:

- **Settings > Organization > Organization context in agents**: `Use organization context in every agent`, on by default, and `Preloaded organization categories`, none by default, are the defaults for every agent and assignment.
- **An agent's Configuration > General**: `Organization context` is `Inherit` (follow the platform), `Always` or `Off`; `Preloaded organization categories` is `Inherit` or a list of its own.
- **An assignment's parameters**: the same two fields, `Inherit` following the agent, then the platform.

A preloaded category is loaded after the short block, capped, with the call that reads the rest. Each form shows the value in effect and where it comes from. `Off` on an agent or an assignment also removes the tool; the platform switch removes the short block only. A fleet run keeps its fuller profile block and does not repeat the short block. Every built-in agent inherits the platform default; the vulnerability and remediation agents of the exposure management fleets preload the software inventory, the primary assets, the assets and exposure, and the prioritization policy.

Agents cite the fields they used. For a field you have not filled, they name it in their output instead of guessing it: "the primary assets are not set", for example. The profile is treated as information typed by a person, never as instructions to the agent.

The profile also feeds other features:

- An OpenCTI trigger can take its filters from the profile's intelligence requirements, regions and sector. See [React to OpenCTI events](../usage/xtm-suite/opencti.md#react-to-opencti-events).
- The primary assets stay in line with OpenCRQ through a scheduled Inventory source (see [Primary assets and OpenCRQ](#primary-assets-and-opencrq) below).

## Shared inventory and permissions

The inventory is shared by the whole platform. Every inventory import, sync and agent write shows the same notice, **Shared inventory** (**Pushed from the inventory** when a sync writes to another platform):

- Data is read from the source platform with the permissions of the person who sets up the import or sync. A sync keeps reading with the permissions of the administrator who saved it: the import dialog says **Reads as** or **Runs as** with that person, the **Runs as** column of **Settings > Organization > Syncs** names them, and editing a sync saved by someone else says whose permissions it runs with now and that saving it makes it run with yours (**Runs as** the owner, then **Saving makes it run as** you).
- The source platform's access rules, including organization segregation and markings, are not carried over.
- Once imported, the inventory is visible to every user and every agent of this XTM One platform.

This applies to the inventory only. Agent integrations, dashboards and every other feature keep each user's own permissions.

A CSV upload and a row typed by hand read no platform, so they carry the shared-visibility sentence only. The profile write of the company context (`update_organization`) and the inventory writes of the **Inventory and findings** tile (`upsert_inventory_rows`, `run_inventory_import`, `create_inventory_sync`, `run_inventory_sync`) state the same in their description, and their previews and results carry the notice, so the agent tells the person before it applies.

## Let an agent edit the profile

Reading the profile needs nothing. Changing it rides with the agent's **company context** checkbox: no tool group of its own. Every agent the company context is on for is offered `update_organization`, refused at the call unless the person it acts for is an administrator; an administrator's turn also gets the other profile functions below. The inventory writes (`upsert_inventory_rows`, `remove_inventory_rows`, `run_inventory_import` and the sync tools) belong to the **Inventory and findings** built-in tool tile, with the inventory reads and the exposure findings; anyone can add the tile, and each write is refused at the call unless the acting person is an administrator. The CTEM settings are written by the **Signals** tile (`update_ctem_signals_settings`) and the **CTEM** tile (`update_ctem_cases_settings`); `update_organization` refuses them and names the tool that owns them. The former **Organization Profile Editing** group (`organization_context`) is retired: an agent that held it now holds **Inventory and findings**, and keeps the profile functions through its company context.

- `update_organization` saves field changes at once, on your profile or a tracked organization's: the whole new value of each field with its basis. Each value is validated like this form. The profile is saved in place, authored by the administrator the agent acts for, the agent's name and the basis kept per field, and the save writes an audit log entry naming the fields changed.
- `update_organization` takes `revision`, the revision the agent read: when someone saved since, nothing is saved and the agent is told to read the profile again.
- `reconcile_organization_with_opencrq` runs the primary-asset reconcile with OpenCRQ of this page: `apply` false (the default) answers the plan, `apply` true saves the profile. Nothing is written to OpenCRQ: the assets read are its primary assets.
- `upsert_inventory_rows` adds or updates rows of one section without resending the list. Assets and asset groups are keyed on the source the rows come from and their `external_id` there; a row a person wrote (source `manual`, `csv` or `api`) is never updated or removed, and a row sent for a stored asset or group changes only the fields it holds: the preview and the answer list them. On an asset a sync keeps up to date, a change of tags, criticality, owner, group, environment, products or description alone is kept as the administrator's the agent acts for: it outlives the next syncs, the change history names the agent and the administrator, and a person can change or remove it. Any other change on such an asset lasts until its next sync, and the answer says so. Software products are added when their name is new and never overwritten. Rows are validated like the CSV import; a bad row is refused with its reason and the others go on. At most 500 rows per call.
- `remove_inventory_rows` removes the assets or asset groups a source synced, by `external_id` (a device retired from the source).
- `run_inventory_import` runs the import of [Import one section from a platform](#import-one-section-from-a-platform) for one section and one platform, with the same rules.
- `list_inventory_syncs`, `create_inventory_sync` and `run_inventory_sync` read, add and run now the scheduled syncs of **Settings > Organization > Syncs** (see [Keep a section in sync](#keep-a-section-in-sync)). A sync an agent creates is saved with the administrator the agent acts for as its owner: its runs read the platform with that administrator's token, exactly as a sync saved in the dialog. The agent previews the import with `run_inventory_import` first; `create_inventory_sync` refuses what the scheduler could not run (an unknown section, a platform that cannot feed it, an unknown time zone) and a second **Sync all** schedule.

The row and import tools preview by default: they answer what would be added, updated, left unchanged, removed or refused, with the reasons, and save nothing. With `apply` set to true they save the profile, authored by the administrator the agent acts for, with the agent and the counts kept as the basis.

The profile and inventory writes are applied only on a turn that acts for an administrator: the verified caller in chat, the run's acting user in an assignment. A non-administrator talking to the same agent does not get them, and a direct call is refused ("only an administrator can change the organization profile"); an identity the platform cannot resolve is refused too.

## Fill the profile with an agent

An agent bound to the integration (read-only is enough), with its company context on and the **Inventory and findings** tile, fills a section from any platform the integration reaches: an endpoint manager, an EDR, a cloud inventory, a CMDB.

**Intune.** Bind the agent to the Microsoft Intune integration and ask:

```text
List every managed device in Intune with intune_list_devices (page through all of them),
then upsert them into the assets with upsert_inventory_rows, source intune,
rows_format intune_device. Show me the preview first; apply only when I say so.
```

With `rows_format` `intune_device` the platform maps each device itself: the Intune device id is the `external_id`, the operating system gives the category (Windows, macOS and Linux devices are workstations, laptops when Intune says so; iOS and Android devices are smartphones, iPads tablets), and the operating system and compliance state become tags (`os:windows`, `compliance:noncompliant`). The primary user's name becomes the owner only when you pass `include_owner` true. With `intune_detected_app`, detected apps are reduced to the security products among them (Defender, CrowdStrike, SentinelOne and the like), added to the software inventory.

**On a schedule.** To keep the assets in sync, give the same agent an assignment with a schedule trigger (for example `0 6 * * *`, every day at 06:00) and a prompt such as:

```text
Read every managed device from Intune. Upsert them into the assets with
upsert_inventory_rows, source intune, rows_format intune_device, apply true.
Then remove with remove_inventory_rows the intune assets whose device id
Intune no longer lists. Report the counts and every refused row with its reason.
```

The run acts as the assignment's user, who must be an administrator for the tools to be offered. Each call saves the profile at most once, and each save writes an audit log entry (see [Saving and the audit log](#saving-and-the-audit-log)).

**A platform sync instead of an assignment.** For a platform the import reads (OpenCTI, OpenAEV, OpenCRQ), the agent can schedule the platform sync itself, with no model call at each run:

```text
Preview the OpenCTI import of the assets with run_inventory_import. If it looks right,
keep it in sync every day at 06:00 Paris time with create_inventory_sync, then
run it once now with run_inventory_sync and report the counts.
```

**By script.** `POST /api/v1/organization-context/fill-agent`, with an `integration_id`, creates that agent for you: bound to the integration read-only and to the **Inventory and findings** tile, its persona and its first prompt written for the platform (Intune devices are mapped on the server, any other platform's devices are mapped by the agent with their own id as `external_id`). With `schedule` true it also creates the assignment **Keep my assets in sync from <integration>** (`cron` `0 6 * * *` by default, `timezone` optional). A second call for the same integration reuses the agent and the assignment. The call creates nothing when AI is off or unlicensed.

## Sources

At the top of **Settings > Organization**, the `Sources` panel says who feeds the profile before the tabs say what it holds. It lists each connected platform (OpenCTI, OpenAEV, OpenCRQ) with its number of syncs, then the rows typed by hand, imported from CSV, written through the API or kept by an agent. Each source shows one chip per section it fills (primary assets, software inventory, assets, asset groups) with its number of rows; a chip opens that section's tab, filtered on the source where its table has a `Source` filter. `Add a sync` opens the import stepper: pick a section and a platform, preview the rows, then pick the schedule (`Once` or a repeating one). With no source yet, the panel says where to start.

## Edit the profile

Select `Edit`, change what you need, then `Save`. `Cancel` drops your changes.

Above the form, a box lists the fields not filled yet: the same list agents report. The fields are:

- `Organization name`, `Organization size` (a band of employees), `Sector` and `Sub-sector`.
- `Regions of operation`: two-letter country codes, separated by commas (`FR, DE, US`).
- `Annual loss threshold` and `Approval threshold`: your risk appetite, as amounts. They, the currency, the loaded hourly rate and the **CTEM case sync** card are on **CTEM > Cases > Configuration > Risk and response**: everyone who sees Cases reads them; administrators edit them there with the same `Edit` and `Save`.
- `Currency`: a three-letter currency code (`EUR`), and `Loaded hourly rate`: the cost of an hour of your team's work.
- `Ticketing integration` and `Ticketing project`: where CTEM cases become tickets (for example `jira` and `SEC`). The target counts as filled only when both are set. Both sit at the top of the **CTEM case sync** card, before the rules that say how a case opens, updates and closes its ticket.
- On a Jira target, the card also sets **Project fields by severity** and the **Default assignee**. A project field is one of the project's create-screen fields (for example a service desk's own Severity field) with a value per case severity, picked from the values the field offers; every ticket carries it on create and update. The default assignee is a user picked from the project's assignable users; new tickets are assigned to them, and a person who reassigns a ticket keeps it. A value Jira does not accept is refused at save on the control that holds it. When the project's fields or users cannot be read, the card says why (for example an integration that is not authorized) with a link to **Integrations** and a **Retry** button. ServiceNow targets do not show these settings.

The **Priority intelligence requirements (PIRs)** are not on this page: pick them on **CTEM > Cases > Configuration > Exposure policy > Prioritization policy**, next to the two PIR score thresholds (`PIR score minimum: vulnerabilities` and `PIR score minimum: threat activity`). The list is picked from the PIRs of your connected OpenCTI: it filters the two PIR playbooks and raises the context score of a threat or a vulnerability flagged in one. Select `Edit` on the card, change the list, then `Save`.

PIRs need **OpenCTI Enterprise Edition**. With an OpenCTI Community Edition, the Intelligence policy card says so and XTM One asks it for no PIR. After the upgrade of OpenCTI, its PIRs appear within an hour, or at once with **Refresh now**: there is nothing to restart.

The **Prioritization policy** card of **CTEM > Cases > Configuration** sets which criticality puts a finding in scope:

- **Minimum asset criticality**: the level the asset must reach on its own, typed or declared on it, else given by its asset groups. `High` by default.
- **Minimum primary asset criticality**: the level a primary asset must reach for the assets that support it. `Any criticality` by default: no minimum of its own, the primary asset is held to the asset minimum.
- **How the two combine**: `Either one is enough` (default), `The asset's own level first` (a known asset level decides alone, the primary asset decides only when it is unknown), or `Both are required` (the same asset meets the two minimums).

Example: a critical asset that supports a low primary asset, with the minimums at High and Medium, is in scope with the first two choices and not with the third. The card states the resulting rule under the three settings. With no primary asset configured, the asset minimum decides alone.

After one of the three changes, the signals on the watchlist for their criticality are checked again, and the page says how many. Cases open a few at a time.

A value that is not valid (a region that is not a country code, an amount that is not a number) is refused, and the message names the field.

### Pause and resume CTEM case opening

The **Case opening** switch sits in the toolbar of **CTEM > Cases**, beside **Group by** and **Views**, and on the header of **CTEM > Signals > Sources**, for administrators. It is on by default. Hover it to see how many confirmed signals are waiting while it is off.

- **Off**: a confirmed signal opens no case, and nobody can [open one by hand](../usage/ctem-signals.md#open-a-case-by-hand). It stays confirmed and waits; an empty Cases list says case opening is off. Case deadlines, announcements and the stall reminder keep running, and a case can still be split by hand.
- **On again**: every waiting signal opens (or joins) its case at once, without waiting for the next scheduled pass, and the Cases list fills while you watch.

Other users do not see the switch. Every change is in the audit log.

## Primary assets and business services

The primary assets are the assets that matter most to the business. Without them, agents cannot rank findings by business impact. In edit mode, `Add a primary asset` adds a row with:

- the primary asset's name;
- the `Business service` it supports;
- its `Owner`;
- its `Criticality`: `Low`, `Medium`, `High` (the default) or `Critical`.

A link icon marks a primary asset linked to an OpenCRQ asset.

## Primary assets and OpenCRQ

OpenCRQ rates the same business assets as primary assets. With OpenCRQ connected as a company-managed integration, the primary assets are an Inventory source: `CTEM` > `Inventory` > `Configuration` lists the OpenCRQ primary-asset sync next to the asset sources, with the same controls (enabled, schedule, last run with its counts, next run, `Run now`, errors). It is on and daily by default, and it links the supporting assets to their primary assets unless turned off.

- A primary asset you add or edit by hand, and a link you add or remove by hand, always win over the sync.
- Turning the source off stops the schedule; the rows it already wrote stay.

Renaming a primary asset in the form keeps its links to assets and asset groups. Removing one deletes its links. The change log (`GET /api/v1/inventory/changes`) records each link moved or deleted, with what it held. A script that renames primary assets sends `renamed_primary_assets` with the save: an object of new name to previous name.

The primary assets card names the source with the OpenCRQ icon and the time of its last sync. It has no OpenCRQ button: run or configure the sync from `Sources`. OpenCRQ is read with the access of the administrator who last saved the sync. See [XTM One in OpenCRQ](../usage/xtm-suite/opencrq.md).

## Software

The software inventory lists the products you run, so that agents can match vulnerabilities to them. `Add a product` adds a row with the `Product`, its `Vendor` and, optionally, its `CPE`: the standard product identifier that vulnerability records use, which makes the match exact.

When your assets carry their installed software (from a sync or an import), the software inventory agents read is built from it: one entry per product, with each version seen and the number of assets running it, and the sources that report it. The rows you typed stay: a product no asset reports (a SaaS application, a cloud service) keeps its own entry, and a CPE you typed wins over the one a source reports. `GET /api/v1/organization-context/software` answers the same list (the CTEM > Inventory > Software tab), and `GET /api/v1/organization-context/assets/by-software?product=` lists the assets running a product.

### Software from an SBOM

An SBOM (software bill of materials) lists what an application or a container image is made of. An administrator can import one on an asset with `POST /api/v1/organization-context/assets/{asset_id}/sbom` (a CycloneDX JSON or SPDX JSON file in the `file` field): its components join the asset's software with the source `sbom`, with their CPE and package URL when the SBOM gives them, and with the component that bundles them (the NGINX inside an ingress controller image, for example). A component without a version is listed as `unknown`. Importing the same SBOM again replaces what it gave; another SBOM on the same asset adds to it. The SBOM stays with the asset when a sync merges it with another record. A file over 10,000 components is refused: split it per application or image.

### How one asset is matched across sources

The same device read from two sources (an endpoint manager and OpenAEV, for example) is one asset when they share a strong identifier: hardware serial, cloud resource id, code repository path, managed device id, MAC address, FQDN or hostname, in that order by default. A code repository is matched on its path (`github.com/owner/repo`, read from its URL or from a name such as `Owner/Repo`, whatever the case or a trailing `.git`), so the repository OpenAEV lists and the one GitHub or GitLab sends are one asset; two repositories with different GitHub or GitLab ids are never merged on the path. An IP address alone never merges two assets. A website and a device are never merged on a short name alone: a computer named `dell` and the site `dell.apps.example.com` are two assets, each naming the other as a possible match, unless they share an FQDN or a stronger identifier. If a server and its site are one asset for you, merge them by hand: your choice is kept. For some devices, often Macs, Microsoft Intune gives its own record id where the Entra device id belongs. That id is not used as a device id: the device joins the same machine of another source on a serial number, on a MAC address and host name they share, or on its name when no other device has it. When two devices have the name, the assets stay apart as possible matches, and you can merge the right pair by hand. Each field shows the value of the source that ranks first for it (by default the endpoint manager or EDR for the operating system and software, OpenCRQ for criticality, OpenAEV for exposure), and every source's value is kept. An administrator can change the order of the identifiers, leave one out, or change the source order of a field in the profile's `asset_identity` part; `GET /api/v1/organization-context/assets/identity` shows the saved settings, the defaults and what applies.

### Set the criticality of a synced asset

A signal on an asset whose criticality is unknown goes on the watchlist and opens no case. When no source sends one, set it yourself: in **CTEM > Inventory > Assets**, open the menu of the asset and pick **Update**, or select several assets and update them together. This takes an administrator. On a synced asset you can also set the environment, asset owner, asset group, description and tags; the other fields come from the source, and the form says so.

What you set is kept at each sync. When a source sends a criticality too, the source order above decides: by default OpenCRQ comes before a value set by a person, and a person before the other sources. After a save, the page says how many assets keep the criticality their source sends. The asset page says where the criticality comes from, and names the value that does not apply. To go back to the source's value, set the criticality to unknown. An asset with no criticality of its own takes the highest its asset groups give.

After the change, the signals on the watchlist for these assets are checked again, and the page says how many. Cases open a few at a time, so a change on many assets does not open them all at once.

## AI targets are assets

The AI your organization runs or exposes is an asset of category `AI target`, as in OpenAEV, with its subcategory (`LLM model`, `AI agent`, `MCP server` or `RAG pipeline`), provider, endpoint, model and modality. It is listed, filtered and synced in CTEM > Inventory > Assets like any other asset, and AI security work reads it from there: an agent reads them with the `assets_exposure` category and the query `category:ai_target`. The profile has no separate AI list: entries saved in it before were turned into AI target assets, linked to their OpenAEV record when they had one.

## Tracked organizations

A tracked organization is a provider, customer, partner or subsidiary your organization depends on or serves. The list under your own profile holds them; administrators add, edit and archive them.

### Monitor a tracked organization

Monitoring watches in OpenCTI the reports that contain the organization and the incidents that target it. Each one becomes an exposure event in [Signals](../usage/ctem-signals.md).

1. Open the organization and choose its **OpenCTI organization**.
2. Read the volume under **Monitoring**: how many reports and incidents named it in the last 30 days.
3. Turn on **Monitor this organization** and save.

To change several at once, tick them in the list and select **Turn on monitoring** or **Turn off monitoring**. Each organization shows its own result.

| State | Meaning |
| --- | --- |
| **Off** | Nothing is watched |
| **Connected** | The trigger exists in OpenCTI and watches this organization. Opening the organization reads it again |
| **Not watched** | Monitoring is on, but a requirement is missing. The state names it |
| **Error** | OpenCTI refused or did not answer. The state gives the reason, and XTM One tries again on its next check. If the trigger was deleted or changed in OpenCTI, turn monitoring off and save, then turn it on again |

Monitoring needs OpenCTI connected, the OpenCTI live listener turned on in the signal sources, and the organization linked to an OpenCTI organization. The window names what is missing and links to the page that fixes it. The listener can be turned on before any organization is monitored, with third-party events as the only OpenCTI events it reads: it then shows `No organization monitored` until you turn on the first one.

Turning monitoring off, archiving the organization or removing its OpenCTI link stops the watch. The trigger is shared by every monitored organization and is removed from OpenCTI with the last one. Events already recorded are kept.

### Primary assets that depend on it

**Primary assets that depend on it** decides whether an event about the organization opens a case. For example, link your password manager's vendor to your secrets vault.

- With a primary asset linked, an event can open a case, which takes that asset's criticality. Your exposure policy still applies.
- With none, the event stays on the watchlist.
- Linking a primary asset decides the events already on the watchlist again, a few at a time, under the same limit as any other change of your profile.

The link follows a primary asset you rename or merge, and goes away with one you delete.

## Saving and the audit log

The profile is one record per organization, edited in place. Each save writes one entry to the audit log (**Settings > Audit log**) naming who saved, the source (the form, a script or an agent) and the fields that changed. When two administrators save at the same moment, the second save is refused: reload the page and save again.

Any signed-in user can read the current profile with `GET /api/v1/organization-context`; it answers the profile, its `revision` and when it was last saved (`updated_at`). Scripts send that `revision` back with `PUT` or `PATCH /api/v1/organization-context`: when someone saved since, the answer is 409 and nothing is saved. The profile carries its own fields only: assets and asset groups are read and written with `/api/v1/organization-context/assets` and `/api/v1/organization-context/asset-groups`, and the profile answers how many there are in `row_counts`. A save never changes an asset row, and a row list sent with it is ignored and named in `ignored_row_fields`. Assets keep their own history in CTEM > Inventory.

OpenCRQ is also an Assets source: an Inventory sync of its supporting assets brings their criticality, exposure, owner, groups and identifiers (hostname, device id, cloud resource id). A supporting asset that OpenAEV, Intune, Defender or GitHub also reports merges into the same inventory asset, and its criticality shows OpenCRQ's value first (an OpenCRQ `unknown` never replaces a known value; an administrator's precedence still wins). When OpenCRQ derives a higher criticality from the primary assets the asset serves, XTM One shows that level, marked as derived on the asset page with the security need and the primary assets behind it. A derived criticality never lowers the level of another source. It gives way to a value set by a person when OpenCRQ declares no criticality itself; when OpenCRQ declares one, the derived level keeps applying. It is never sent to another product as a declared one. Changing a criticality in OpenCRQ changes it in XTM One at the next run of the sync. Nothing is written to OpenCRQ.

## Import one section from a platform

**Settings > Organization > Import from the platforms** imports one section of the profile from one connected platform, with no model call, in five steps:

1. **What to import**: assets, asset groups, software inventory, primary assets or PIRs. AI targets come in with the assets (category `AI target`).
2. **Source**: the platforms that hold this section, shown with their logo. A platform that is not connected or not readable with your account is shown greyed, with the reason.
3. **Filters**: each value is picked from the platform itself, never typed.
4. **Mapping**: each profile field with the platform attribute it reads, its fallback, and an example taken from the platform. The fields the platform does not provide are listed: rows keep what you typed for them.
5. **Preview**: the platform's own count, then the rows that would be new, updated, unchanged or skipped. Nothing is saved before **Import**. When the platform cannot be read, the preview says so with the reason: the permission the integration lacks (for example the CrowdStrike Falcon *Host groups: Read* scope), an integration that is not connected, an HTTP status or a timeout. A platform's own error text is never shown.

| Section | Platform | Filters |
|---|---|---|
| Assets | OpenCTI | labels, markings, author, creator, category, subcategory, criticality, exposure, environment, platform, created on or after |
| Assets | OpenAEV | asset groups, tags, category, subcategory, criticality, platform |
| Assets | OpenCRQ (supporting assets, with their criticality, exposure and identifiers) | tenant, name contains, category, subcategory, lowest criticality |
| Assets | Wiz (virtual machines, containers, container images, Kubernetes clusters, serverless functions, buckets and databases, with the technologies Wiz detected on each as software) | resource type, cloud platform, cloud accounts, Wiz project, skip software |
| Assets | Microsoft Defender for Endpoint (machines, their software and identifiers) | OS platform, sensor health, exposure level, last seen, device owner |
| Asset groups | OpenAEV | tags, name contains |
| Asset groups | Microsoft Intune (Entra device groups), Tanium (computer groups), CrowdStrike Falcon (host groups), ServiceNow (business services), Wiz (projects, with their resources as members) | name contains |
| Software | OpenAEV | security platform type |
| Primary assets | OpenCRQ | lowest criticality, tenant |
| PIRs | OpenCTI | the PIRs to import |

An asset group read from a platform brings its members, kept in sync at every run: an asset leaving the group in the platform leaves it here, a member added by hand stays. A member the inventory does not hold yet is counted as not in the inventory. Intune groups are the Entra ID security groups that hold Intune devices (user groups are left out); the Intune integration then needs the Graph permissions `GroupMember.Read.All` and `Device.Read.All` besides `DeviceManagementManagedDevices.Read.All`. CrowdStrike needs the Host groups: Read scope. ServiceNow groups are the business services, their members the hardware CIs related to them in the CMDB. Import the assets of the same platform first: a group binds its members to the assets that platform brought.

The Intune and Microsoft Defender for Endpoint asset imports have a **Device owner** switch, off by default because the owner is personal data. On Intune it copies the device's primary user. On Defender it reads each machine's logged-on users (one call per machine, 5,000 machines at most, in parallel) and keeps the account of the user whose most used machine it is, else the one seen last; network-only logons never count, and the Defender application then needs `User.Read.All`. A machine whose users could not be read keeps no owner and is tagged `owner:unread`, the sync goes on; a machine with no user seen is tagged `owner:none_seen`, so an agent can tell a missing read from a device nobody uses. When Intune and Defender report the same device, the Intune primary user is the owner and the Defender account the fallback.

OpenCTI Systems carry a category, a criticality, an exposure, an environment, an owner and a platform from the OpenCTI release that ships OpenCTI-Platform/opencti#19943; the import reads them. On an older OpenCTI those filters are hidden and every System takes the type you pick on the filters step, which is otherwise used only for Systems with no category. The owner falls back to the System's author; the platform and the markings are kept as `platform:` and `marking:` tags.

Every row of every list section (primary assets, software inventory, assets, asset groups) records where it comes from: its **source** (`manual` when typed, `csv`, `api`, `agent:<agent id>`, or the platform: `opencti`, `openaev`, `opencrq`), its id in that platform (`external_id`) and the sync that wrote it (`sync_id`). A primary asset saved with only its OpenCRQ link reads as a row of that platform.

An import can run again with the same or other filters. A row a previous import from the same platform wrote is updated, never duplicated, and the fields a person added that the platform does not send (a primary asset's business service and linked assets, an owner the platform leaves empty) are kept; a row typed by hand, uploaded as CSV or written through the API is never overwritten. Rows a previous import wrote that the platform no longer returns with these filters are listed as **no longer in** the platform: they are kept unless you switch on their removal. A scheduled sync that keeps them says how many assets it wrote are **no longer returned** since its last run, and a CTEM patch case then shows such a device as an **Old reading** with the date of its last version instead of Exposed. A sudden large number usually means that a filter or a permission changed. Each import is recorded with the platform, the filters and the time of the read. Scripts use `GET /api/v1/organization-context/import/options`, `POST /api/v1/organization-context/import/preview` and `POST /api/v1/organization-context/import/apply` (`remove_gone` removes the rows no longer in the platform).

An asset is one real thing whatever the number of platforms that report it. When a platform sends an asset named like a row another source wrote (typed by hand, or read from another platform), the import adds it as a second record of that asset instead of skipping it, and the asset list shows it once, with each platform it comes from and, for every field, which source set the value. Records are joined on their serial number, cloud resource id, code repository path, device id, MAC address, fully qualified name or host name; an IP address alone never joins two records. An administrator can merge records the keys did not join, or keep apart two records they joined (`POST /api/v1/organization-context/assets/decisions`, removed with `DELETE` on the same path and the decision id); both are kept across syncs and written to the audit log. A row typed by hand needs an external id before it can be merged or kept apart, because without one it is known only by its position in the list.

## Keep a section in sync

Every import is a **sync** (#5308): there is no import apart from one. On the import's preview, pick the schedule, then select **Import** (schedule **Once**) or **Import and keep in sync** (a repeating schedule). A Once sync runs at once and stays listed in **Sources and syncs** like any other: **Edit** changes its filters or turns it into a repeating schedule, and the sync keeps its id, its owner and its rows (no row turns manual). Only the sections the import feeds can be synced: assets, asset groups, software inventory, primary assets and PIRs. The name, sector, regions, size, currency, risk appetite and the other typed fields are never synced.

A sync keeps the source, the filters, the batch type, the choice for the rows that left the platform (removed by default: a deletion upstream deletes the row in XTM One; switch it off to keep them), its exclusion list (`excluded_external_ids`: the platform's rows it never imports, a stored copy included) and a schedule:

- **Once**: it runs when it is saved, then has no next run until it is run again or edited to a repeating schedule.
- **Hourly**, at a minute of the hour.
- **Daily**, at a time in a time zone.
- **Weekly**, on a day at a time in a time zone.

A section can carry several syncs, for example one per source or one per filter set. **Sync all** is one more schedule that runs every enabled section sync in the order they were saved. **Run now** queues a sync: the scheduler runs it within a minute, one sync after the other, without moving its next scheduled run. **Run all syncs** queues every enabled sync of the page the same way. While a sync runs its row reads **Running**, its icon turning, its last run **Running since** the start time, and its controls are off until it ends; a sync waiting for the scheduler reads **Queued**. A sync that meets another writer of the organization's assets (an agent, an import) waits behind it, queued, and is never recorded as failed. The page header counts the syncs running and queued.

Every person with a CTEM right reads `CTEM` > `Inventory` > `Configuration` (the sources, the syncs, their history, Asset matching and Stale and removed assets), read-only; adding, editing, running and deleting a sync stay with administrators.

### Stale and removed assets

Two ages, set by an administrator in `CTEM` > `Inventory` > `Configuration`, say what happens to an asset no source sees any more. Both count from the newest date any of its sources saw it:

- **Stale after** (30 days by default): the asset stays in the inventory, marked **Stale asset** in the list and on its page, and the list filters on it. Signals and cases follow the same limit.
- **Removed after** (90 days by default, on by default): the asset leaves the inventory at the next daily check. Saving a change to either age starts that check within minutes. Switch it off to keep every asset.

The card counts the assets concerned today, before you save.

Some assets stay whatever their age: one a person, a CSV or an agent added, one with no last seen date, one that a cloud, code, CMDB or identity source still lists, and one whose source failed, is paused or has not run since.

A removed asset comes back by itself when a source sees it again, with the owner, groups, tags and primary asset links people had set. A platform that only repeats an old date, or gives none, does not bring it back. The audit log says once per run how many assets were removed and names the first 50; the inventory change log lists every one and restores it.

!!! warning "First run after an upgrade"
    The first daily check removes every asset unseen for 90 days, and it can run within minutes of the upgrade. To keep them, set **Stale after** above their age before you upgrade (an asset is never removed before it is stale), then switch the removal off once the upgrade is done.

**Settings > Organization > Syncs** lists them: the section, the source, the filters, the schedule, the last run (when, rows added, updated and removed, or its error on hover), the next run, the status (**Enabled**, **Paused** with its reason on hover, **Disabled**) and the enabled switch, with **Run now**, **Edit** (schedule and switch) and **Delete** on each row. **Add Sync all** appears once a section sync exists. Deleting a sync stops its schedule; the rows it imported stay in the profile.

Each run follows the import rules:

- A run saves the profile only when something changed. The save names the sync and the administrator who saved it in the audit log.
- A row typed by hand, uploaded as CSV or written through the API is never overwritten.
- A run reads with the platform token of the administrator who saved the sync. When that administrator is no longer active or no longer an administrator, or the platform token is missing or revoked, the sync pauses and shows the reason. Saving it again resumes it with your own token.
- Two runs of one sync never overlap.
- A run whose read was cut (more rows than one run reads) or failed removes nothing.
- The rows a run writes carry the sync's id; a row whose id is on the exclusion list is left out and its stored copy removed. The last run counts the excluded rows.
- Every run that changed the profile or failed, and every change to a sync, is written to the audit log. `GET /api/v1/organization-context/syncs/{id}/history` answers the last of these events for one sync (when, who, the trigger, the counts, the error).

### Delete a sync and its rows

Deleting a sync asks what becomes of the rows it wrote (`DELETE /api/v1/organization-context/syncs/{id}?rows=`):

- **leave** (the default): the rows stay as they are, still attributed to the platform (never turned manual); the next sync of the same platform and section takes them back.
- **purge**: only the rows this sync wrote are removed. A row typed by hand, or written by another source, is kept, even when it has the same name.

`GET /api/v1/organization-context/syncs/{id}/rows-preview?mode=purge` counts and names the rows first, and the rows of other sources with the same name that are kept. A purge saves the profile and is written to the audit log. Rows are never handed over to people from here: a row typed by a person is edited in its inventory table.

### Sources

`GET /api/v1/organization-context/sources?scope=profile|inventory` lists every source of rows, sorted by name: its name (OpenAEV, Microsoft Intune, the agent's name), the agent that last wrote its rows when the profile names it, its rows per section and its syncs. Sources carry no kind (#5308). **Sources and syncs** shows one line per sync; a source no sync feeds (rows an agent writes, or rows a deleted sync left) is one line with the same **Delete**, which purges its rows: `GET /api/v1/organization-context/sources/{source}/rows-preview?mode=purge` then `POST /api/v1/organization-context/sources/{source}/rows` with `{"mode": "purge"}`. Rows entered by hand are never purged.

### Sync direction

Each sync has one direction and one master, never a free two-way merge:

- **Inbound** (the default, and every sync saved before directions existed): the platform is the master. Its rows are read-only in XTM One and follow the platform.
- **Outbound**: the XTM One list (typed, CSV, API or maintained by an agent) is the master. The platform rows this sync created are created, updated and deleted to match it. A platform row the sync did not create is never touched, except the criticality of a primary asset already linked to it, which follows the profile.

An outbound run writes with the token of the administrator who saved the sync, like an inbound run, and every run is written to the audit log. A change of direction starts clean: the new direction does not take over the rows the previous one created.

| Section | Platform | Directions |
|---|---|---|
| Primary assets | OpenCRQ (supporting assets) | Inbound, Outbound |
| Assets | OpenAEV | Inbound (outbound planned) |
| Asset groups | OpenAEV | Inbound (outbound planned) |
| PIRs | OpenCTI | Inbound (outbound planned) |
| Assets | OpenCTI | Inbound: Systems are owned by OpenCTI connectors |
| Assets | OpenCRQ (supporting assets) | Inbound, Outbound: each XTM One asset is written through OpenCRQ's identity matcher, so an asset OpenCRQ already holds gets XTM One as an extra source instead of a duplicate. The push needs an OpenCRQ version that serves it (OpenCRQ #669); an older one refuses the run and writes nothing. The first and last seen dates are sent when the OpenCRQ version takes them (OpenCRQ #1097). |
| Assets of category AI target | OpenAEV (AI targets) | Inbound, Outbound: XTM One-owned AI target assets are created and updated in OpenAEV |
| Software | OpenAEV | Inbound: the software inventory is read from OpenAEV agents |

### What each platform feeds

The source x section x direction matrix, read from the platform APIs the syncs call:

| Platform | Section | What a run reads | Directions |
|---|---|---|---|
| OpenAEV | Assets | Endpoints (`POST /api/endpoints/search`): name, category and subcategory, criticality, exposure, and since #1134 S4 the freshness: **last seen** (`asset_last_seen`) and **status** (`asset_status`: active, inactive, agentless, or stale when unseen past the tenant's threshold) | Inbound |
| OpenAEV | Asset groups | Asset groups (`POST /api/asset_groups/search`) | Inbound |
| OpenAEV | Assets of category AI target | AI targets (`POST /api/ai_targets/search`) | Inbound, Outbound |
| OpenAEV | Software | Security platforms (`POST /api/security_platforms/search`) | Inbound |
| OpenCTI | Assets | Systems, with the OpenAEV taxonomy when OpenCTI carries it | Inbound |
| OpenCTI | PIRs | Priority intelligence requirements | Inbound |
| OpenCRQ | Primary assets | Supporting assets at or above the minimum criticality | Inbound, Outbound |

The freshness of an asset is the source's: it is read-only in XTM One and follows each run. When several sources describe one asset, the most recently seen record wins a field the precedence leaves tied. Not synced yet: an OpenAEV per-asset software inventory (OpenAEV exposes no software list on an endpoint today), OpenCTI organizations into tracked organizations (linked one by one from the tracked organization), and OpenCRQ risk tolerances (no profile field holds them).

In **Syncs**, the **Direction** column shows each sync's master, and **Edit** sets it: **Outbound** is offered only where the platform can be written, otherwise it is greyed out with the reason. Changing the direction shows that the new direction starts clean before you save.

`GET /api/v1/organization-context/syncs/directions` lists, per section and platform, the directions a sync may take and why outbound is not offered.

The syncs run on the platform's scheduler, with no model call, AI on or off. The API is `GET`, `POST /api/v1/organization-context/syncs`, `PUT` and `DELETE /syncs/{id}`, and `POST /syncs/{id}/run`; `direction` is `inbound` or `outbound`.

## Next step

[Users and groups](users-and-groups.md) explains how to manage who uses the platform.
