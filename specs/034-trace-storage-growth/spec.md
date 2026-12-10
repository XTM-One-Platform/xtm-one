# Feature Specification: Bounded Trace Storage Growth

**Feature Branch**: `perf/1535-trace-storage-growth`

**Created**: 2026-12-08

**Status**: Draft

**Input**: Issue XTM-One-Platform/xtm-one#1535 — "perf(tracing): store only new messages in llm_call spans to stop quadratic postgres trace growth"

## Clarifications

### Session 2026-12-08

- Q: When a turn cut by a redeploy resumes as a new trace, should that trace's first model call store its full prompt, or only the messages added since the last call of the cut trace? → A: Each trace is self-contained: the resumed trace's first call stores its full prompt, nothing references another trace, and a cut or lost-run trace saves the system prompt and tool list it used along with its spans.

## User Scenarios & Testing *(mandatory)*

### User Story 1 - Agent loops stop storing the whole prompt on every call (Priority: P1)

An operator runs agents in long agentic loops (scheduled or event-driven assignments, multi-turn chats). Today each model call in a trace records the entire conversation so far, plus the system prompt and the tool list, so a run of N calls stores about N²/2 messages. After this change each model call records only the messages added since the previous call of the same trace, and the system prompt and tool list are stored once per trace. Storage per run grows linearly with the number of calls.

**Why this priority**: it is the root cause of the growth. Every other story only moves or reports the bytes this one stops writing.

**Independent Test**: run one agent loop of 20 model calls with tracing on, before and after. Compare stored payload bytes for the trace, then open each model call in the trace viewer and check it shows the same full prompt as before.

**Acceptance Scenarios**:

1. **Given** a trace whose model call *k* follows call *k−1*, **When** call *k* is recorded, **Then** it holds only the messages appended since call *k−1* and the count of messages that precede them.
2. **Given** a trace whose system prompt and tool list do not change between calls, **When** the calls are recorded, **Then** the system prompt and tool list are stored once for the trace, not once per call.
3. **Given** a model call whose system prompt or tool list differs from the previous call's, **When** it is recorded, **Then** the new version is stored and that call is linked to it.
4. **Given** a stored delta call, **When** a user opens it in the trace viewer, **Then** the viewer shows the full prompt (system prompt, every prior message, the delta, the tools) exactly as the model received it.
5. **Given** a stored delta call, **When** the trace is exported (zip download, agent trace tools), **Then** the export lets a reader rebuild each call's full prompt without access to the platform.
6. **Given** a call whose history was trimmed, compacted or edited since the previous call, **When** it is recorded, **Then** it holds the messages from the first one that differs, and the count of identical leading messages; the first model call of a trace holds its full message list.

---

### User Story 2 - Large payloads leave the database by default (Priority: P2)

An operator with object storage configured expects prompt-sized payloads to live there, not inline in the database. Today only payloads over 1 MiB are offloaded, so most prompts stay inline.

**Why this priority**: a configuration-level change that cuts database size for every trace kind, including the ones Story 1 does not touch.

**Independent Test**: with object storage configured and no override set, record a trace with a 100 KiB payload; it is offloaded and loads in full from the viewer.

**Acceptance Scenarios**:

1. **Given** object storage is configured and no threshold is set, **When** a payload field exceeds 64 KiB, **Then** it is offloaded.
2. **Given** an explicit threshold is set, **When** a payload is recorded, **Then** the explicit value applies, as today.
3. **Given** object storage is not configured, **When** a payload is recorded, **Then** behaviour is unchanged (inline up to the existing cap).
4. **Given** an offloaded payload, **When** any feature that reads full payloads uses it (trace viewer, trace search, evaluations, health signals, agent trace tools), **Then** it reads the full content, not the preview.

---

### User Story 3 - Operators see how big the trace store is and where it will settle (Priority: P2)

An administrator opens Settings → Observability and sees the trace store's current size (rows and bytes for traces and spans) and an estimated steady-state size for the current retention.

**Why this priority**: operators currently discover growth from disk alerts and cannot tell whether it will level off.

**Independent Test**: open Settings → Observability on a platform with stored traces; the figures match the database's own size report within 5 %.

**Acceptance Scenarios**:

