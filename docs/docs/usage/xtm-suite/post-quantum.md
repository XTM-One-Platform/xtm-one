# The post-quantum journey with the XTM Platform

This page explains how the XTM Platform helps you find quantum-vulnerable cryptography on what you own, prove what each server negotiates, price what stays exposed, and track every migration until a retest shows it is done. XTM One runs the journey as one CTEM loop, with OpenAEV, OpenCTI and OpenCRQ each playing its own part.

## Why now

- In December 2026 the NSA published "Immediate Actions to Push Toward Post-Quantum", six ordered steps for organizations: inventory, TLS upgrades, trust modernization, certificates and signing, software and firmware, contain and monitor.
- Chrome intends to stop trusting certificate authorities on ECDSA P-256 keys from 15 March 2027. A chain that ends in such an authority needs a plan before that date.
- "Harvest now, decrypt later": traffic recorded today can be decrypted once a large enough quantum computer exists. Data that must stay secret for years is exposed now, not later.

RSA and elliptic-curve cryptography are not broken today. The point is the lead time: migrating key exchange, certificates and the software that uses them takes years, and data recorded today keeps its value.

## The role of each module

| Module | Role in the journey |
| --- | --- |
| OpenAEV | Proves and inventories your owned endpoints: the TLS and post-quantum readiness test reads, per host and port, the TLS versions accepted, the key exchange group negotiated (hybrid `X25519MLKEM768` or classical), and the certificate chain with its key and signature algorithms, sizes and expiries. The same test is the retest that closes a migration. |
| XTM One outside lens | Watches your attack surface passively: the scheduled attack surface pass reads what the internet sees of your owned domains and ranges (public hosts, ports, certificate names) and raises a signal on a new exposure or a drift. |
| OpenCTI | Brings context, not the inventory: threat context (actors and campaigns that record traffic or target your sector), hunting (certificates seen in intelligence and labelled quantum-vulnerable that match one of your names), and the monitoring of your suppliers and their post-quantum plans. |
| OpenCRQ | Prices "harvest now, decrypt later": a risk scenario for data recorded today and still valuable when decryption becomes possible, with the loss in money terms. |
| XTM One | Runs the loop: one migrate cryptography case per subject, routed to its owner, its ticket opened and kept in sync in Jira or ServiceNow, and closed only on a passing retest. |

!!! note "What depends on your deployment"
    The OpenAEV TLS and post-quantum readiness test is an injector: the steps that read it need it installed in your OpenAEV. The outside lens reads the attack surface providers connected to XTM One (Shodan and Google Threat Intelligence attack surface management today); a Censys reader is not available yet. A module or test that is not connected is reported as a blind spot, never as a result.

## Run the journey step by step

1. **Connect what you have.** Connect OpenAEV, OpenCTI and OpenCRQ to XTM One, and an attack surface provider in `Settings` > `Organization` if you want the outside lens. Declare your owned domains, ranges and primary assets in the [organization profile](../../administration/organization.md).
2. **Ask the CTEM Assistant.** For example:

    > Run the post-quantum readiness loop on our owned assets.

    The CTEM Assistant follows its built-in post-quantum readiness playbook, the six NSA steps in order.
3. **Inventory.** XTM One reads the OpenAEV results once a day, with the credential of the connection or, on an OpenAEV managed with the platform, as an administrator who has an account there. The page of the OpenAEV source (`Sources` in `CTEM` > `Signals`) says when they were last read, or why they were not. The assistant reads the OpenAEV TLS and post-quantum readiness results on your owned assets and the outside lens, and records one signal per exposed subject. OpenCTI adds context to those subjects; a certificate OpenCTI knows but none of your endpoints serves never becomes a signal of its own.
4. **TLS upgrades and trust modernization.** For each host it checks whether post-quantum key exchange is negotiated, and flags every chain that ends in an ECDSA P-256 certificate authority with the 15 March 2027 date.
5. **Cases.** Every quantum-vulnerable subject opens or joins one case titled "Migrate the cryptography of" and the subject, with the remediation kind `Migrate cryptography` on the case board. The case is routed to its owner, starts with a validation plan, and its ticket follows your ticketing settings like any CTEM case.
6. **Software, firmware and suppliers.** Components that cannot move yet are recorded on the case with the vendor they wait for; a vendor that must act first becomes a supplier event, which OpenCTI keeps watching.
7. **Contain and monitor.** For what stays exposed, OpenCRQ gives the "harvest now, decrypt later" loss. The loop keeps running: every migration case is retested.

