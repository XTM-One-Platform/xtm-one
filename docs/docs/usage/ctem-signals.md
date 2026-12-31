# CTEM signals

A CTEM signal is a change in your exposure: a new vulnerability on something you run, a host that answers on the internet when it should not, a leaked secret, a supplier named in an incident. Signals are where the exposure management loop starts: XTM One checks each signal against your scope and, when it matters, opens a case.

CTEM signals are part of XTM One with an Enterprise Edition license. They are a different feature from the signals of [Platform Health](health.md).

## Where to find signals

Open `CTEM` > `Signals` in the left navigation (the page address is `/ctem/signals`). You also reach it from the [Home dashboard](home-dashboard.md): the signal counters of the exposure loop, the signal sources button and the activity feed each open the page, filtered where it makes sense. A case shows the signal that opened it under `Opened by`.

The top of the page shows a summary strip: the signals of the last 30 days, the unmatched signals, the signals that opened a case, and the trigger paths that are connected, with the logos of their sources.

## Filter the list

- **State**: the buttons above the table filter on the signal's place in the loop, each with its count: `All`, `New`, `Confirmed`, `Unmatched` (the signal does not match an asset in your scope yet), `Discarded`, `Watchlist` and `Case opened`. A vulnerability named by another catalogue than CVE (an EUVD id, for example) is read as its CVE when OpenCTI knows one; with no CVE and no affected product known yet, it stays in `Watchlist` and is decided again once OpenCTI names one.
- **Trigger path** and **Source**: the filters of the table keep one or more trigger paths (see below) or one or more sources, for example `Shodan`.
- **Search**: the search box looks in the subject of the signal, its trigger path and its source.

Each row shows the subject, the trigger path, the source, and when the signal was first and last seen. Sort on any column; the list opens newest first. Click a row to open the signal's loop trace on the side: what the scope check decided, and the case it opened, if any. The filters and the open signal are kept in the page address, so you can share the link.

Select rows to triage them in bulk (for example move them to the watchlist or discard them) or add their assets to the inventory. A signal that opened a case cannot be selected: the case owns it.

## Open a case by hand

XTM One opens cases by itself for the signals it confirms. You can also open one yourself, whatever the scope check decided. You need the CTEM decide right, and a reason, which is kept in the history of the case.

- **From signals**: select one or more signals and choose `Open a case`, or open a signal and choose `Open a case` on its `Case opened` step. Before you confirm, the dialog says how many cases open, which open cases are joined, and which signals open none. Signals with the same fix share one case. You can select 100 signals at most.
- **From nothing**: on `CTEM` > `Cases`, choose `Open a case` and give a title, a priority, the affected assets if any, and an owner. Use it for an exposure no source reported.

