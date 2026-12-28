# Evaluation Variants - Design

| | |
|---|---|
| Status | In delivery (#3287). Done: the single override accessor (#4613); the `evaluation_variants` table, the run columns, the catalog's checks and the variant routes (#4614, first part); the reference's reads and the re-run refusals (#4614, second part: until launches write variant runs, trigger-from-runs refuses any run of a variant launch, and takes a whole launch with the third part). |
| Area | Evaluations (`dev-docs/reference/evaluations.md`, `dev-docs/agent-placebo-evaluation.md`, `dev-docs/health-evaluation.md`) |
| Depends on | #3286 (runs grouped by launch); #3275, #3277 (the reuse fingerprint carries the agent's state) for reuse, not for a first delivery |

## 1. Problem

An evaluation says how well an agent scores; the next question is **which part of the agent makes that score**. Three mechanisms answer it today, each for a few parameters, each with its own launch, statistics and display:

| What is varied | Mechanism | Limits |
|---|---|---|
| The model | The evaluation's model list: every agent runs on every enabled model (`plan_launch`, `add_launch_runs`, `services/evaluation/launch.py`) | One axis, no repetition, no statistics beyond the leaderboard's interval |
| Persona, Prompts, skills: replaced by a placebo of the same length, or removed | The placebo comparison (`dev-docs/agent-placebo-evaluation.md`, `services/evaluation/placebo_*.py`) | Three fixed arms (`real`, `placebo`, `no_target`) hard-coded in the plan, the engine, the statistics and the card |
| A drafted persona, skill or assignment prompt | Platform Health experiments (`services/health/experiments.py`, the three kinds of `text_kinds.py`): two sandbox copies of the agent, compared with a 2-point margin | One trial in practice; skill experiments unavailable (no overlay on a subject), assignment-prompt experiments too (no per-subject input template) |

Anything else (temperature, reasoning effort, a tool, an MCP server, a knowledge base, a handover) means duplicating the agent by hand: the copy drifts, nothing records what differs, and the two are compared as unrelated agents.

## 2. Goal

One mechanism to run **variants** of an agent in one launch, side by side with the agent as configured, repeated enough to tell an effect from noise, and to report which changes move quality and cost. In ML terms: ablation (remove a part) and sensitivity analysis (change a value) on any part of an agent's configuration.

### Goals

- G1. A variant is a named, typed list of changes to one agent's configuration, applied at run time to the same agent. The agent is never copied or edited.
- G2. A launch runs every subject on every model, as configured (the **reference**) and under each enabled variant, for N trials, interleaved.
- G3. Each variant is compared with the reference, per agent and model, paired by entry: a verdict fixed in advance on the headline quality and the cost, with intervals and multiplicity-corrected p-values; each quality metric, tokens and duration are reported beside it, for information.
- G4. The placebo comparison becomes two kinds of change of this mechanism, not a feature beside it.
- G5. Chat, assignments and the agents an evaluated turn hands work to behave exactly as before.

### Non-goals (first delivery)

- **Adding** an element the agent does not have (a tool, a knowledge base, an integration). It widens what the agent can reach, so it needs the access and lending rules of a real binding (#2607); decided later, on demand.
- Changing the output format or schema: the evaluation's family and metrics score that shape, so a variant could not be scored like its reference.
- Variants of a flow or an external subject: their configuration is not the agent's. They keep running on the model axis.
- Combinatorial designs (every subset of changes). A variant is one point; a user who wants a grid defines its points.
- Changing the agents a turn hands work to: overrides never reach nested turns (section 6.4).

## 3. Decisions

Each decision answers one of the ten questions of #3287.

### D1. A variant is overrides on the same agent, not a copy (Q3)

Approaches A (variants on the evaluation) and B (agent copies) were weighed against the code:

- The turn already takes a run-scoped override map, `evaluation_overrides`, read only in evaluation mode, never passed to chat, assignments or nested turns (`run_agent_chat`, `services/agent_chat.py`). It carries `persona`, `guardrails`, `prompt_fragment`, `skill_versions`, `skill_ids_removed`, `skill_substitutes`, `temperature`, `reasoning_effort`, `max_iterations`; the run snapshot and the placebo arms both feed it (`resolve_run_snapshot_overrides`, `control_arm_overrides`).
- A copy must be hidden from every list, picker, share and analytics read, purged, kept in step with its source, and linked back to it; the sandbox copies do all this (`services/health/sandbox/copies.py`), for a reason variants do not have: intercepting writes (D9). `evaluation_agents` is unique on `(evaluation_id, agent_id)`, so two copies are the only way to evaluate two states of one agent today; overrides remove that constraint instead of working around it.

So: approach A for the definition, applied through `evaluation_overrides`. Copies stay where interception needs a row (Platform Health, D9).

### D2. The model stays an axis of its own (Q10, model list)

A variant does not change the model. A launch runs **subject x model x variant x trial**; the model list, its default-model semantics (`is_default_model`: not checked as served, resolved like chat), the schedule and the bare-model subjects are unchanged.

Migrating the model list into variants (approach A in full) was rejected: it applies to flows and external subjects, which have no variants (non-goal); it moves the Overview and leaderboard keys, the schedule, Platform Health and imports for no gain a user sees; and "Sonnet with temperature 0.2" is already the product of the two axes.

### D3. A closed catalog of typed changes (Q1)

A change is `{op, target, value?}`; `op` comes from a closed catalog, never a free patch over agent columns. Each op declares, in one module (`services/evaluation/variants/ops.py`): its validator, the override it produces, its fingerprint contribution, its label, and whether it can run on an LLM Only evaluation.

| Op | Target | Value | Override produced | Phase |
|---|---|---|---|---|
| `set` | `temperature`, `reasoning_effort`, `max_iterations` | a value the agent form accepts | the config key (exists) | 1 |
| `set` | `persona`, `guardrails` | a text, at most the agent form's limit | `persona`, `guardrails` (exist) | 1 |
| `set` | `skill:<id>` | a text, at most the skill form's limit | `skill_substitutes` (exists): the skill keeps its name and description, its content is the text | 1 |
| `pin` | `persona`, `prompt:<id>`, `skill:<id>` | a stored version number | `persona`, `prompt_fragment`, `skill_versions` (exist) | 1 |
| `remove` | `persona`, `prompt:<id>`, `skill:<id>`, `prompts`, `skills` | | `persona` empty (the platform's default persona, as the placebo's no-target arm), `prompt_fragment` rebuilt without it, `skill_ids_removed` (exist) | 1 |
| `remove` | `builtin_tool:<id>`, `custom_tool:<id>`, `mcp_server:<id>`, `knowledge_base:<id>`, `integration:<provider>` (a custom integration `integration:custom:<slug>`), `handover:<agent id>` | | one new key per kind, read where the turn assembles that kind (section 6.3) | 3 |
| `placebo` | `persona`, `prompts`, `skills`, `skill:<id>` | | the placebo builder's text (`placebo_runs.py`) | 4 |

An op's fingerprint part is its resolved change as stored in `variant_snapshot` (D7): the value it sets, including a `set` text, the version it pins, the element it removes, the placebo's text and seed. The snapshot's canonical hash is what reuse keys on (D10).

A target must be one the agent has when the variant is saved **and** when its run starts; a run whose target is gone fails with the reason, as a run whose snapshot is missing does. The catalog lists what the agent binds, not what the turn wires from it: `remove` on a key the turn adds (a sub-suite such as `shared_state` under `coordination`, or `template_search` beside `generate_presentation`) is refused, as the agent does not bind it; so is a group the agent binds that the turn's own expansion of the groups the variant keeps adds back (`builtin_tool_wiring.turn_builtin_keys`, which the turn and the check share): a variant's changes are checked together, so removing two groups, one of which adds the other back, is accepted; a package import drops a change only after checking it beside the others it keeps (`applicable_changes`). On a built-in CTEM agent, removing `signals` or `ctem` removes the group's functions the agent does not hold by its slug: the signal and case tools its slug gives it stay (`offers_ctem_signal_tools`, `offers_ctem_case_tools`). `remove` on an element the agent's pipeline names (`prepare_tool_ref`, `finalize_tool_ref`: an integration, a custom tool, or a built-in step's group, sub-suite or function) is refused too: the pipeline runs before and after the model, and is a `skip_llm` agent's whole turn, so it is a fixed step of the agent, not a capability the model chooses. A built-in step that reads the agent's bindings without naming one (the CTEM relevance step's Search engine) reads them without the variant's removed providers, as the turn does.

A variant may hold several changes (a lower temperature without one tool). Refused at save: two changes on one target, and a group target (`prompts`, `skills`) beside one of its members (`prompt:<id>`, `skill:<id>`), whose changes would contradict each other.

**Applicability.** Each op also declares when it applies, so no paid run measures a change that never happened:

- Refused at save, from the agent alone: a `set` whose effective value is the reference's. The comparison is on the value the run would use, not the one written. Both sides of `set max_iterations` resolve through the evaluated turn's own cap resolution: the agent's cap, else its home fleet's (`home_fleet_defaults`, `member_max_iterations`, `NO_FLEET` for a pre-existing member), else the platform's, then the clamp and the chat floor (`chat_loop_max_iterations`, `CHAT_MIN_LOOP_ITERATIONS`). Phase 1 makes that resolution one function, shared by `run_agent_chat` and the validator, so the two cannot drift. An agent whose own or fleet cap is 10 already runs at 15, so `set max_iterations 15`, or any value up to 15, is refused. The same holds for any `set` equal to the agent's current value.
- Refused at save, every op on an agent whose turn takes the pipeline fast path (`skip_llm`, or a decision agent: `is_decision_agent`). That path returns before the turn reads any override (persona, guardrails, temperature, reasoning effort, iteration cap, Prompts, skills), and the decision agent reads the stored persona, so every variant there would run the reference (`plan_launch` already runs such an agent once, model-independent). A shared variant skips such an agent in the plan, with its reason.
- Checked again in the plan, since the reference can change after the save (the agent's, its home fleet's or the platform's cap, a persona edit): a variant with a change that no longer applies refuses the launch (422), naming the variant and the change, before anything is written. The admin edits or disables it; a variant left out silently would read as measured. A shared variant is checked per agent there.
- Skipped in the plan, per model: `set temperature` on a model that drops the parameter (`omit_temperature`, `llm/MODEL_CAPABILITIES.md`), and `set reasoning_effort` on a model that takes no effort at that level or below (`supported_effort` is `None`). The (variant, subject, model) cell gets no run, and the estimate lists it with its reason (`skipped`), as `plan_comparison` lists a placebo target an agent lacks (`ComparisonPlan.skipped`, `target_skipped`): `model_skip_reason`, `services/evaluation/variants/launch.py`. A shared variant is checked per agent the same way.

### D4. What stays fixed is on the evaluation (Q2)

The dataset, metrics, judge and judge instructions, execution mode, prompt guards, tool approval, timeout, run mode and callback settings stay on the evaluation, so every variant of a launch is measured the same way. A variant changes how the agent answers, never how the answer is scored.

### D5. Where variants live (Q3)

`evaluation_variants`, one row per variant, owned by the evaluation:

- `agent_id`: the variant is that agent's (it may target its Prompts, skills, tools). The first delivery builds per-agent variants only, so the column is NOT NULL (open question 1).
- Not built yet, `agent_id` NULL: shared by every agent of the evaluation; only `set` on `temperature`, `reasoning_effort`, `max_iterations`, `persona` and `guardrails` is allowed, since they target no element (`set skill:<id>` names a skill another agent may not have). A shared variant applies to each agent of the launch.
- `enabled`: whether a launch runs it by default; the trigger may name variants explicitly.

Editing a variant bumps its `revision`. Runs never read the row: each stores the resolved variant (D7), so an edit, or deleting the variant, changes no past run.

Removing an agent from the evaluation (`DELETE /{id}/agents/{agent_id}`) deletes its variants in the same transaction: the cascade covers only the agent's deletion, and a link added back would otherwise bring old variants back unseen. Its runs keep their `variant_snapshot`.

### D6. Runs are ordinary runs (Q4)

A variant run is an `EvaluationRun` like any other, scored, rescored, resumed and listed by the same code:

- **Activity** lists a launch's runs together (#3286), each tagged with its variant's name (`As configured` for the reference).
- **Run detail and run compare** show the variant's changes, with the run-state display of #3289 (one component for "what this run ran").
- **Compare and the leaderboard** key a configuration by subject x model x variant (`configKey` gains the variant, `setup_of` hashes the resolved variant), so a variant is a row of its own and never pools with the reference.
- **Overview** leaders, top 10, trend charts and Overall Performance's basis keep the reference's first trial only: `variant_id IS NULL AND trial_index = 0`, **next to** today's `placebo_comparison_id IS NULL` (`exclude_comparisons`), which stays, since stored comparisons are not migrated (D13) and their real-arm runs also have no variant. They rank configurations of the agent, and a variant launch would flood them with trials. A **Variant effects** card shows the statistics (section 6.5); it replaces the placebo card.
- **Every other read that leaves placebo runs out today** gets the same filter, beside its placebo condition: the run list's `exclude_comparisons` and the score chart (`list_runs`, `get_chart_data`), the performance basis (`_recompute_performance_headlines`), the base a persona rewrite starts from (`persona_improvement.latest_baseline_run`, so a `set persona` variant is never taken for the agent as configured), and the cross-evaluation compare (`cross_comparison`, which reads `arm == "real"`, the default a variant run also carries; it keeps a stored comparison's real-arm runs, which are the agent as configured, and the methodology text that says comparisons are left out is corrected in phase 1). The export bundle is not one of them once it carries variants and their runs (section 5); until then it keeps the reference's runs only (`reference_run()`), since a variant run exported without its variant would be imported as the reference. A tripwire test lists the reads that **exclude** runs on `placebo_comparison_id IS NULL` or `arm == "real"` and fails on one without the variant filter; the guards that refuse a placebo run (`_refuse_comparison_runs`, the `placebo_comparison_run` rescore error) are out of its scope.
- **Rescore** of a variant run is allowed, as of any run; the launch's statistics are computed again once it completes (section 6.5).
- **Resume** (`resume-runs`) puts a failed variant run back to `pending` in its own launch, so its cell keeps its reference. **Trigger-from-runs** takes a variant run only with every run of its launch, and re-runs them as a new launch (422 otherwise, as `_refuse_comparison_runs` refuses a placebo run alone): a lone copy would start a launch with no reference to be compared with. **Replay** (`POST /runs/{run_id}/replay`) takes one run, so it refuses every run of a variant launch, its reference runs included, with a 422 naming trigger-from-runs, as `_refuse_comparison_runs` refuses a placebo comparison's real arm too: a reference copied alone leaves its variants and trials behind, so its run is not the one the launch's statistics paired. A run of an ordinary launch replays as today.

The keys and these filters ship with the first variant run (phase 1): no release lets a variant run pass for the reference.

### D7. A run stores the variant it ran (reproducibility)

Two columns on `evaluation_runs`, no foreign key (as `placebo_comparison_id`):

- `variant_id`: NULL for the reference.
- `variant_snapshot` (JSONB): name, revision and the **resolved** changes at creation: element names beside ids, the pinned version numbers. A `placebo` op resolves later, at the first start of each (variant, subject, model) cell, because its text is measured in that model's tokens and differs per model (`build_placebo_snapshot`); its text, seed and lengths are written then, and the cell's other trials take them (`sibling_snapshot`).

The engine builds the run's overrides from `variant_snapshot`, never from the variant row. Trigger-from-runs copies it, so the new launch runs the same variants, as it copies the version pins. `trial_index` (exists) numbers the trials.

### D8. Repetition and statistics (Q5)

- **Trials**: a launch takes `trials` (1 to 30, the placebo's `MAX_TRIALS_PER_ENTRY`, so its preset keeps its range; the execution cap of D12 bounds the product). Each trial of each variant is one run, as each placebo trial is today: an entry runs once per run in the engine (one episode per run and entry).
- **Unit of analysis**: the entry. Per entry, a variant's trials are averaged; the comparison is paired with the reference's average on the same entry. Averaging reduces each entry's run-to-run noise; it adds no sample size: the sample is the entries, and the bootstrap resamples entries with all their trials (`placebo_stats._bootstrap`), so 3 trials on 50 entries is a sample of 50.
- **Verdict outcomes**: two, as the placebo's (`placebo_stats.verdict`): the headline quality, the evaluation's Overall Quality on its 0-100 scale (`_quality_stat`, the equal-weight mean of the selected metrics), and the cost ratio. The cost is `performance.cost.llm`, which prices each token bucket at its own rate (uncached input, output, cache read, cache write): a raw token total weighs a cache read like an uncached token, so a persona or `reasoning_effort` variant could cost more while its tokens stay flat. A ratio reveals no price, so it is shown even where the cost itself is masked from the reader. On a cell where some run is unpriced, the token ratio (`performance.tokens.total`) stands in, and the verdict says so (`cost_basis: tokens`). Per-metric quality, tokens and duration are reported as rows with their intervals, for information: they never decide the verdict.
- **Interval and test**: the cluster bootstrap over entries of `placebo_stats.py` (`RESAMPLES` 10,000, percentile 95% interval, two-sided p-value), generalised from three fixed arms to **each variant against the reference**, per subject x model.
- **Multiplicity**: Holm over {quality, cost} x the variants of one subject x model. One family per subject x model because that is the question a reader acts on ("does this change help this agent on this model"); a family across models would make a variant's significance on one model depend on how many other models the launch happened to include. Today's placebo statistics correct across the targets of one agent x model, quality and tokens separately, and leave no-target uncorrected; the generalisation corrects every comparison it reports.
- **Practical significance**: an outcome moves only when it is significant **and** its point estimate exceeds a minimum effect: 2 points of Overall Quality on its 0-100 scale (Platform Health's margin), 5% of cost. A significant 0.3-point change on 200 entries is "no meaningful difference", not an improvement. The informational rows use the same rule, 10% for duration, which follows provider load as much as the variant.
- **Verdicts**, per variant and subject x model: `better`, `worse`, `trade_off` (quality and cost move in opposite meaningful directions), `no_meaningful_difference`, `not_computable` (fewer than 3 paired entries, a failed run). The placebo wording (`beats_placebo`, `no_better_than_placebo`...) becomes a presentation of the same result when the variant's change is a `placebo`, with the reference and variant roles swapped; the preset's verdict rests on cost where today's rests on tokens, a change its card states.
- **One trial**: allowed and labelled: the interval then covers entry sampling only, not the model's run-to-run noise. The default is 5 trials, the placebo's (`DEFAULT_TRIALS_WITH_VARIANTS`); a launch with fewer shows the note on its card.

### D9. Fairness (Q6)

Carried over from the placebo comparison, now for every variant:

- **Same conditions**: one version snapshot per agent for the whole launch (`add_launch_runs` already resolves it once), the same pinned datasets, the same model routing.
- **Interleaving**: the runs of a launch are created in a seeded order across variants and trials (`plan_comparison`'s hash), and the dispatcher claims them by creation time, so a provider slowdown or a rate limit hits every variant alike.
- **Blind judge**: the judge receives the entry, the answer, the instructions and the tool trace, never the run's variant (pinned today for the placebo arms by `test_evaluation_placebo_runs_postgres.py`; the test is extended to variants).
- **No reuse across variants**: see D10.
- **Writes**: a Full Loop launch with tool approval off, whose agents hold tools that can change data, asks for confirmation (`confirm_write_tools`), since every write runs once per variant and trial per entry. The inventory is the placebo's (`write_tool_sources`): every source the agent binds, which covers its pipeline steps, since a pipeline ref names a bound tool.

Platform Health keeps its sandbox copies: its subjects write, and interception is keyed on the copy's row (`agent_sandbox_case`, `SandboxRun.copy_id`). It gains one thing from variants (section 6.7).

### D10. Reuse (Q7)

A run of a variant launch never reuses, whatever the evaluation's reuse setting. The engine decides it from the run, as it does from `placebo_comparison_id` today: a run whose launch (`launch_id`, #3286) holds a variant run or a second trial. A resume keeps its run's launch; a trigger-from-runs on a variant launch starts a new launch (a fresh `launch_id`) holding the same variants and trials, so both follow the same rule.

- **A variant's answer is never another configuration's reuse source.** From phase 1, a variant run's results are fingerprinted with the canonical hash of its `variant_snapshot`, as a placebo arm's are today (`placebo_fingerprint`): a variant carries the reference's version snapshot (D9), so without it a `set temperature` answer would be stored under the reference's fingerprint and copied into a later ordinary run.
- **Trials never reuse.** They exist to measure the model's run-to-run noise; a reused answer is a copy of another trial and narrows the interval for nothing. A launch with more than one trial runs every entry fresh, in every phase.
- **Single-trial variant launches** reuse once the fingerprint carries the agent's state (#3275, #3277, phase 6). The variant's hash is already in it (NULL for the reference), so a variant can only reuse its own earlier answers. Reuse is all or nothing per subject x model cell: the cell reuses only when every arm, the reference included, finds its answers in one earlier variant launch, so the paired arms come from the same date and provider conditions (D9); otherwise every arm of the cell runs fresh.
- **Reference**: phase 1 adds "a run whose launch holds a variant run or a second trial" to `dev-docs/reference/evaluations.md` §7 "Never reuses", beside the callback and the placebo comparison run.

### D11. Chat and assignments are untouched (Q8)

- Every variant key is read only under `evaluation_mode`, in the module that reads `evaluation_overrides` today.
- `evaluation_overrides` is not handed to consult, transfer or delegation turns (unchanged): a variant changes the evaluated agent, not its peers. `remove handover:<id>` removes the peer from the evaluated agent's choices; the peer itself runs as configured.
- Keys are read through aliases and helpers as well as through `evaluation_overrides` itself: `_eval_overrides` (`skill_ids_removed`, `skill_substitutes`, `agent_chat.py`), LLM Only's `overrides` (`persona`, `evaluation_engine.py`), `configured_max_iterations` (`max_iterations`, `models/general_assistant_config.py`), and `run_agent_chat`'s `_override_persona`, read outside the evaluation-mode branch and used only when `_has_persona_override` (which checks `evaluation_mode`) holds. A tripwire that matches the name would pass on a new key read through a new alias. So phase 1 routes every read of a key through one accessor, empty outside evaluation mode, these sites included (done in #4613: `EvaluationOverrides`, `services/evaluation/overrides.py`; tripwire `tests/test_evaluation_overrides_accessor.py`), and the tripwire pins two things: no module reads a key from `evaluation_overrides`, or from a mapping taken from it, except through the accessor, and every key the op catalog produces is read through it. Evaluation runs get their integration tools prebuilt by `_build_evaluation_integration_tools` (`evaluation_engine.py`, passed as `prebuilt_integration_tools`), so phase 3's `removed_integration_providers` is applied there, and also to the turn's own resolution (`AgentIntegrationBindings.without_providers`), which lists the bound integrations in the prompt and which the prebuilt tools must not exceed (`prebuilt_tools_refusal`).
- A side-by-side test runs one turn as chat and as an evaluated reference with empty variant overrides, and compares the system prompt and the tool list, modulo the known evaluation differences (#3282).

### D12. Cost and caps (Q9)

- **Estimate before launch**, for every launch with variants or trials > 1: runs = subjects x models x (1 + variants) x trials, agent executions = runs x entries, judge calls, and tokens from the mean tokens per entry of each subject x model's latest completed reference run (`estimate_tokens`, `placebo_launch.py`), or "not measured yet" when one never ran.
- **Cap**: 2,000 agent executions per launch (`MAX_COMPARISON_EXECUTIONS`), refused before anything is written.
- **Deadline**: the evaluation's timeout times the number of dispatch waves, as a placebo launch computes it.
- **Quota**: a variant run is accounted like any evaluation run, as a placebo control run is (`agent-placebo-evaluation.md` FR-18, Q22): evaluation entries are not charged against the agentic quota, so variants multiply uncharged executions. The cap above is their bound; background execution stays held by the agentic gate (`services/agentic_gate.py`) as every evaluation run's.

### D13. The existing mechanisms (Q10)

- **Model list**: unchanged (D2).
- **Placebo comparison**: becomes the `placebo` and `remove` ops. "Compare with a placebo" stays as a preset that creates, for each target, a `placebo` variant and a `remove` variant (today's `placebo` and `no_target` arms, the persona included; `include_no_target` off creates no `remove` variant; `custom_text` becomes the placebo's value), and launches them with its trials (default 5, `DEFAULT_TRIALS_PER_ENTRY`). From phase 4, `evaluations.placebo_config` is no longer written: the variants are the configuration; the column stays readable for the stored comparisons and is dropped once none needs it. `POST /{id}/placebo/estimate` becomes an alias of `POST /{id}/estimate` for the preset's body. Stored comparisons are **not migrated**: their runs keep `arm`, `placebo_*` and their comparison row, and the legacy card reads them; new comparisons are variant launches. Migrating frozen history buys nothing and risks it.
- **Platform Health experiments**: section 6.7.

## 4. Concepts

| Term | Definition |
|---|---|
| **Variant** | A named list of typed changes to one agent (or, `set` ops only, to every agent) of an evaluation. |
| **Reference** | The agent as configured: the runs with no variant. |
| **Change** | `{op, target, value?}` from the catalog (D3). |
| **Trial** | One pass of the dataset by one variant (or the reference) on one subject x model: one run. |
| **Variant launch** | A launch that runs at least one variant or more than one trial; it has an estimate, a cap and statistics. |
| **Effect** | The paired difference between a variant and the reference on one metric, with its interval, p-value and verdict. |

## 5. Data model

```
evaluation_variants
  id UUID PK
  evaluation_id UUID FK evaluations ON DELETE CASCADE, index
  agent_id UUID FK agents ON DELETE CASCADE, index -- per-agent only for now (open question 1)
  name String(100), unique (evaluation_id, agent_id, name)
  changes JSONB                                    -- [{op, target, value?}]
  enabled Boolean default true
  position Integer
  revision Integer default 1
  created_by UUID NULL, created_at, updated_at

evaluation_runs (new columns)
  variant_id UUID NULL                             -- no FK, as placebo_comparison_id
  variant_snapshot JSONB NULL                      -- name, revision, resolved changes
```

The name is unique per agent; the validator compares it case-insensitively, under a lock on the evaluation's row. Shared variants, if they come, make `agent_id` nullable and the constraint `NULLS NOT DISTINCT`, which makes two shared variants of one name collide, as other tables of the schema do. A shared variant applies to every agent, so the validator also refuses an agent's variant named like a shared one, and the reverse: a run's variant name is never ambiguous in its tags or its statistics cell. It also refuses the reference's label, `As configured` (case-insensitive, trimmed), so no variant reads like the reference in Activity or on the card.

Two migrations, lock-safe recipe (`migrations-safety.md` rules 2, 4, 5, 6); `variant_id` gets no index: a run's variant is read with the run, statistics select by `launch_id` within one evaluation. The variant table is an evaluation's child, not a shareable entity: it follows the evaluation's visibility and route gates (section 6.1).

Export and import (#4616; `services/evaluation/variants/package.py`, `dev-docs/reference/evaluations.md` §11): the evaluation package carries its variants, each with its agent's `agent_index` (NULL for a shared one), and the variant runs and repeated trials with `trial_index`, `variant_index` and `variant_snapshot`; placebo comparison runs stay out, as today. A deleted variant whose runs the package carries is a `deleted` entry, so its runs stay one variant, apart from the reference. Import recreates the agents under new ids (`create_agent_from_bundle`), so a variant's `agent_id` and a run's `variant_id` are remapped through the package's agent and variant indexes. A change that targets an element by id (`prompt:<id>`, `skill:<id>`, a tool, a peer) or pins a persona version (versions do not travel) is dropped on import with a warning, as a placebo `skill` target is dropped today; the other changes travel, each checked against the imported agent as saving would check it and dropped with a warning when refused. A variant left with no change is not created. An imported run keeps its `variant_snapshot` as it keeps its version snapshots: readable, not replayed.

## 6. How it works

### 6.1 Defining variants

`GET/POST/PATCH/DELETE /evaluations/{id}/variants`, gated as every evaluation route (`dev-docs/reference/evaluations.md` §3, rows added in phase 1):

| Purpose | Routes | Gate |
|---|---|---|
| Variants, read | `GET /{id}/variants` | Admin |
| Variants, write | `POST /{id}/variants`, `PATCH /{id}/variants/{variant_id}`, `DELETE /{id}/variants/{variant_id}` | Admin +AI |
| Estimate | `POST /{id}/estimate` (writes nothing; runs the trigger's preflight, `_require_launchable`, before planning, so it never estimates a launch the trigger refuses; `POST /{id}/placebo/estimate` runs none today and its alias gains it, D13) | Admin |
| Launch | `POST /{id}/trigger` with `variants` and `trials` (unchanged gate) | Admin +AI |

The validator resolves every target against the agent as the evaluation's owner sees it (a removed tool must be one the agent binds, a pinned version must exist) and answers 422 naming the change otherwise. The evaluation page gets a **Variants** section: one row per variant with its changes in words, enabled switch, and an editor whose target pickers list only what the agent has.

### 6.2 Launching

`POST /evaluations/{id}/trigger` gains `variants` (`"enabled"` by default, a list of ids, or `[]`) and `trials` (default 1 without variants, 5 with). `POST /evaluations/{id}/estimate` answers D12 for the same body. The plan is `plan_launch`'s, multiplied (`plan_variant_launch`, `services/evaluation/variants/launch.py`): for each subject x model, the reference plus each applicable variant (a shared variant on each agent; an agent's variant on that agent; none on a flow or external subject), times the trials, in the seeded interleaved order. `add_launch_runs` loses its placebo-specific `comparison` argument in favour of a list of planned runs (`OrderedRun`: subject, model, trial and the run's own columns, a variant's or a placebo arm's); every run of the call shares one `launch_id` (#3286).

A launch with variants or trials is refused (422, nothing written) for: an id that is not one of the evaluation's variants, callback mode (an external system would have to answer every variant and trial), a placebo comparison in the same body, a variant its agent no longer accepts (D3), the execution cap (D12); a Full Loop launch whose agents hold tools that run unapproved asks for `confirm_write_tools` (D9). The agent tool `trigger_evaluation` launches the reference only until phase 2 (section 6.6).

The schedule and Platform Health launch the reference only unless their configuration names variants (a scheduled regression check stays one run per subject x model).

### 6.3 Applying a variant in the turn

At run start, the engine builds the run's overrides as today (snapshot, then placebo) and then applies `variant_snapshot` through the op catalog (`variant_overrides`, `services/evaluation/variants/apply.py`). A `pin` whose version no longer exists fails the run, naming the variant and the version. Several ops write the same key, so the merge is per entry, never per key:

- map keys (`skill_versions`, `skill_substitutes`) merge entry by entry over the snapshot's: `pin skill:A` changes A's pin and leaves every other skill on its snapshot version;
- list keys (`skill_ids_removed`) take the union;
- `prompt_fragment` is rebuilt once, from the snapshot's Prompt versions with every `pin prompt:` and `remove prompt:` applied, after all ops;
- scalar keys (`persona`, `guardrails`, `temperature`, `reasoning_effort`, `max_iterations`) take the variant's value.

The save-time refusals of D3 (two changes on one target, a group beside its member) leave no two ops on one entry. Phase 1 ops produce only keys the turn reads today. Phase 3 adds one key per element kind (`removed_builtin_tool_ids`, `removed_custom_tool_ids`, `removed_mcp_server_ids`, `removed_knowledge_base_ids`, `removed_integration_providers`, `removed_handover_agent_ids`), each read where `run_agent_chat` assembles that kind (integrations: in the turn's resolution, where `_build_evaluation_integration_tools` builds the evaluation's bundle, D11, and in every prompt line read from the bindings: the missing-integration notice, the multiple-messaging-platforms directive, the untrusted-content policy, the Scope(s) block's elements (`element_scope.scope_without_providers`); and by a pipeline step that reads them; built-in groups: also the inventory line, `inventory_context_for`; handover peers: also the owned-agent path of an agent holding the agent-builder tools, `owned_target_resolver`), under `evaluation_mode`, and filtered before the tool list and the prompt's capability lines are built, so the model is told nothing about a removed element. LLM Only reads `persona` and `temperature` only; a variant whose ops LLM Only cannot apply is refused on an LLM Only evaluation at save time, not silently ignored.

### 6.4 What a variant never reaches

The agents the evaluated turn consults, transfers to or delegates to; memory (off for the whole evaluation chain); the evaluation's scoring. The run detail says so next to the variant's changes. A copy the evaluated agent spawns of itself (self fan-out) runs outside evaluation mode, so for now it runs the agent as stored, without the run's overrides; #7168 tracks flagging it, then running it as the run configures the agent.

### 6.5 Statistics and display

`services/evaluation/variant_stats.py` generalises `placebo_stats.py` (D8): cells keyed `(subject, model, variant)` instead of the three named arms; the reference is the variant `NULL`; the metric roll-ups stay the suite's (`reduce_grouped_metrics`). Statistics are computed once, when the launch's runs have all finished, and stored with the launch, as `settle_placebo_comparisons` stores a comparison's results; a read serves the stored result and never runs the bootstrap. The computation runs off the event loop (`asyncio.to_thread`, as `comparison_results`) with no lock held, and is bounded by the cap: each (subject, model, variant) cell draws `RESAMPLES` x its entries per reported outcome (`_bootstrap` runs once per outcome), and the cells' entries sum to at most `MAX_COMPARISON_EXECUTIONS` / trials. A cell reports m + 4 outcomes for m selected quality metrics: the two verdict outcomes, each metric, tokens and duration (12 with 8 metrics). So a launch's statistics draw at most (m + 4) x 10,000 x 2,000 entries (240 million with 8 metrics), vectorised in blocks of 1,000 (`_BLOCK`): tens of seconds of CPU on one worker thread, once per launch and per rescore, never on a read. A rescore of one of the launch's runs computes them again when it completes. The **Variant effects** card shows, per subject x model, one row per variant: its changes, the Overall Quality difference and cost ratio with their intervals, the verdict, the per-metric quality, tokens and duration rows for information, and a link to compare its runs with the reference's.

### 6.6 Agent tools

`trigger_evaluation` and the evaluation summary tools gain `variants` and `trials`, and a `get_variant_effects` tool replaces `get_placebo_comparison` (kept as an alias while stored comparisons exist).

### 6.7 Platform Health

**Two meanings of "variant".** Platform Health already calls its drafted text a variant (`services/health/variants.py`: `check_variant`, `TEXT_CHANGE_TYPES`; `variant_text` and `variant_run_ids` on the experiment). In this section that text is the **draft**, and a **variant** is this design's. After phase 5, an experiment's draft is carried by one evaluation variant whose single change is `set persona` or `set skill:<id>` with the draft's text. In code, the evaluation's is `EvaluationVariant` (`evaluation_variants`, `services/evaluation/variants/`); Health's stored columns keep their names, and its new code calls its text the draft.

Today an experiment makes two sandbox copies of its source (`text_kinds.py`): one as is, the baseline arm, and one with the drafted persona written into it, Health's variant arm. It needs a copy, not the production agent: it replays production cases and intercepts their writes, keyed on the copy's row (D9). It needs a second one only because a launch cannot change one subject at run time. Variants can: the experiment keeps one copy, which runs as the reference and under one variant holding the draft (`set persona` or `set skill:<id>`). This:

- halves the copies an experiment creates;
- makes skill experiments possible: a skill is shared, so it is never written into a copy; the drafted text stands in for it through an overlay on the variant arm (`skill_substitutes`), which a launch does not take per subject (`quality_deps.SUBJECT_OVERLAYS_AVAILABLE` is false), so every skill experiment is skipped as `evaluation_unavailable` today. `set skill:<id>` is that overlay;
- gives experiments the shared statistics: the 2-point margin becomes D8's minimum effect, and an experiment can afford 2 or 3 trials within the same budget once it runs one copy (`quality_deps.MAX_TRIALS` is 1 today).

The settlement then counts each arm's simulated writes by its own runs, not by copy: it sums `sandbox_runs` per copy today (`simulated_write_counts`), which on one copy would give each arm both arms' writes. A sandbox run already names the evaluation run it served (`case_ref` is `eval:<run id>:<entry id>`, `sandbox_cases.py`), so the count filters on the arm's run ids (`baseline_run_ids`, `variant_run_ids`); no column is added.

The third kind, `assignment_prompt`, stays unavailable on its current path (`dataset_target` returns `None`: no per-subject input template renders an assignment's prompt on the same cases as its baseline). An assignment's prompt is not part of the agent's configuration, so the catalog has no op for it and phase 5 leaves it as it is.

Flow experiments keep copies of the flow: a flow has no variants (non-goal). The filing rules (`filing_verdict`) and the proposal's candidate run are unchanged.

## 7. Delivery

Each phase ships alone and leaves chat and assignments unchanged.

| Phase | Content | Reference updated (`dev-docs/reference/evaluations.md` unless named) | Needs |
|---|---|---|---|
| 1 | Table, run columns, CRUD API and Variants section; `set` (including `skill:<id>`), `pin`, `remove` on Prompts and skills; applicability checks; launch with variants and trials, reuse off; Activity tags; run detail changes; Compare and leaderboard keys, Overview on the reference's first trial; estimate and cap; the variant's fingerprint part; the placebo filters extended to variants; replay refusal; export and import of variants; tripwire and side-by-side tests | §1 (table, run columns), §3 (routes, gates, trigger body), §7 (never reuses, fingerprint), §8 (replay refusal), §11 (package) | #3286 |
| 2 | Variant statistics and the Variant effects card; agent tools | §1 (stored statistics), §3 (effects read), §13 (agent tools) | Phase 1 |
| 3 | Element removals (tools, MCP servers, knowledge bases, integrations, handovers) | §4 (Full Loop) | Phase 1 |
| 4 | Placebo as ops; the placebo preset; the legacy card for stored comparisons | §1 (`placebo_config`), §3 (placebo routes); `agent-placebo-evaluation.md` | Phase 2 |
| 5 | Platform Health experiments on one copy plus a variant; simulated writes counted per arm | `health-evaluation.md` | Phase 2 |
| 6 | Reuse for single-trial variant launches | §7 | #3275, #3277 |

## 8. Risks

| Risk | Mitigation |
|---|---|
| A variant key leaks into chat or an assignment | Reads under `evaluation_mode` only; tripwire test (D11) |
| A variant's answer reused as another's, or a trial as another trial | A variant's fingerprint carries its snapshot from phase 1; no reuse in a variant launch until the fingerprint carries the state, never across trials (D10) |
| A launch's cost explodes (agents x models x variants x trials) | Estimate before launch, execution cap (D12) |
| A small, significant difference read as an improvement | Minimum effect on top of significance (D8) |
| Evaluated turn differs from chat on provider and prompt order, so a model or temperature effect measures something chat does not do | #3282, independent of this design; the card states the evaluation's execution conditions |
| One Platform Health copy serves both arms, so each arm's write warning counts the other's writes | Counted by the arm's run ids, not by copy (section 6.7) |
| A target removed or renamed between saving and running | Resolved again at run start; the run fails with the reason (D3) |
| A paid run measures a change the model or agent ignores | Applicability per op: refused at save, refused at launch when the agent changed since, skipped per model with its reason (D3) |
| A lone variant run re-run with no reference to compare | Replay refuses every run of a variant launch; trigger-from-runs takes it only with its whole launch; resume keeps its launch (D6) |

## 9. Open questions for review

1. Shared variants (`set` ops on every agent): in the first delivery, or per-agent variants only? Built so far: per-agent only (#4966, `agent_id` NOT NULL). Shared variants would add a nullable `agent_id` without changing the per-agent ones; awaiting product confirmation.
2. ~~Default trials with variants: 3 (proposed) or the placebo's 5?~~ Decided: 5, the placebo's (#6193).
3. Should a scheduled evaluation be allowed to run variants, or stay a reference-only regression check?
4. Phase 5 (Platform Health) before or after phase 4 (placebo)?
