# Accepted risks: the ledger (#6744)

An accepted risk is a record of the CTEM loop: a decision a person took, with an owner, an end and a history. It is not a setting: the organization profile and the exposure policy hold none. Table `ctem_accepted_risks` (`models/ctem_accepted_risk.py`), one row per accepted risk, scoped to an organization and a vertical.

## What an entry says

- **What and where** (`covers`, a list of items): CVEs, the subjects a signal has (a threat, a device, an account), or a product or finding a person named (`named`). Each item says where it applies: `everywhere`, `place` (an asset or asset group by name), `devices`, or `no_device`. Never implied by an empty field. An item on a product covers every future flaw of that product.
- **Who**: `accepted_by_user_id` and `accepted_at`, apart from the owner (a person, a team, or a name). Unknown stays `None`; the owner is never used instead.
- **How** (`accepted_via`): `card`, `case`, `bulk`, `agent` (applying a person's answer), `direct`, `policy` (moved from the exposure policy).
- **Why** (`reason`, `reason_source`): the person's words, the card's text the person confirmed, or `none` when no reason was given.
- **Until** (`expires_at`): `None` only when a person said it has no end date. 90 days is the default, not a limit. An accept option carries its date as data (`accepted_until`: a day, or `none`), so the date shown is the date stored, on every decision of a case; one that has passed is refused, never replaced by the default (`ctem-cases.md`, #7270). On the accept-risk card that field is also what makes the option the accept (`ctem-cases.md`, #6752).
- **To confirm** (`to_confirm`): what the one-time fill could not establish. The entry does not cover it.
- **History**: every change, with who, when, why and the values before and after.

Status is computed (`status_of`): `active`, `ended` (before its date, by someone) or `expired`.

## The one question

`acceptance_cover.covering` answers whether the entries in force cover **everything** a signal names, on **every** device it names. The scope gate, the hold before a case is joined or opened (`accepted_sightings.hold_on_accepted`), a merge, a join and the recompute ask it; nothing else rebuilds an acceptance.

- Several entries add up. One CVE or one device left over, and the signal goes on.
- **What was known** (`facts`, #6885, `accepted_risk_facts`): the flags and scores at the acceptance, each score by source (`by_source`). They are read from what the case recorded of a signal, from a signal not seen again since, else from what the scope gate read before the acceptance. A figure nobody read is absent or `None`, never `False` or zero: it is no news, so the signal is held, and `complete_facts` records the first one read as the baseline. On the entry of a case that figure may have appeared after the acceptance, so it goes to `to_confirm` (`later_facts`) with a history line. A score is compared with those of its own source (#6438).
- An entry does not hold a signal that brings a fact it did not weigh (`facts`): known exploited, proof of exploitation, a PIR match, a CVSS rise of 1.0 or an EPSS rise of 0.1. The rule is the same for every entry, `everywhere` included. A fixed version is no new fact (#6407).
- Devices are compared through the inventory asset each name resolves to (`settled_devices.devices_covered`). When the inventory cannot be read nothing is decided and the next sweep reads the signal again.
- A held signal goes to the watchlist with `accepted_same_devices`, or `accepted_no_new_fact` when no device was compared, and the case of each entry records the sighting (`held_accepted`, #6714).

Code compares only what is exact. Which flaw is harmless is the fleet's judgement, from the operator decisions and the entries.

## An entry and its case

- Accepting a risk on the case page, or in bulk, writes the entry with what the case holds then. On a decision card it is what the card listed (below). Accepting it again, or correcting its reason, date or owner, corrects the entry. Reopening the case ends it, and so does the proof that all it covers is fixed (below).
- A merge into an accepted case is never refused: what its entry does not cover, a flaw or a device, goes back to the scope gate, and the answer names it (`not_covered`, on the page and in `merge_ctem_cases`). A merged case the entry does not cover whole gives it no priority, and a pin a merge brought is no acceptance (#6726). The entry of an accepted case that is merged or deleted stays in force with no case.
- An accepted case takes no flaw its entry does not cover (`takes`, #6726).

## What a decision card accepts (#7282)

`services/ctem/decisions/accept_card.py`. A card of a case with an option that accepts the risk (the accept-risk card, a remediation decision, any other gate) says what accepting covers, and the answer covers that.

- **The line**: `Accepting covers 4 devices: srv-a, lap-b, lap-c, lap-d.` The counts come first and no cut takes them; past five names, or 120 characters, the rest is counted. Two names of one asset are one device. The flaws are named when there is more than one. With no device it names the threat, the account or the product. It comes from `case_items`, the function that writes the entry. It is never the reason of the acceptance.
- **The data**: `payload.accept_covers` of the decision item (`OFFER_KEY`). The answer reads it, never the line. Only the platform writes it: a payload an agent sends keeps the stored one.
- **Each write of the card** computes both again and replaces the earlier ones, whatever its agent wrote. When the card then covers more, its `revision` goes up, so an answer to the card as it was is refused. The filing agent gets the same list, longer, in the warnings of its write (`notes` on `decide_ctem_case_remediation`).
- **At the answer**, the entry covers what was listed **and** is still held: each flaw on its own devices. Anything else, a device, a flaw on a listed device or a case merged in, is not accepted: its open signals leave the case for the scope gate and the history names each. A source issue with no signal leaves at the next recompute. If the inventory cannot be read, only a name written the same is a listed device.
- The same rule holds however the answer is applied: at once, in free text, or later by an agent (`answered_acceptance`).
- **A threat, or another subject that is no device**, is held on its subject whatever the device, so its line says it is accepted on any other device too.
- **A device a check proved exposed (#7465, #7484)** is a device of the case, so the card names it with those the signals name, and the ledger and the asset table say the same. `cases/proven_devices.py` reads these devices off the asset table of the case, only on a case led by its checks, so the newest conclusive check decides and a later pass takes a device off. Another name or an address of a covered device is that device (`left_out`).
- **An accept that leaves such a device out (#7465)** is the answer to a card that did not list it: a card filed before #7484, or a server proven after the card. It accepts what the card covers and keeps the case open. The entry has `origin` `direct` and names the case: it holds until its date or until someone ends it, whatever the state of the case. A note in the history names the devices left. An answered case goes back to `analyzing`, the answer is applied once, and it does not hold the next card (`held_decision`). That card covers the devices left too; its accept ends the first entry, writes one for all, and closes the case. A case accepted on its own page is accepted whole, the proven devices by name.
- **A server proven after the case was accepted (#7484)** reads as exposed in the asset table, never `accepted`: the entry of the case does not name it.
- **A reference** (`openaev asset <id>`) is a device only when nothing else names one. An entry stored before #7465 with a reference among its names is read the same way (`stored_devices`).
- **On a case accepted already** the line lists the entry as it is: an accept renews its reason, date and owner. An agent that asks to add to it says so in its text and applies the answer with `update_ctem_accepted_risk`.
- **A card filed before #7282** has no such data: its answer covers what the case holds then.

## When the flaw is fixed (#6841)

`accepted_risk_fixed`. When everything an entry covers is proven fixed, the system resolves the case and ends the entry in the same transaction, with the reason `fixed: <evidence>`. No card and no person. The entry stays in the history.

The closes that resolve an open case do it (a source close, the source recompute, a conclusive check, a covered blind spot, the unaffected pass), with the proof they already ask. `accepted_risk` is not in `OPEN_STATES`. An acceptance asks more than an open case:

- **Nothing it covers is open at its source**: the findings of the case, and the signals the entry holds off every case. A held signal with no finding to read counts as open.
- **Each closed member was closed by a proof** (`is_proof`): its source, or the version the inventory runs. An archived asset, a rescope, a stale device and a person's close are none.
- **A read that fails holds the close** (`source_close_hold(strict=True)`), where it holds nothing for an open case.
- **No source finding** (a case opened from the software inventory): every device read whole after the acceptance, seen by a source since, and without the product or on the fix (`_accepted_hold` of `case_unaffected_close`). One missing read keeps the case.
- **Without the product** proves a removal only when the inventory listed it there before (#6862, `accepted_presence`). The inventory keeps no history of a device, so each case sweep records on the accepted case which source record listed which product and version on which device (`listed_software` events, never served in the history). The case resolves when every record known to have listed one was read whole again, after that and after the acceptance, and lists it no more; its close says which source, and both dates. A source removed, a device its source stopped returning, a read that failed, an empty list and one cut at its cap prove nothing. With no presence recorded the case stays accepted. An open case does not ask this. The removal of one product says nothing of another: each product of the case that the device's own signals name must have been listed, and each product with a fix when they name none.
- **The version a signal reports** (`running_version`, #6264) holds an accepted case until it is proven removed the same way: the inventory listed that very version on the device, and every source that listed it was read whole without it since the acceptance and since a signal last reported it. With no fix on the case, the products are those its signals name. Another version left on the device keeps the case, unless it is on the fix or outside every affected range known for the flaw. A version told in free text is never read.
- **A check** must be conclusive, no older than the acceptance, and never overrides a finding its source still lists.

A part fixed changes nothing: the case and its entry stay. At the end date a case with nothing left open resolves instead of returning to `new`.

**The flaw comes back before the end date** (a source that lists nothing for a day or two): the same entry is restored with its end date and the case returns to `accepted_risk`, with a history line and no card (`restore`, `restore_for`). Only when the system ended it as fixed, the case has not moved since, and the signal brings no fact the entry did not weigh. Otherwise the case reopens as any other. A stored `kev` of false may mean nobody read it, so a flaw already known exploited when it was accepted can reopen: one question too many, never a hidden exploitation.

**The case sweep** (`close_fixed_acceptances`) reads the state as it is, so it also resolves the cases whose members closed earlier, and those back in `new` by their expiry alone. A case a person or an agent touched since is left alone. A second run changes nothing. It also has the signals such an entry held read again once their source lists them again (`wake_returned`); until then they stay aside.

## Changing an entry

`accepted_risk_edit`: `impact` says what a change will do and writes nothing (signals held, signals judged again, current signals reached, case reopened); `apply` does it. Ending, narrowing or reaching the date sets `recheck_at`, and `settled_recheck.accepted_due` sends the held signals back through the gate. A change of date keeps a re-read already due; once it is done, `recheck_at` is the end date again. Moving a date, a reason or an owner moves no signal. Widening closes no open case. No delete: an ended entry stays readable.

API `/api/v1/ctem-accepted-risks`: list (scopes, filters, groups, search, sort, counts and facets on the server), read, add, `PATCH` (409 when the entry changed since it was read; `remove` and `add` change what it covers and keep the rest), `POST /{id}/impact`, `POST /impact` for an entry to add, `POST /bulk` and `/bulk/impact` to end or re-date several, each entry saved on its own. Reading follows CTEM read access, and an entry of a case the reader does not see is counted in `hidden`. An entry of a case is changed by whoever may change that case; one of no case, or covering everywhere, by an administrator.

## The page

CTEM > Cases > Accepted risks, `/ctem/cases/accepted-risks` and `/{id}`, opened from the header of Cases, from the case, from Governance and from the confirmation of an acceptance. No menu entry of its own.

- **Known exploited** (#6840) is read when the page, the list, the filter, the export or an agent asks, from the CVE facts the case page counts (`exploited_flags`). A flag nobody read is "Not known" (`unknown` in the filter), never "no". `facts.kev` is not that answer: it keeps what was known at the acceptance, and its `False` also means "not read". No pass raises it, so a signal that announces the flag is still a new fact, also when the flaw was already flagged at an old acceptance: one question too many, never a hidden exploitation.
- **What it covers** is shown by line (`lines_of`): a row whose flaws and devices are all in another row is not shown apart. `covers` keeps both, and a change acts on both.
- **Still reported** is read line by line, with the rule of the entry (`source_issues`): `2 of 5 open` from the reader's own read of the sources, with its time, else from what the case last recorded. On a case that has no source issue, a line reads the signals about it: one is open until its source closes it (`close_reasons.source_closed`, #6882). A signal closed for another reason (an inventory proof, a retirement) still counts as reported. "Not known" when nothing names the line, never "no".
- Every dialog shows the figures `impact` read for that change before it is confirmed. The signals of the entries changed are read whole, whatever the rest of the organization holds; 500 at most are compared with what other entries cover (`COMPARED_MAX`), and past that the figure is a minimum (`more`, `reaches_more`), written "At least N".
- **Signals held now** pages, searches and sorts on the server (`GET /{id}/signals`), and counts as `signals_held` does: a signal several entries hold is listed on the first to end.
- The whole state is in the URL (`ar_`): saved views, links and the notice open the same list.

**The notice before the end** (`accepted_risk_notice`): one per person in the notification bell, never one per entry. It goes out when the first of theirs has 14 days left and names all that end within 30. The person is who accepted the risk, else its owner, else the first active member of the owning team. An entry given a later date is told again before that one.

## The agents' tools

`services/builtin_tools/ctem_accepted_risks.py`, in the `ctem` group. The CTEM loop agents hold the two reads and the update by their slug; `record_ctem_accepted_risk` comes with the `ctem` tile only.

| Tool | Does |
|---|---|
| `list_ctem_accepted_risks` | the entries, first to end first: filters on status, flaw or product, place, owner, case, `expires_before`, text; paged; `hidden` counts the entries of cases the person does not see. A place also finds the entries that cover everywhere |
| `get_ctem_accepted_risk` | one entry whole: what it covers where, the person's words, its case, its history, the signals it holds |
| `record_ctem_accepted_risk` | an entry of no case, from a person's answered decision, once per decision; administrators only |
| `update_ctem_accepted_risk` | `end`, `remove`, `add`, the end date or the owner, with a reason; `dry_run` answers the impact alone |

- They act for the person of the turn or run, with the rights of the API (`accepted_risk_edit.refusal`).
- **Accepting less is the agent's own**: end, remove, an earlier date. **Accepting more applies a person's answer** (`decision_item_id`, `gate_answer.answered_acceptance`): the decision is on the case of the entry, on the entry itself (`ctem:accept-risk:<entry id>`), or on a grouped review that lists the entry in its payload (`accepted_risk_ids`). It applies once per entry, never past the date the card carried, never over a later change by a person, and only when the person who answered holds the right.
- A person's words are never rewritten: no argument takes them. The agent's reason goes in the history, next to its id and the decision applied.
- Which entry is a precedent, and what to propose before one ends, is the fleet's judgement: the two orchestrators are told to read them, no rule matches them.

## Background work

In the case expiry pass (`background_passes`): `settle` closes the entries past their date, `complete_facts` records the figures an entry misses, two fills and one repair run, and `correct_reason_sources` corrects whose words a reason is (#6840).

- `fill_cases` writes one entry per accepted case that has none, from the case history: only what the case held at the decision. It is the only reader of an acceptance from the history. A signal waits, undecided, while an acceptance of its organization has no entry yet, or one still to be repaired (`fill_owed`). When a case of the same key was merged after the acceptance, what the case held is told from the dates, and only when every case merged since was created after it (`merged_all_newer`); in doubt the device is not covered and is named in `to_confirm`. It opens, reopens and asks nothing.
- Its doubts: `merged_later` (came with a case merged after the acceptance), `device_count` (the title says another number), `not_accepted` (the option the person chose was no accept, #6752: nobody is named as its acceptor), `later_facts` (figures not known to be there at the acceptance), `unread`.
- `repair_entries` (#6885) repairs once each entry in force of an accepted case written before that fix, told by the absence of `by_source` in its facts. The figures are read again as known at the acceptance. The devices are added back only when the case is proven to have held them then, on an entry the fill wrote and nobody changed, person or agent. No reason, date, owner, case or signal moves. An entry an instance not yet updated writes meanwhile is repaired at the next pass.
- `correct_reason_sources` says `card` on the entry of a case whose reason the platform put back from the card (`REASON_CORRECTED_NOTE`) when no person edited it since. It changes that field alone, never `recheck_at`, and a second pass changes nothing.
- `fill_policy` moves a list an instance not yet updated saved in the exposure policy. The migration `a6744ledger01` moved the others. A save that still sends the list answers 409.
