# CTEM proof know-how

Facts that help you choose how to prove a case. They are options, not an order: the asset, the integrations connected, the organization's recorded decisions and your judgment choose.

## Measuring a control, by asset type
- **Repository**: a code scanner connected to it (Aikido, GitHub Dependabot or code scanning).
- **IP or host**: a vulnerability scanner that covers it permanently (Tenable, Qualys, Rapid7, Wiz).
- **Cloud workload**: the Wiz scan of its cloud account; its findings carry the CVE and the installed version.
- **Endpoint**: the EDR policy or coverage that measures the control.
- **Network or web control**: the gateway policy that blocks the threat's domains, URLs or ports, measured by an OpenAEV scenario whose injects cross the gateway with PREVENTION expectations. For Zscaler, read `lookup_zscaler_url_categories`, `list_zscaler_url_filtering_rules`, `list_zscaler_firewall_rules` and `get_zscaler_url_lists`.
- **Any of them, from OpenAEV**: a recurring scenario with DETECTION or PREVENTION expectations on a technique the control covers, or generic vulnerability scanning (CVE output).

## What OpenCRQ books
- From OpenAEV: the result of an inject with a DETECTION or PREVENTION expectation on a covered technique, on a host mapped to the supporting asset, and CVE observations. A port-only scan gives it nothing.
- A one-off result expires after `evidence_health.max_age_days`; a scenario that repeats below that period keeps the evidence current.
- A scanner connected as a signal source (`list_ctem_signal_sources` on `code_flaw` or `new_vulnerability`) is a measuring source even when the software inventory lists no scanner. A repository the integration cannot read is an access gap to fix there, not a missing source.

## Reading what already covers an asset
- `get_openaev_asset_coverage` finds the scenarios, simulations and atomic tests that reach the asset directly or through a static or dynamic group. A scenario search by name misses those that run on its group.

## Making a port scan readable
- Scan a reachability control in the same run: a host known to answer on a port. If it answers, "all filtered" is a result; if it does not, the scanner's egress is at fault.
- `validation_reachability_controls` holds the organization's control when it declared one. Otherwise a host of the OpenAEV or attack-surface inventory known to answer, or the scanner's own egress check, works; pass it as `control` with its source (`inventory` or `egress_self_check`).
- With Nmap, `-Pn` keeps a host that drops ping in the scan.
- A UDP port needs a UDP check (`-sU`, or a probe of the service); a TCP connect says nothing about it, nor a UDP scan about a TCP port. Some OpenAEV instances hold no UDP-capable inject: a ticket to the owner is then a good route.
- A recurring scan is worth waiting for when its last run was conclusive for these hosts and the next one lands well before the SLA.
- An address outside the inventory that answers for the organization's name is first a question of ownership or DNS.

## Reading the collector check
- A `SECURITY_SYSTEM_COLLECTOR` row that is EMPTY means an expectation no collector can answer, on any enabled step of the scenario, even one the launch leaves out. The healthcheck answer names the unanswered expectations and when each collector last ran: look at both before proposing a repair.
- Only Detection and Prevention are scored through a collector. An unanswered Logging expectation keeps the row in error and changes no score.