A signal opens no case when its risk is already accepted, when it is already in a case, or when its assets do not run the product of the case. While an administrator has [turned case opening off](../administration/organization.md#pause-and-resume-ctem-case-opening), nobody can open one.

XTM One does not close a case you opened because of its own checks: when they find that it no longer applies, it proposes the close and a person decides.

## Lenses

Every signal is seen through one of three lenses:

- **Inside**: what runs in your environment, where, which version and configuration.
- **Outside**: what the internet can reach.
- **World**: advisories, threat intelligence, leaks and suppliers.

Each trigger path has a usual lens; a source may record a signal of a path through another lens.

## Trigger paths

The trigger path says what kind of change the signal is. There are twelve:

| # | Trigger path | Lens | What fires it |
|---|---|---|---|
| 1 | New vulnerability on a running version | World | A new or updated vulnerability that may affect what you run |
| 2 | Relevant new threat or actor | World | A threat actor, campaign or malware relevant to your sector or stack |
| 3 | Code or dependency flaw before production | Inside | A flaw in your code or dependencies, before it reaches production |
| 4 | Proven exploitable to a primary asset | Inside | A simulation proved an attack path to a critical asset |
| 5 | New exposure | Outside | Something you own answers on the internet when it should not |
| 6 | Stale or orphaned asset | Outside | An asset that no longer resolves or has not been seen for days |
| 7 | Attack-surface drift | Outside | A host or port on your attack surface that nobody declared |
| 8 | Mitigation regression | Inside | A security control that used to block an attack no longer does |
| 9 | Control or evidence decay | Inside | Evidence that a control works is older than its re-test delay |
| 10 | Credential or secret leak | World | A secret or an account of yours found in a leak |
| 11 | Third-party or sub-processor event | World | A report or incident naming a supplier or sub-processor you track |
| 12 | Blind spot or coverage gap | Inside | An asset that supports a risk scenario with no evidence at all |

The trigger path is shown on every row of the list and in the loop trace. Paths 5, 6 and 7 come from the attack surface pass (for example Shodan); paths 1 and 2 mostly from OpenCTI; paths 4 and 8 from OpenAEV; paths 9 and 12 from OpenCRQ.

An inventory asset raises path 6 only when its own sync looked for it again and did not find it. While that sync is off, failed or has not run on schedule, its assets are not judged stale; they are judged again after its next successful run. A sync set to run once never shows that an asset is gone: set it to repeat to be told. An asset on which the same source gave a finding or a signal within the threshold is not stale either. A signal raised before for one of these reasons is withdrawn by the daily check.

Wiz feeds four paths once a Wiz integration is connected and its source is turned on (each is off by default): path 1 from a vulnerability finding with a CVE on a cloud workload, reported by a Wiz automation rule or found by a read every 6 hours; path 3 from a cloud configuration finding; path 5 from an issue saying a resource is reachable from the internet; path 10 from a secret found on a workload, whose value is never read. A finding resolved, rejected or deleted in Wiz closes what it opened. Wiz threat detection issues are incidents, not exposure: they feed no path.

## One update, one case

When a source names the update that fixes a vulnerability, every vulnerability that update fixes goes into one case, with every device concerned: you deploy the update once and follow one case. When the source names no single update, the case is about the vulnerability alone.

A vulnerability fixed by a different update on each product line has one case per update. Each case page links to the others.

If you accept the risk of one vulnerability from the accepted risks page, it leaves the case of its update, and the case stays open for the others.

## Signal sources

The `Sources` button at the top right of the page opens the signal sources: for each trigger path, what feeds it and whether that source is connected. A path shows `Not connected` when no integration feeds it, and `Off` when the integration is connected but its scheduled pass does not run; `Turn on` takes you to the setting in `Settings` > `Organization`. `Back to Signals` returns to the list.

What a source reads is kept as an exposure finding before it is routed to a trigger path. Each findings source has its own reader on the daily schedule (scanners and EDRs, Microsoft Defender XDR, GitHub and GitLab): it reads every finding the integration reaches whether or not an asset sync is configured, and an asset sync never records findings. The `Last read` column of the sources and the source page show the reader's last run (rows read, findings written, matched and unmatched, assets created, the error) or `Not read yet`. Aikido and OpenAEV deliver their findings one by one: every hour each open finding is checked at the source, and one that was fixed, ignored or deleted there closes with its case member, while one that is open again reopens. `Ignored` and `Deleted` are states of their own, because neither proves a fix. The source page says when the last check ran or why it failed, and says when a source, such as OpenCTI, has nothing that closes its findings. After a read, each finding is matched on the inventory asset its identity keys name; on the source page, `Assets from findings` says what happens to a finding no asset matches: `Match only` (the default) keeps it without an asset, still pushable to the destinations; `Create in inventory` adds the asset from the finding's identity keys, owned by that source, and removes it once no open finding of that source sits on it. Switching a source from its asset sync to its reader keeps every finding's key, so nothing reopens or closes. Turning a source off on a path stops it from opening signals on that path, but keeps its findings; switching an integration's intake off stops reading it altogether. Findings that no path and no distribution destination used are deleted 30 days after they were last seen; an administrator changes the delay with `EXPOSURE_FINDINGS_UNUSED_RETENTION_DAYS` (see [Settings](../administration/settings.md)).

On the page of a finding, the arrow next to its source name opens it where it comes from, in a new tab: the alert in GitHub, the vulnerability in GitLab, the weakness in Horizon3, the finding in Wiz, the object in OpenAEV. A Microsoft Defender finding has no page of its own, so its arrow opens the device it is on, and says so. A source that sends no address, such as Aikido, shows no arrow. You need an account in that platform to see the page.

### What a source produces

The page of a source has a `Produces` card with one tile per item, in two groups:

- `Signals (30 days)`: vulnerabilities, threats, code flaws, misconfigurations, exposures, proven attack paths, secrets, leaked accounts, risky accounts, stale assets, controls that stopped working, outdated evidence, coverage gaps and third-party events. Each tile counts the signals this source recorded on that item in the last 30 days, and opens them in the signals list. The list filters by product, so with two integrations of the same product it shows the signals of both.
- `Inventory`: the assets, the software and packages, and the cryptography the source feeds.

An item the source can produce but does not feed today is greyed out and reads `Off`: route the source to one of its trigger paths, or turn on its inventory sync, to use it. `Off` only appears on an item that can be turned on. A tile can also hold signals on an item the source cannot produce: they are still counted, so the tiles add up to the signals of the source, and the tile reads `Recorded by an agent` when agents recorded all of them, or `Recorded another way`. There is nothing to turn on; select the tile to open the signals. The `Trigger paths it feeds` table counts the signals of this source alone. When the signals cannot be read in time, the page says so and offers `Retry`; it never shows zero instead.

The Sources list and the `Add source` dialog show the same items as icons, each named on hover, and the `Produces` filter of the list takes all of them, the items that only hold signals recorded by an agent or another way included.

A signal an agent records names the integration the agent read as its source. When an agent first names a source that cannot produce the finding, then records the same signal again and names the connected integration it read, the source is corrected; the state of the signal and its case do not change.

The cloud configuration findings of Wiz and Prisma Cloud are misconfigurations. They stay on the code flaw trigger path, and a destination that takes code flaws still receives them. Risky accounts of Microsoft Entra and Okta stay in XTM One: they are never pushed to a destination.

GitLab is a source you add, like GitHub. At upgrade, the GitLab integrations already connected are added for you if your organization had chosen its sources: one whose findings were read keeps being read, one whose findings were off is added paused.

### Destinations

An administrator can push findings to OpenCRQ, OpenCTI or OpenAEV through an outbound organization sync with findings switched on. Each destination shows the state of its last run (`OK`, `Error`, `Never run`, or `Module does not support this push yet` when the module is too old for it), the findings it pushed, withdrew and had rejected, and its last good push. A failing destination is also a Platform Health finding (`Findings destination failing`, see [Platform Health](../administration/health.md)).

Every destination takes the same filters: kinds of finding, severity, minimum CVSS score and the CISA KEV list. For OpenCTI, the Edit filters dialog also sets the markings applied to every object XTM One pushes (systems, software, vulnerabilities and their relationships). When a run pushes nothing, the card says whether the matching findings are already in the destination (nothing new) or whether no open finding matches the filters (nothing found). A run that could read only part of the findings withdraws nothing and says so; a vulnerability object is never deleted from OpenCTI, and a relationship another connector wrote too is never deleted. OpenCTI applies a withdrawal after it accepts it: XTM One checks at the next run that the object is gone, sends the deletion again when it is not, and reports it on the Health page after three attempts. Relationships that earlier versions left behind for findings already fixed are removed progressively by the scheduled runs.

To withdraw from one destination everything one source pushed, purge that source from the destination: the next run of its sync withdraws those findings, and the source stays out until it is restored. Purging a source never touches the findings XTM One keeps, nor what other sources pushed. The Prometheus endpoint exposes `xtmone_distribution_findings_pushed_total`, `xtmone_distribution_findings_withdrawn_total`, `xtmone_distribution_findings_rejected_total` and `xtmone_distribution_run_seconds` per destination.

## Who sees which signals

- An administrator sees every signal of the organization.
- A member of a group with a CTEM right sees every signal too: the view right reads them, the decide right also triages them and changes the cases. Your administrator sets these rights on the group.
- Anyone else sees only the signals they recorded themselves, through their own calls or their agents.

Signals recorded by the platform's own listeners and passes are visible only with one of the first two.

## Ask an agent about signals

The built-in CTEM agents (the CTEM Assistant and the discovery, prioritization, triage and threat agents) can list signals with the same filters: state, trigger path, lens, source. Any agent you give the CTEM read tools can do the same. For example, ask the CTEM Assistant:

> List the CTEM signals with lens outside and trigger path new exposure, stale asset or attack-surface drift, newest first, with their source and last seen date.

The agent sees what the person it acts for sees: when it answers with fewer signals than you expect, it says that the rest is outside that person's reach.

## Next step

Follow what a signal became in its case: open `CTEM` > `Cases`, or the case named in the signal's loop trace.