The outside lens does not wait for the assistant: from its first reading of your TLS endpoints, the attack surface pass opens one **post-quantum readiness** case per asset group (the group of the declared asset, otherwise the owned domain the host sits under). The case lists the endpoints with a classical-only key exchange, those accepting a protocol below TLS 1.2, the certificates below RSA 3072 or on an ECDSA P-256 authority, and the endpoints whose key exchange the provider did not state, with that reason. It is high when an endpoint has a classical-only key exchange or accepts TLS below 1.2, medium when only certificates need work; a group whose endpoints are all hybrid gets no case. An OpenAEV TLS and post-quantum readiness result on an endpoint wins over the passive reading. The next pass updates the same case instead of opening a second one, and changes nothing when the set of endpoints is the same.

Follow the result in `CTEM` > `Signals` (see [CTEM signals](../ctem-signals.md)) and `CTEM` > `Cases`.

## Prioritize with your data classification

Harvest now, decrypt later hurts most where data stays sensitive the longest. When Microsoft Purview is connected to XTM One, a migrate cryptography case can take its inputs from the labels you already maintain, instead of numbers typed by hand.

1. **Connect Microsoft Purview** in `Settings` > `Integrations` (see [integrations](../resources/integrations.md)). Sensitivity labels and retention labels are read from Microsoft Graph; the data stores come from the Purview Data Map when a governance account is set. XTM One only reads: nothing is created, labelled or changed in Purview.
2. **Suggest from the case.** On a migrate cryptography case, `Suggest from data labels` maps each labelled data store to the inventory assets that expose it (cloud resource id, host name or FQDN, then name), and the assets to their asset groups. For each group it suggests:
    - the **classification**: the most sensitive label of the data behind the group;
    - the **sensitivity lifetime**: the longest retention label of that data; a sensitivity label without a retention period uses the default of its level (General 2 years, Internal 5, Confidential 10, Highly Confidential 25, Secret 30); Public data gets no lifetime;
    - the **decryption horizon**: 8 years unless you change it.

    Each suggestion lists its evidence: the store, the labels and how it was matched. A store that matches no asset is listed as not mapped, never attached to a guess.
3. **Confirm.** The case owner reviews the values per group, edits them if needed, and confirms. Only then does XTM One write the sensitivity lifetime and the decryption horizon to the case's OpenCRQ harvest now, decrypt later scenario (the longest lifetime and the shortest horizon of the confirmed groups), run the scenario again in OpenCRQ and record the expected loss of that run. When the run fails or takes longer than a minute, the inputs stay confirmed and the case stays unpriced until it is confirmed again.
4. **Order the work.** `CTEM` > `Cases` orders migrate cryptography cases by that expected loss, so the systems holding long-lived secrets come first.

Without Microsoft Purview nothing changes: the OpenCRQ scenario keeps the values entered by hand. Another data-security platform plugs in through the same data-context interface.

## What each finding means

| Finding | What it means | What happens |
| --- | --- | --- |
| Post-quantum key exchange not negotiated | The server answers with a classical group only: traffic recorded today can be decrypted later. | A signal marked quantum-vulnerable; a migrate cryptography case for the host. |
| Post-quantum key exchange negotiated | The server offers hybrid `X25519MLKEM768`. | No signal; it is the evidence a retest needs to close the case. |
| TLS 1.0 or 1.1 accepted, TLS 1.3 missing | The server keeps old protocol versions, or cannot negotiate the version post-quantum key exchange needs. | Recorded on the host's case as part of the TLS upgrade. |
| Certificate authority on an ECDSA P-256 key | Chrome intends to stop trusting the chain from 15 March 2027. | The authority, the chain and the date go in the evidence of the case. |
| Quantum-vulnerable key in the chain (RSA, ECDSA, ECDH, DH, DSA) | The certificate or key will need to move to a post-quantum or hybrid algorithm. | Joins the subject's migrate cryptography case. |
| Component without post-quantum support | The software or firmware cannot move until its vendor ships support. | The vendor dependency is recorded on the case; a supplier event is raised when the vendor must act first. |
| Module or test not connected | A step could not be measured. | A blind spot signal and a restore coverage case, so the gap is tracked. |

## Closing a migration case

A migrate cryptography case closes only on a passing retest: a new OpenAEV run or a new reading of the endpoint that shows post-quantum key exchange negotiated or the certificate replaced. A post-quantum readiness case closes when an attack surface pass reads every endpoint of its group hybrid. A ticket marked done, a change request or a statement is not proof. When no retest can run, the case stays open until a person decides to close it without one. A fleet whose autonomy level runs that decision alone (Low or Full autonomous) can close it too, unless a person asked to test first or the last retest failed.

A FIPS-validated deployment whose validated module does not include ML-KEM keeps classical key exchange until a validated module does: it is recorded as an accepted risk with an owner and an expiry, never as fixed.
