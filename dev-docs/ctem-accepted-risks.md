# Accepted risks: the ledger (#6744)

An accepted risk is a record of the CTEM loop: a decision a person took, with an owner, an end and a history. It is not a setting: the organization profile and the exposure policy hold none. Table `ctem_accepted_risks` (`models/ctem_accepted_risk.py`), one row per accepted risk, scoped to an organization and a vertical.

## What an entry says

- **What and where** (`covers`, a list of items): CVEs, the subjects a signal has (a threat, a device, an account), or a product or finding a person named (`named`). Each item says where it applies: `everywhere`, `place` (an asset or asset group by name), `devices`, or `no_device`. Never implied by an empty field. An item on a product covers every future flaw of that product.
- **Who**: `accepted_by_user_id` and `accepted_at`, apart from the owner (a person, a team, or a name). Unknown stays `None`; the owner is never used instead.
- **How** (`accepted_via`): `card`, `case`, `bulk`, `agent` (applying a person's answer), `direct`, `policy` (moved from the exposure policy).
- **Why** (`reason`, `reason_source`): the person's words, the card's text the person confirmed, or `none` when no reason was given.
- **Until** (`expires_at`): `None` only when a person said it has no end date. 90 days is the default, not a limit. An accept option carries its date as data (`accepted_until`: a day, or `none`), so the date shown is the date stored.
- **To confirm** (`to_confirm`): what the one-time fill could not establish. The entry does not cover it.
- **History**: every change, with who, when, why and the values before and after.

Status is computed (`status_of`): `active`, `ended` (before its date, by someone) or `expired`.

## The one question

`ctem_accepted_risks.covering` answers whether the entries in force cover **everything** a signal names, on **every** device it names. The scope gate, the hold before a case is joined or opened (`ctem_accepted_device.hold_on_accepted`), a merge, a join and the recompute ask it; nothing else rebuilds an acceptance.

- Several entries add up. One CVE or one device left over, and the signal goes on.
- An entry does not hold a signal that brings a fact it did not weigh (`facts`): known exploited, proof of exploitation, a PIR match, a CVSS rise of 1.0 or an EPSS rise of 0.1. The rule is the same for every entry, `everywhere` included. A fixed version is no new fact (#6407).
- Devices are compared through the inventory asset each name resolves to (`ctem_settled_devices.devices_covered`). When the inventory cannot be read nothing is decided and the next sweep reads the signal again.
- A held signal goes to the watchlist with `accepted_same_devices`, or `accepted_no_new_fact` when no device was compared, and the case of each entry records the sighting (`held_accepted`, #6714).

Code compares only what is exact. Which flaw is harmless is the fleet's judgement, from the operator decisions and the entries.

## An entry and its case

- Accepting a risk on a case writes the entry with what the case holds then. Accepting it again, or correcting its reason, date or owner, corrects the entry. Reopening the case ends it.
- A merge into an accepted case is never refused: what its entry does not cover, a flaw or a device, goes back to the scope gate, and the answer names it (`not_covered`, on the page and in `merge_ctem_cases`). A merged case the entry does not cover whole gives it no priority, and a pin a merge brought is no acceptance (#6726). The entry of an accepted case that is merged or deleted stays in force with no case.
- An accepted case takes no flaw its entry does not cover (`takes`, #6726).

## Changing an entry

`ctem_accepted_risk_edit`: `impact` says what a change will do and writes nothing (signals held, signals judged again, current signals reached, case reopened); `apply` does it. Ending, narrowing or reaching the date sets `recheck_at`, and `ctem_settled_recheck.accepted_due` sends the held signals back through the gate. A change of date keeps a re-read already due; once it is done, `recheck_at` is the end date again. Moving a date, a reason or an owner moves no signal. Widening closes no open case. No delete: an ended entry stays readable.

API `/api/v1/ctem-accepted-risks`: list (filters, search, sort, counts and facets on the server), read, add, `PATCH` (409 when the entry changed since it was read), `POST /{id}/impact`. Reading follows CTEM read access, and an entry of a case the reader does not see is counted in `hidden`. An entry of a case is changed by whoever may change that case; one of no case, or covering everywhere, by an administrator.

## Background work

In the case expiry pass (`ctem_background_passes`): `settle` closes the entries past their date, `complete_facts` records the scores an entry moved from the policy never had, and two fills run.

- `fill_cases` writes one entry per accepted case that has none, from the case history: only what the case held at the decision. It is the only reader of an acceptance from the history. A signal waits, undecided, while an acceptance of its organization has no entry yet (`fill_owed`). It opens, reopens and asks nothing.
- Its doubts: `merged_later` (came with a case merged after the acceptance), `device_count` (the title says another number), `not_accepted` (the option the person chose was no accept, #6752: nobody is named as its acceptor), `unread`.
- `fill_policy` moves a list an instance not yet updated saved in the exposure policy. The migration `a6744ledger01` moved the others. A save that still sends the list answers 409.
