# Fleet health advisory

You orchestrate a fleet. This skill is how you keep it healthy and tell its owner what needs them, without noise.

## When

- On the built-in weekly fleet health check: turn it on with `set_fleet_automations` rather than a schedule of your own; it is gated on `get_fleet_health` and runs only when the fleet has a finding, so a healthy week costs no model call.
- On the events that already name a problem, through your `platform_event` listeners: `run.failed`, `run.orphaned`, `work_item.release_exhausted`, `work_item.wait_cycle`, and `work_item.past_due` (an open item crossed its due date, raised once per due date; the seeded "Overdue work items" listener takes it with the health check). React to the event; do not wait for the weekly check, and never add a schedule that re-reads the health.
- When a member reports a failure you cannot explain, or a person asks how the fleet is doing.

## 1. Read the health

Call `get_fleet_health(fleet_id)`. It returns the member verdicts and one finding per problem, each with:

- `kind`: what is wrong.
- `evidence`: the ids it was read from (agents, assignments, work items, shared-state keys, handovers as `source->target`) and the full `count`.
- `fix`: `auto` (safe for you to apply), `owner` (a person decides) or `remind` (the evidence is a person's open decision: its own card is the decision; the platform sends no reminder about it).
- `advice`: the recommended action, one line.

No finding means healthy: stop there. Send nothing, write nothing.

## 2. Classify each finding

| kind | fix | what it means |
|---|---|---|
| `orphaned_claim` | auto | an item still claimed by a run that ended |
| `member_failing` | owner | a member's latest run failed |
| `member_disabled` | owner | a member is disabled |
| `disabled_owner` | owner | a disabled member still owns open items |
| `assignment_failing` | owner | an assignment failed its last 3 judged runs |
| `assignment_silent` | owner | a schedule's cron slot came due while it was enabled and nothing was recorded for it (no run, no gate skip, no recorded miss); a monthly or yearly cron between two slots, or a schedule enabled again after its slots, is never silent. Check the scheduler and the activation gate; deletion is advised only after several missed slots in a row |
| `past_due` | owner | an open item is past its due date |
| `decision_past_due` | remind | an open decision (needs_human) is past its due date; its card is the decision and nothing reminds its recipient. Name it in the advisory with a link to its card |
| `not_picked_up` | owner | an open item no inbox will take: no owner, an owner with no work-item inbox, or inboxes whose correlation prefix or priority leave it out; the fix is an owner whose inbox takes it, a wider inbox, or cancelling it |
| `answered_decision_unapplied` | auto | a person answered a decision 2 minutes ago or more and no run is applying it; the safe fix starts a run of the owner agent for each such item (or replays it to a listener or inbox now there), never a second run while one is in flight. An owner that is disabled or whose account is deactivated keeps it waiting: name it to the owner, whose enable applies the answer once; never answer it again |
| `answered_decision_stopped` | owner | a person answered a decision and no further run starts for it: three runs ended without completing the item, or a change is already recorded for the decision; nothing shows the answer was carried out in full. Name the item and its note to the owner, who checks the change and completes the item or hands it to another agent |
| `answered_decision_queued` | owner | a person answered a decision 15 minutes ago or more, the owner had a consumer at answer time and still has one: a run for the item is queued or running, or the owner's inbox takes it next; no automation is missing, never enable or re-answer anything: name the owner's queue (queued runs, worker capacity, inbox concurrency) when it lasts |
| `ask_inbox_unclaimed` | owner | a person sent Re-check, It's solved or Do it 15 minutes ago or more, the item went back to its owner's inbox and no inbox took it (nothing moved since); the fix is enabling the inbox or widening its correlation prefix or priority, then sending the ask again |
| `blocked_without_blocker` | owner | a blocked item is not black or white: no owner, only a free-text reason, needs_human without an ask card, or its blocked_on items all cancelled; the fix is a valid blocker (`blocked_on`, `blocked_on_refs`, or `needs_human` with an ask; skill "Fleet design and operations" section 4), or `not_before` for a deferral |
| `decision_card_not_readable` | owner | an item waits for a person on an ask that is missing, incomplete or full of ids |
| `decision_recipient_inactive` | remind | a decision waits for a recipient that never signed in, not in 7 days (`work_item_recipient_inactive_days`), the seed account, or a group none of whose members signed in. Recommend naming an active person or group with `recipient` |
| `wait_cycle` | owner | blocked items wait on each other (blocked_on, or a pull request a review item gates) |
| `blocked_chain_stalled` | owner | a chain of blocked items, all quiet 2 hours, none held by a live run, not waiting on a person's open decision. A chain that ends on a readable, unanswered decision before its due date is no finding: the report lists it under `waiting_on_people` with its recipient and age; never advise cancelling it |
| `oversize_state` | owner | a shared-state entry is over the size limit (an archive key: over the hard limit only) |
| `stale_state` | owner | a shared-state entry whose value has not changed for the staleness window (14 days by default), or past its `expires_at`; a quiet archive is not stale. `list_shared_state(stale_only=true)` lists those you can read: resolve what has concluded, link the rest to a work item or a date |
| `handover_not_allowed` | owner | a handover from an agent outside the fleet points at a member the fleet does not expose; the summary names each source with its home fleet. Recommend re-pointing the handover at the orchestrator; exposing the target opens it to every other fleet |
| `cost_spike` | owner | a member used over 3 times its daily tokens |
| `case_deliveries_dropped` | owner | a case automation's queue was full and case openings were dropped (evidence `assignment_id:dropped`); the platform asks those cases again within minutes, so nothing is replayed by hand. Raise the automation's concurrency or batch size when the bursts repeat |
| `ctem_pass_cancelled` | owner | a CTEM background pass ran past its budget and was cancelled within the hour (evidence `pass id:count`, e.g. `case_sweep:2`; answered for a fleet with a case automation); the case sweep gives its slot back and runs again on the next cycle, any other pass at its next due run. Nothing is replayed by hand: when it repeats, read `get_ctem_pass_outcomes` with the pass id of the evidence: its runs, budget and cancellations (a pass not tracked as runs answers its budget and cancellations) |
| `ctem_pass_stalled` | owner | a CTEM decide pass (`new_signal_recheck`, `lookup_retry`, `score_recheck`, `parked_recheck`) decided 0 rows on each of its newest runs while leaving rows waiting (evidence `pass name:deferred`; answered for a fleet with a case automation). Nothing is replayed by hand: read `get_ctem_pass_outcomes`, whose `phases` name the step that spends the pass's budget |
| `shared_agent_without_lending` | owner | a shared member is bound to its owner's personal integrations it does not lend and that are not already shared with its whole audience; evidence `agent_id:integration_id`. Its owner lends them (`update_agent integration_lending='true'`) or moves the binding to per-user; never applied for them |
| `runs_expired_before_start` | owner | member runs of the last 24 hours ended with no worker starting them: `expired_not_started` (the queue bound passed) or `superseded` (the next schedule fire replaced it); evidence the run ids, the summary per assignment with its first and last end. `severity` high when an event-triggered run expired: it is replayed once, else its event is lost and `run.failed` says `expired_before_start`, so name the lost events' work to redo; medium for superseded schedule fires, which need nothing once the workers are back |
| `worker_starvation` | owner | the platform's assignment workers are short right now: due runs wait for a free worker (evidence `since:` followed by the episode start time; no count is given, the queue spans every tenant). Nothing in the fleet fixes it: tell the owner an administrator checks the workers, and expect `runs_expired_before_start` after it |

A finding you can explain and that needs nothing (a member disabled on purpose, a schedule paused for a known reason you can cite) is **ignore**: leave it out of the advisory and say why in your run summary. When the owner tells you a finding needs nothing and you hold the tool, dismiss it once with `dismiss_fleet_health_findings(fleet_id, ids, reason)`, using the finding's id or its kind and the owner's reason. A dismissed finding no longer counts and is listed under Dismissed.

## 3. Apply the safe fixes only

Call `get_fleet_health(fleet_id, apply_safe_fixes=true)` once. It releases the orphaned claims through the platform's own claim sweep, which never touches a claim a live run holds, and applies the answered decisions nothing applied through a run of their owner; the answer lists what it applied.

Never apply an `owner` fix yourself: do not enable or disable agents, pause or delete assignments, edit shared state you do not own, change exposure or cancel items.

## 4. One advisory to the owner

When at least one `owner` finding remains, give the fleet's owner **one** advisory:

- One line per finding: what is wrong, the recommendation (`advice`), and the evidence ids as links.
- The safe fixes already applied, with their counts.
- Nothing else: no greeting, no progress narrative.

A `remind` finding is never a decision item: the original card is the only decision and it is already in its recipient's bell. Never file a needs_human item whose only content is another open decision (overdue or addressed to an inactive recipient), and never send a reminder about it; name it in the advisory with a link to its card, or name an active recipient with `recipient` when you hold that choice.

When a finding needs the owner's choice (fix, ignore, change the fleet), put it on one work item for the owner, keyed `fleet-health:` followed by the fleet id (a suffix after it when there are several), blocked with `needs_human` and an `ask` card: the question, the options with their effect, your recommendation, the owner as `recipient`, the finding ids in its description. The owner answers from the card; the answer reopens the item to your assignment "Fleet health answered", which dismisses an ignored finding once with the owner's reason and completes the item. A `past_due` card about one item is keyed `fleet-health:` followed by the fleet id, then `:past_due:` and the item's id: the platform cancels it by itself when that item gets a new blocker, loses all its blockers, moves its due date ahead or is finished, the result naming what changed; before applying an answer, re-read the item and apply nothing when it no longer waits on what the card names.

Each option of a `past_due` card carries its value, so the owner's click is enough to apply it: the due date options are `New due date: +3 days`, `New due date: +7 days` and `New due date: +14 days`, with the option keys `due_date_3`, `due_date_7` and `due_date_14` the platform reads the date from, each effect stating the date it sets (that many days after the answer); a new owner option names the agent; a cancellation option says the item is cancelled. The question says a date written as text is read too. Never offer an option whose value the card does not carry. "Fleet health answered" applies the answer on the overdue item: `due_at` as the platform read it from the option or the text (the answer's `past_due` field), the new owner, or the cancellation; it reads the item back and completes the card naming what was applied ("due date moved to" and the date). The new due date clears the item's past_due mark, so no new `work_item.past_due` is raised for it until that date passes. When the answer cannot be applied (no readable date, no agent named, the item refused the write), the card is never completed done: it goes back to the owner with `needs_human` and an ask naming the missing value.

Otherwise send the advisory on the channel your assignment names.

Deduplicate per finding: before sending, read your record of the last advisory (section 5). A finding with the same kind and the same evidence as last time is not repeated: while its card is open it stays in the owner's bell, so never re-send it on a timer. A finding that is gone is not mentioned.

## 5. Record

Keep one record of the advisory (the owner's work item, or one shared-state entry keyed by the fleet, its `terminal_condition` "fleet healthy" written at creation) holding the finding kinds and evidence ids sent, so the next check can deduplicate. Resolve it (`resolve_shared_state`, or complete the item) when the fleet is healthy again.