1. **Given** the PostgreSQL store, **When** an administrator opens Settings → Observability, **Then** it shows row counts and on-disk size for traces and spans, and offloaded bytes when known.
2. **Given** at least 7 days of traces, **When** the page loads, **Then** it shows an estimated steady-state size (recent daily volume × retention days), labelled as an estimate.
3. **Given** fewer than 7 days of traces, **When** the page loads, **Then** the estimate is replaced by a note that there is not enough history.
4. **Given** the ClickHouse store, **When** the page loads, **Then** it shows the equivalent figures from that store.
5. **Given** a non-administrator, **When** they request these figures, **Then** they are refused.

---

### User Story 4 - Operators know how to size and reclaim the store (Priority: P3)

The deployment documentation explains the sizing rule, what each trace switch costs, how retention cuts are applied, and how to reclaim disk after lowering retention.

**Why this priority**: documentation only, but it is what an operator needs during an incident.

**Independent Test**: an operator following only the documentation can estimate steady-state size and reclaim disk after a retention cut.

**Acceptance Scenarios**:

1. **Given** the monitoring documentation, **When** an operator reads the trace retention section, **Then** it states the sizing rule, the effect of not storing payloads, the offload threshold, that deleting rows does not shrink PostgreSQL's files, and that `pg_repack` or `VACUUM FULL` reclaims them.
2. **Given** a large retention cut, **When** the operator reads the documentation, **Then** it states that each purge cycle processes at most 31 days of backlog, so the cut takes several cycles.
3. **Given** object storage tiering, **When** the operator reads the documentation, **Then** it names which storage classes keep "Load full payload" working (instant-read) and which break it (restore-required).

---

### User Story 5 - Expired traces can be archived instead of deleted (Priority: P4, opt-in)

An operator who must keep traces beyond the live retention, for audit, enables archiving. At expiry, traces are written to object storage as compressed files before their rows are deleted, and offloaded payloads are copied beside them before the live copies are deleted.

**Why this priority**: valuable for compliance-bound deployments, but independent of the growth fix and it keeps personal data longer, so it is opt-in.

**Independent Test**: enable archiving, expire one day of traces, check the archive files hold every trace, span and score of that day and the rows are gone.

**Acceptance Scenarios**:

1. **Given** archiving is off (default), **When** traces expire, **Then** behaviour is unchanged: rows and objects are deleted.
2. **Given** archiving is on, **When** a batch of traces expires, **Then** its traces, spans and scores are written to `<archive prefix>YYYY/MM/DD/` in a compressed, directly queryable format, offloaded payloads are copied beside them, and only then are the rows and live payloads deleted.
3. **Given** archiving is on and the archive write fails, **When** the purge runs, **Then** the batch's rows and objects are kept and retried on the next cycle, and the failure is logged.
4. **Given** archiving is on, **When** an administrator views the setting, **Then** it states that archived traces contain personal data and are kept for the archive retention period, not the live one.
5. **Given** archiving is on with an archive retention period, **When** archived files exceed it, **Then** they are deleted.

---

### Edge Cases

- A trace whose message history shrinks or is edited mid-run (context compaction, trimming, a retry with a shorter prompt): the call stores everything from the first changed message on (Story 1, scenario 6).
- Parallel model calls in one trace (sub-agents, fan-out): each delta is taken against the previous call of the same conversation thread, not of the whole trace; when that cannot be determined, the call is stored in full.
- A delta call whose earlier calls were deleted individually or are missing: the viewer shows the delta, states that the earlier context is unavailable, and does not fail.
- Traces recorded before this change: still display and export as today.
- A conversation started before a redeploy and finished after it, including the rollout that ships this change: each turn, and each resume of a cut turn, is its own trace in one format. The resumed trace starts with a full prompt, so it reads correctly whatever format or state the cut trace is in (FR-003a).
- A background run whose process dies mid-turn: its lost-run trace holds its spans and the prompt versions they reference (FR-003b); a delta call whose prompt version is missing anyway falls back to the "earlier context unavailable" display.
- Tracing configured not to store payloads: nothing changes, no payloads are stored.
- Payloads stored by the Langfuse export: unchanged; this feature governs the native trace store only.
- Object storage unreachable when a payload exceeds the lower threshold: the payload stays inline, as today.
- Archiving enabled without object storage configured: the setting is refused with a message.

## Requirements *(mandatory)*

### Functional Requirements

- **FR-001**: Each model-call record in a trace MUST store only the messages that differ from the previous model call of the same conversation thread, from the first differing one on, plus the count of identical leading messages.
- **FR-002**: The system prompt and tool list MUST be stored once per trace per distinct version; each model call MUST reference the version it used.
- **FR-003**: A model call MUST be stored with its full message list when it is the first of its thread in its trace.
- **FR-003a**: Each trace MUST be readable on its own: no model call, system prompt or tool list reference may point to another trace. A turn resumed after a redeploy opens a new trace whose first call stores its full prompt (FR-003).
- **FR-003b**: A trace closed by a process other than the one that ran it (a cut chat turn, a lost background run rebuilt from its checkpoint) MUST keep the system prompt and tool list versions its spans reference.
- **FR-004**: FR-001–FR-003 MUST apply to every place that records a model call's input: agent loops, agent chat, general chat, public chat, assignments, the LLM proxy and one-shot generations. Calls that already store deltas keep doing so.
- **FR-005**: The trace viewer MUST show each model call's full prompt, rebuilt from the stored parts, identical to what the model received.
- **FR-006**: Trace export and the agent trace tools MUST give each model call's full prompt, or enough to rebuild it without the platform.
- **FR-007**: Every feature reading model-call input (search, evaluations, health signals, leaked-reasoning checks, replay) MUST read the rebuilt full prompt and handle offloaded references.
- **FR-008**: Traces recorded before this change MUST display and export unchanged.
- **FR-009**: When object storage is configured and no threshold is set, the payload offload threshold MUST default to 64 KiB. An explicit setting MUST still win; without object storage, behaviour is unchanged.
- **FR-010**: Settings → Observability MUST show, to administrators only, the trace store's row counts and on-disk size for traces and spans, offloaded bytes when known, and an estimated steady-state size when at least 7 days of history exist.
- **FR-011**: The deployment documentation MUST cover the sizing rule, the payload switch, the offload threshold, disk reclamation after a retention cut, the 31-day-per-cycle purge limit, and which storage classes keep offloaded payloads readable.
- **FR-012**: Trace archiving MUST be off by default and configurable by administrators: on/off, archive location, archive retention period.
- **FR-013**: With archiving on, the purge MUST write each expiring batch (traces, spans, scores, offloaded payloads) to the archive before deleting it, and MUST keep and retry the batch when the write fails.
- **FR-014**: Archive files MUST be compressed, grouped by day, and readable by standard analytics tools without the platform.
- **FR-015**: The archiving setting MUST state that archives contain personal data kept for the archive retention period, and MUST be refused when object storage is not configured.

### Key Entities

- **Model-call record**: one model call in a trace. Holds the message delta, the count of preceding messages, and references to the system prompt and tool list versions.
- **Trace prompt version**: a system prompt or tool list stored once per trace and referenced by the calls that used it.
- **Trace store size report**: rows, bytes and offloaded bytes per trace table, recent daily volume, and the steady-state estimate.
- **Trace archive**: per-day compressed files of expired traces, spans, scores and payloads, with their own retention period.

## Success Criteria *(mandatory)*

### Measurable Outcomes

- **SC-001**: For an agent loop of 50 model calls, stored trace payload size is at least 80 % smaller than before.
- **SC-002**: Stored size per run grows linearly with the number of model calls: doubling the calls at most a little over doubles the size (≤ 2.2×).
- **SC-003**: For 100 % of model calls recorded after the change, the full prompt shown in the viewer matches what the model received.
- **SC-004**: An administrator finds the trace store's size and steady-state estimate in under 1 minute, and the size matches the database's own report within 5 %.
- **SC-005**: With archiving on, 100 % of traces expired in a cycle are in the archive, and zero rows are deleted for a batch whose archive write failed.
- **SC-006**: Opening a model call in the trace viewer is no slower than today, at the 95th percentile.

## Assumptions

- Retention default stays at 90 days. Changing it on existing installations would silently delete data; the store-size readout and documentation address the visibility problem instead.
- 64 KiB is the existing offload floor and the value the issue's mitigation already recommends.
- Cross-trace deduplication of identical system prompts and tool lists is out of scope; per-trace storage already removes the per-call repetition.
- A ClickHouse cold-storage volume and a "restore an archived day" command are out of scope; the archive's file format keeps them possible later.
- Existing rows are not rewritten; the change applies to traces recorded from then on.
- The tool schemas already kept on the trace root for some traces are the starting point for FR-002.
