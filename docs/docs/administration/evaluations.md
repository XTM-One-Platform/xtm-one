# Evaluations

An evaluation runs agents, on one or more models, against the test cases of a dataset, and scores every answer. Use it to pick a model for an agent, to check that a new persona, prompt or model does not make the answers worse, or to follow an agent's quality over time. Evaluations and datasets are administrator tools, under `Evaluations`.

This page follows the work in order: build a dataset, create an evaluation, choose how it scores and how its agents run, run it, read the results, then compare and improve.

## How an evaluation works

- A **dataset** holds the test cases. Each **entry** has a prompt for the agent, optionally files, and the **expected answer**: the answer the agent should give.
- The **output family** is the shape every expected answer takes: `STIX Bundle`, `JSON`, `Classification` (a set of labels) or `Prose`. It decides which metrics compare the agent's answer with the expected one.
- An **evaluation** links datasets, agents and models, and sets how to score and how the agents run.
- A **launch** starts the evaluation once. It creates one **run** per agent and model, and each run answers every entry of the linked datasets. An agent that does not call a model runs once per launch, shown as `Model-independent`.

Every run gets three scores, from 0 to 100, kept apart so that one never hides another:

| Score | What it answers |
| --- | --- |
| `Judge Quality` | What an LLM judge thinks of the answers, on five sub-scores. |
| `Overall Quality` | How close the answers are to the expected ones, measured by the output family's metrics, without an LLM. |
| `Overall Performance` | How fast, cheap and reliable the run is, compared with the evaluation's other runs. |

Every setting, score, metric and column of these pages has a tooltip: hover it, or reach it with the keyboard.

In copilot / dev mode, the platform ships a ready-made benchmark: the `OCR benchmark` dataset and evaluation, which score how faithfully a model transcribes six documents. It runs the built-in `Document Transcriber` agent, on that agent's default model until you add the models to compare, and only when you run it.

## Build a dataset

Open `Evaluations`, then `Datasets`, and select `New Dataset`. Give it a name and, optionally, a description and `Default Judge Instructions`: what the LLM judge is told for every entry.

Open the dataset:

- Its `Settings` tab holds the name, description, default judge instructions, the `Read-only` switch and, in the `Output Family` card, the **output family**.
- Its `Entries` tab lists the entries. `Add Entry` opens one with:
    - `Input Prompt`: the message sent to the agent. An entry needs a prompt, a file, or both.
    - `Expected Answer`: the answer the agent should give, in the output family's shape.
    - `Attach File`: files the agent receives with the prompt, as in a chat.
    - `Judge Instructions`: what the LLM judge is told for this entry only.

Two families need more:

- **JSON**: a `JSON Schema` every expected answer must match. An entry can override it. `Seed from Agent` fills the schema with the one an agent declares for its output: check it, then save.
- **Classification**: a `Label Vocabulary`, the closed set of labels every expected answer is drawn from.

Each expected answer is checked against the schema or the vocabulary when you save it.

!!! note "A new dataset has no output family"
    Set one in the dataset's `Settings` tab: an evaluation linked to a dataset without one cannot run or re-score.

The evaluation's `Dataset` tab shows each linked dataset's family. It marks `Needs family` on a dataset that has none, as the dataset list and page do, and `Family conflict` on one whose family differs from the evaluation's, after either was changed: set the same family on both.

### Versions

A dataset saves a new version each time its entries, files, JSON schema or label vocabulary change, and when an evaluation first runs on it. The `Versions` tab lists them; select one to read its entries as they were. A run is scored against the version current at its launch, so editing a dataset never changes past results. A run scored against an older version says so on its page.

### Import and share

- `HuggingFace` imports a dataset from the HuggingFace Hub: enter its id, choose the split and the rows, then map its columns to the prompt, the expected answer and the judge instructions. A dataset identical to one you already have opens that one instead.
- From GitHub, administrators click **GitHub** on the Datasets page, name a public repository (and a branch, tag or commit), check its folders and license, and hand it to the assistant; they can also ask the General Assistant directly (its `dataset-import-from-github` skill). It reads the repository, explains what the data holds, how it maps onto a dataset and its license, writes a conversion script run in the code sandbox, previews the dataset until the import accepts it, and imports it once you agree. The dataset records the repository, commit, files and script it came from, and its description says how it departs from the published data. It needs the code interpreter.
- `Import ZIP` and `Export as ZIP` move a dataset, files included, between platforms. A ZIP can reach 500 MB, and a file attached to an entry 40 MB. Behind a reverse proxy, its body-size limit must allow them ([Exposing the platform](../deployment/installation.md#exposing-the-platform)).
- `Read-only` locks a dataset's entries, settings and output family, and prevents deleting it, until you turn it off. Its sharing and its owner are not locked.

### Share and transfer

Evaluations, datasets and training jobs each have **Share** and **Transfer** buttons on their page.

- `Share` adds the people and groups you pick, each with `Can view` or `Can edit`, or makes it company-managed: it then appears in every administrator's lists. Evaluations stay open to administrators only: sharing decides whose lists show it, and any administrator can still open and edit it from its link.
- `Transfer` gives it to another active administrator; `Keep edit access` keeps you on its sharing. An evaluation runs as its owner, so the new owner must see every agent and flow it evaluates. Built-in datasets and the datasets Platform Health builds cannot be transferred.
- The Training page lists your own jobs, those shared with you and the company-managed ones. The jobs that existed before sharing was added are company-managed.

## Create an evaluation

From `Evaluations`, select `New Evaluation`. The `Create Evaluation` page has five cards:

1. `Settings`: the name, a description and how the agents run (see [Choose how the agents run](#choose-how-the-agents-run)).
2. `Scoring`: the output family, the LLM judge and how the scores are computed (see [Choose how it scores](#choose-how-it-scores)).
3. `Agents`: the agents to evaluate. Mark one as `Baseline`, your reference agent: it shows a star in the run lists, `Compare` and `Search Runs`, and changes no score. An evaluation runs as its owner, with what each agent carries (its integrations, knowledge bases, skills), so it takes only agents its owner can use like anyone else: their own, those shared with them or their groups, and company-managed ones. Being an administrator does not widen that list. If an agent stops being shared with the owner, the evaluation no longer runs until the agent is removed from it or shared again; a copy needs every agent shared with whoever copies it.
4. `Models`: `Use agent's own model` runs each agent on its configured model; add models to run each agent on them too. A disabled model stays on the evaluation but is skipped until you enable it. The models offered are those of the evaluation owner's providers, also when an administrator edits it. A saved model none of them offers any more is marked `Unavailable`, here and in the `Run` menu, where it cannot be selected: a run that includes it is refused, so remove it or configure a provider that serves it. A disabled model is left out of runs, but stays marked. Copying an evaluation makes you its owner: a model none of your providers offers is kept, marked `Unavailable`, and the copy says so.
5. `Datasets`: link datasets of the evaluation's output family, or with none yet. `New Dataset` creates one here with the output family chosen in `Scoring`. You can link more later from the evaluation's `Dataset` tab.

Select `Create Evaluation`. The evaluation's `Configuration` tab then shows the same settings, plus the judge's model and instructions, `Overall Score Composition`, `Output extractors` and tags: select `Edit configuration` to change them.

## Choose how it scores

### The output family's metrics

The output family decides which metrics compare the answers, without an LLM:

| Family | What it scores | Metrics, for example |
| --- | --- | --- |
| `STIX Bundle` | STIX 2.1 bundles, object by object and relationship by relationship | Entity F1, Relationship F1, Entity F1 Aligned, Relationship F1 Aligned, Entity F1 Soft, Valid STIX 2.1 |
| `JSON` | Any JSON answer, field by field as its schema declares | Field Accuracy, Schema Validity |
| `Classification` | A set of labels against the label vocabulary | Label F1, Exact Label Set, Only Known Labels |
| `Prose` | Free text against a reference answer | Word Overlap F1, Word Sequence Overlap (ROUGE-L) |

For a `STIX Bundle` evaluation, `Entity F1` and `Relationship F1` count an object only when the answer names it exactly as the expected bundle does (case and spacing aside), which is how OpenCTI recognises an object it already holds. The aligned metrics read the answer as an analyst would: each answer object is paired with the one expected object it names, through its aliases, ATT&CK id, spelling variants (`U.S.`, `USA`, `United States`) and close types (an intrusion set and a threat actor of one name), and a relationship counts whichever name of its two ends the answer used. `Entity F1 Soft` also gives part of a match to a close name or a confusable type (malware or tool, sector or organization, country or region, an ATT&CK technique and its sub-technique). The detail of an entry lists what was missed, what was extra, and the fragments of an object the answer split in two.

For a `JSON` evaluation, `Per-Field Scoring` in `Configuration` changes how a field is scored, or how much it counts, where its schema's default does not fit. `Configuration` lists the fields you changed; select `Edit configuration` to change them.

Performance is measured the same way for every family: `End-to-End Latency`, `Time to First Token`, `Model Calls`, `Tool Calls`, `Retries`, `Total Tokens`, `Estimated LLM Cost`, `Completion Rate` and `Tool Error Rate`.

### Overall Score Composition

`Overall Score Composition`, in `Configuration`, chooses which metrics make up `Overall Quality` and `Overall Performance`, each with its own selection. `Use defaults` uses the family's default metrics. To choose them yourself, turn `Use defaults` off, then switch each metric on or off; turning it back on restores the defaults. Every metric is measured and stored either way: saving a new selection recalculates the scores of every run at once, without running the agents again.

### The LLM judge

The LLM judge reads each answer next to the expected one and grades five sub-scores, from 0 to 100: `Tool Selection`, `Completeness`, `Accuracy`, `Instruction Adherence` and `Coherence`. They combine into the entry's judge score. Turned off in `Scoring`, no judge runs and `Judge Quality` reads N/A; the output family's metrics still score.

- `Evaluator Model`, in `Configuration`, is the model the judge runs on. `Platform default` uses the platform's default model.
- `Judge Instructions` tell the judge what to look for. An entry's instructions replace the evaluation's, which replace the dataset's: they are never combined. The evaluation's are set in `Configuration`.
- `Sub-Score Weights` set how much each sub-score counts in the judge score, 20% each by default. They are set when you create the evaluation; `Configuration` shows them but does not change them, since a change would not re-score the runs already scored.
- `Judge Output Budget` is the most tokens the judge may use for its verdict (8192 by default). A verdict cut at that budget counts as a judge failure: raise it if long answers leave verdicts unscored.

### Consistency and comparison

- `Consistency Penalty` lowers the scores of a run that is uneven across entries: each metric's mean is shifted toward the worse side in proportion to its spread, by the factor k (0.5 by default). A higher k favours agents that do well on every entry.
- `Performance Tolerance` sets how close to the best run a run must be to score 100 on a performance metric (5 % by default). The worst run scores 0; the others score in between. `Overall Performance` therefore compares runs within one evaluation, and changes as runs are added.

## Map an agent's answer: output extractors

An agent rarely answers in exactly the shape the evaluation scores: it may wrap a JSON object in text, or put its labels inside a larger object. An output extractor turns its answer into that shape before the output family's metrics score it. It is set per agent, in `Output extractors`:

- **Source**: the agent's answer, or the output or input of the agent's last successful call to a named tool.
- **Operations**, run in order, each on the previous one's result: find the JSON in a text, read a text as JSON, take the value at a path, list an object's keys or values, and others.
- **Output kind**: what the last operation must produce: a label set for `Classification`, an object or an array for `JSON`, an object for `STIX bundle`.

On a STIX bundle evaluation, an extractor that finds the bundle in a fenced or wrapped answer lets its entities and relationships be scored. `Readable Bundle` and `Valid STIX 2.1` still read the answer as written, so a wrapped bundle keeps their penalty: add `Readable Bundle` to the `Overall Score Composition` to count it in the overall score.

The preview runs the extractor on a stored result or a pasted sample, so you can check it before saving. An agent with no extractor is scored on its raw answer. On a run's page, an entry shows the extracted answer next to the raw one, or why the extraction failed.

## Choose how the agents run

The `Settings` card holds how the agents run during an evaluation.

### Execution mode

- `Full Loop with Tools`, the default, runs the agent as it is configured: its handovers, tools and knowledge bases. Every agent of a handover chain counts in the entry's tokens, cost and calls.
- `LLM Only` sends only the agent's persona and the entry to the model, so it measures the model and the persona alone. Its runs are labeled `LLM Only` wherever they are shown.

In both modes, an agent whose output format is JSON delivers bare JSON, as in a chat. In Full Loop, an entry whose agent run fails is recorded with its error and scored 0.

### Compare with the way people work without an agent

To see what your agents add over the way people work without them, handing the document and a prompt to a general-purpose model, use the `Without an agent` card of the `Configuration` tab (select `Edit configuration`). It adds two kinds of subject beside the agents: a bare model, which the platform runs, and imported answers, which you collect yourself in a chat application.

#### Bare model

Add a bare model with the `Bare model` kind. A bare model receives each entry's prompt and files and nothing else: no persona, tool, knowledge base or memory, and no instruction that nobody will answer its questions. It runs once per model of the evaluation, and on each agent's own model when `Use agent's own model` is on, so each agent reads beside the same model bare. Its answers are judged and scored like an agent's, and you can mark it as the `Baseline` to compare the agents with it.

- `System prompt`: optional. Left empty, the model receives the entry alone, as in a chat window.
- `Temperature`: optional, from 0 to 2. Left empty, the vendors' default, 1.
- `JSON output`: off by default. On, the platform asks the provider for a JSON object, through the provider's JSON mode where it has one (OpenAI and OpenAI-compatible endpoints, LM Studio, Gemini; Anthropic and Bedrock have none), and scores the JSON in the answer without a code fence or text around it, as for an agent whose output format is JSON. Turn it on for a `STIX Bundle` or `Structured JSON` evaluation: off, a bundle wrapped in a ```` ```json ```` fence is scored as written, and scores 0 for its wrapping. It does not fix the content: a bundle with a wrong type or broken JSON still scores what it is worth. OpenAI's JSON mode needs the word JSON somewhere in the request: if the entries do not say it, say it in the system prompt, or the provider refuses each entry.

These settings are fixed once the bare model is added: to try another setup, add another bare model. Its runs are labeled `Bare model`. An evaluation with a bare model cannot be exported, and a placebo comparison or callback mode applies to agents only.

The model is reached through the providers the platform uses, not through a vendor's chat application, which adds its own instructions and tools: a bare model measures the model, not the application.

A bare model and `LLM Only` ask for each answer with the model's maximum output, as `Full Loop with Tools` does. Some providers refuse a request when the prompt and that maximum together exceed the model's context window: the entry then fails with the provider's message. Lower that model's maximum output on its provider configuration (the `max_output_tokens` field of the provider settings API) and run again.

#### Imported answers

To measure the chat application itself (ChatGPT, Claude, Gemini, as people use them), add a subject with the `Imported answers` kind, then select `Import answers` on it. The dialog lists each entry's prompt and the names of its files: give them to the application as a person would, paste each answer, and say where the answers come from (for example `ChatGPT app, GPT-5`). `Import and score` stores the answers as one run, named after that label, and scores it like any other run: the same judge and metrics, and it can be the `Baseline`. An entry left empty is left out of the run, which shows how many entries were answered.

Nothing runs on the platform for imported answers: the `Run` button skips them, a run of imported answers cannot be replayed or re-run (import new answers instead, or `Re-score` it), and it has no performance measure, so it is left out of Overall Performance. Its runs are labeled `Imported answers`.

In both modes, a run measures the model it names: every model call of the evaluated agent goes to that model, and the agents it hands work to in Full Loop run on their own models alone. The failover to another provider or to the fallback model, and the switch to a cheaper model when a budget runs out, keep a chat answering but do not apply to an evaluation run. The same holds for a flow under evaluation: its LLM nodes and its agents run on the models they are set to, and so do the flows, assignments and delegated tasks it starts. When the provider refuses the model, for example because its key or gateway policy does not allow it, each entry fails with that error, is left out of the scores, and a run where no entry could be scored ends `Failed`.

### Run mode and timeout

- `Run Mode`: `Parallel`, the default, starts a launch's runs together, a limited number at a time; `Sequential` runs them one after another.
- `Execution Timeout (s)`: how long a launch may go without finishing an entry (3600 by default). Every finished entry restarts the count, so a launch that keeps progressing runs to its end, however many runs and entries it has. Past it, its runs fail and can be resumed.

### Prediction reuse

With `Prediction Reuse` on, the default, a run copies a stored answer instead of running the agent again when nothing that shapes the answer changed: the agent, model, execution mode, persona, prompt and setting versions, the entry and its files, and the knowledge bases. The agent's other settings count too: its name and description, its skills (their content, files and load mode), its output format, the names, descriptions and order of its prompts, the names, descriptions and write access of its knowledge bases, its configuration and budget, its organization context and the organization profile it sends, its fleet's autonomy level and instructions, its owner, and the platform defaults it falls back on for reasoning effort and iterations. Each run records them as they were when it started. Only successful answers are copied, and scores are always recomputed. An answer produced in a degraded state is scored in its own run but never copied, so a later run asks the agent again: an MCP server could not be reached, a `Prepare tool` or `Finalize tool` failed, the run budget cut the answer short or stopped the agent's work before it answered, the model did not answer in time, or the answer ended on a tool call held for approval. A copied entry is marked `Reused`: its performance metrics are its source run's.

### Prompt guards

`Apply prompt guards` checks each prompt and answer with the platform's prompt guard, as chat does: a blocked prompt is refused and a withheld answer is scored as the withheld message. It is off by default, since each check can cost model calls. Runs that applied it show a `Prompt guard` badge.

### Tool approval

`Require tool approval` is off by default: nobody can approve during a run, so tools run without approval, and the settings list the tools marked "always ask" that will run unapproved. Turned on, a call that needs approval ends the entry, which is scored as it is and shows `Needed approval`; the run shows a `Tool approval` badge.

## Run it

- `Run`, or `Run All` in its menu, launches every agent on every enabled model, and on each agent's default model when the evaluation uses it.
- `Run Selected`, in the same menu, launches only the models you pick under `Run on`. A model the evaluation does not have yet is added to its enabled models.
- To run it on a schedule, turn on `Scheduled Run` in the `Settings` card and enter a cron expression, read in UTC: Daily at 8 AM starts at 08:00 UTC. On a saved evaluation, `Automatic runs` off pauses the schedule without removing it.
- An agent, through the platform tools, or the API can launch it too.

Every launch is checked first: the evaluation and its datasets have an output family, disabled models are left out, and every model is offered by a provider. A launch you start is refused with the reason; a scheduled one is skipped, and its reason written to the platform log.

`Cancel all runs in this batch`, on a group of runs in `Activity`, stops its running and pending runs.

### Export and import

`Export evaluation bundle` saves the evaluation with its agents, datasets, variants and runs to a ZIP file, every trial of a launch included; a placebo comparison's runs stay out. `Import Evaluation`, on the `Evaluations` page, brings one in. Its runs keep the scores they had, and a variant's runs the variant as they ran it. It arrives with automatic runs off, so its schedule never fires until you turn it on. A model none of your providers offers is kept, marked `Unavailable`, and named in the import's warnings. A variant's change that names a prompt, a skill, a custom tool, an MCP server, a knowledge base, a handover agent or a persona version of the exporting platform cannot mean the same here (a built-in tool group or an integration provider is named alike everywhere, so its change is kept), and neither can a change the imported agent refuses: each is left out and named in the warnings, and a variant left with no change is not created. A malformed file is refused with the field at fault. An import that fails creates nothing, so you can correct the file and import it again.

## Read the results

### The Overview

The evaluation's `Overview` ranks its agents and models on each score: the `Leader` of each, its `Top 10`, and charts of each score over time and of each pair of scores against each other. A score's number is coloured by its band: green from 70, orange from 40, red below. The dot beside a score's name only says which score it is.

### Activity

`Activity` lists the runs grouped by the launch that started them (a click on `Run`, a schedule, a placebo comparison, a re-run, an import), newest first, with each run's scores, versions and status. Runs recorded before launches were tracked are grouped by the minute they started and their reason. Each page holds whole launches, so a launch's card shows all its runs, and its actions apply to all of them. A launch of more than 100 runs lists its 100 newest, and its card says so: its actions apply to those. Select runs to re-run, re-score, compare or delete them.

`Columns` picks the columns shown: the three overall scores, `Cost` and every quality metric of the evaluation's family. A `STIX Bundle` evaluation shows `Bundle F1`, `Entity F1` and `Relationship F1` until you pick, with `Judge Quality` when its judge is on and `Overall Performance`; another family shows the three overall scores. A metric shows the run's own figure over the entries its scores count, before the consistency penalty `Overall Quality` applies. `Bundle F1` counts the objects and the relationships together, as the comparison does. The pick is kept on the evaluation, the same for everyone who opens it; only the people who can edit the evaluation change it, and changing its family brings back the family's columns.

`Cost` is hidden until you pick it. It shows each run's total estimated cost, in US dollars: the agent's LLM calls, added up over the entries the run's scores count, without the judge. A reused answer is priced from the execution it reuses, so the figure is what the run's answers cost to produce, not necessarily what that launch spent; it has no cost where that execution's usage cannot be counted. A total marked `partial` adds up only some of those entries, and `N/A` means none has a recorded cost, for instance because its model has no price. Where the deployment hides cost data (`OBSERVABILITY_COST_DATA_ENABLED=false`), every cost on the evaluation pages reads `--$`: this column, a run's and an entry's `Estimated LLM Cost`, the comparison with its `Leaderboard`, `Results` and run review, and their CSV exports. `Leaderboard` then offers no cost ranking and `Results` charts quality against time only. Costs are still recorded, and an exported evaluation package carries them.

### A run

A run's page shows its three scores, its duration, the versions it ran with and its parameters, then:

- `Metrics`: every metric the run measured, under `Overall Quality`, `Overall Performance` and `Execution Telemetry`. Each row says whether it counted in the score, what it contributed, and its mean, median, 95th percentile, minimum and maximum over the entries.
- `Dataset Results`: one row per entry, with its judge score and duration. Open an entry to read the agent's answer, the extracted answer, the expected one, the judge's sub-scores and reasoning, its metrics, and the timeline of the agent's steps.

An entry shows the metrics that mean something on a single entry. A `Classification` entry, for example, shows one `Label F1` with its labels found, missed and extra; the run's `Metrics` panel keeps the three ways of averaging it across entries: `(Micro)`, `(Macro)` and `(Samples)`.

### What is left out of the scores

Some entries are measured but left out of the scores, and the run says how many and why:

- **Execution anomalies**: an entry that failed with a transient provider error (an overload, a rate limit, a server error) or that the platform could not run. They say nothing about the agent: re-run them.
  - An agent with `Skip LLM` whose `Prepare tool` or `Finalize tool` refused or returned an error (no input, no licence, an integration without a base URL) is one the platform could not run. The entry shows the tool's message; fix the configuration and run again. Its answer is never reused.
  - An answer of a bare model or of `LLM Only` is asked for once, with all the output room the model has. Cut there, it is not one the platform could not run: the model answered, too long for its own limit, so the entry fails and counts as 0.
  - An entry whose answer still came although some of the model calls made for it were refused (a tool that went on without them: the provider rejected the key or its spending limit is spent, or a quota or licence stopped them) is one the platform could not run properly: the answer measures the refusal, not the model. It is still judged and scored, for information only: the entry is marked `For information only`, its judge score shown in parentheses, and the comparisons draw it faded on a dashed line, in no figure. Fix the key or the budget and run it again.
- **Judge failures**: a verdict the judge could not deliver, or cut at its output budget. The entry keeps its other metrics.
- An entry with no value for a counted metric is left out of that metric, and the run lists the reasons.

## Compare and improve

- `Compare`, on two or more runs selected in `Activity`, shows their scores side by side, the parameters that differ, and every entry's answers, judge scores and timelines next to each other.
- **Compare models**: on an evaluation's page, `Compare models` (once two runs have completed) opens three tabs on its completed runs (the 50 newest):
    - `Leaderboard`: the launches (the runs started together, as `Activity` groups them; manual launches and scheduled reruns in two colours), each bar its best run, zoomed on the range reached; pick which launches are columns (`Latest`, `Best`, `Experiments`, `Scheduled reruns`, `All`, or click bars) and their order. Then either each agent and model against the launches, every cell one run's figure on its own entries with its trend, or `Every run, ranked`. Rank by Bundle F1, any family metric, the judge score, the cost or the duration. Click a run to review it; Shift+click a first run to make it the reference, then click the run to compare with it.
    - `Results`: the runs of one launch, every run of one setup (the same agent version, prompts, skills and settings: its reruns), the newest run of each configuration or every run; each agent and model ranked with a 95% interval; its figure against its LLM cost or agent time per entry, with the Pareto frontier (the configurations no cheaper or faster one beats); how far reruns of one setup spread, with the expected objects and relationships found in every run, in some or never; and the methodology to publish next to the figures. `Export CSV` downloads the ranking, `SVG` each chart, `Markdown` the methodology.
    - `Run against run`: one run against another, entry by entry, with the change and its 95% interval (the default model's run, then the baseline agent's, first; pick another pair above the chart), then every agent and model ranked with a 95% interval. On a `STIX Bundle` evaluation, click an entry of the chart to review both answers. Pick other runs in `Runs compared`.
- **Compare evaluations**: on the `Evaluations` page, select two to four evaluations of the same output family and click `Compare`. The comparison works on the entries their datasets share (the same expected answer; for `STIX Bundle`, the same objects and relationships whatever their identifiers) and on one run per agent and model of each evaluation, the newest unless you pick others in `Runs compared`. It shows:
    - `What can be compared`: for the entries, agents, input (text or attached file), models, metric suite, judge and run limits, what each evaluation has and what the difference means. When the judges differ, judge scores are left out; when the metric suites differ, re-score the older runs first.
    - `Same model in both evaluations`: each metric on the shared entries, the change and its 95% interval, cost and time per entry, and the change entry by entry.
    - `Every configuration on the shared entries`: one ranking of every agent and model with 95% intervals. A rank such as `1–4` means the run could be anywhere from first to fourth: with few entries, overlapping intervals mean no single best can be claimed.
    - `Do the shared entries stand for each dataset?`: each run on the shared entries against its other entries.
- **Run review** (`STIX Bundle`): `Review this run` on a run's page, a click on a run in the `Leaderboard`, or `Review bundle` on an entry opens one run over all its entries, against the dataset, nothing, or another run of the evaluation (pick them above, or a quick comparison):
    - the run's figures over its entries (Bundle F1, Entity F1, Relationship F1 with precision and recall, the judge score, cost and time), each with its change against the reference run or the previous run of the same agent and model;
    - `Where the entity points go`: its near-miss pairs by kind (another name or alias, the same ATT&CK id, other identifying properties...), its missing, spurious and duplicate objects; click a cause to see which entries have it;
    - every entry with its figure and change: click one to review it in place, with its score cards, the judge's reasoning, the objects by type and the five views below. An object's history across the runs of the same agent and model is in the panel on the right.

    An entry the run's figures leave out (a platform error or a judge failure) is left out here too; an answer the scorer could not read counts as everything missing.
- **Review a STIX bundle**: on a `STIX Bundle` entry, `Review bundle` (on an entry's line in a run), `Review bundles` (on an entry's line in `Compare`) or an entry of `Compare models` or `Compare evaluations` opens the expected bundle against the answers, object by object as the scorer compares them: by type, on the report text, side by side, as a relationship graph and as a knowledge graph. An object named differently from the expected one (another name or alias, an ATT&CK id, a defanged value) is shown next to it as a near-miss; it still counts as missed and spurious in the score.
- `Re-run full`, on a completed run, and `Replay`, on a failed or cancelled one, start a new run with the same versions and pinned dataset versions. `Re-run full` never reuses answers; `Replay` follows `Prediction Reuse`. The original run is not changed.
- `Resume`, on a failed run, or the play button of a batch for all its failed runs, finishes the same run where it stopped: its answers are kept and only the entries left without one run again, with the versions and settings it started with. A placebo comparison's run and a run of imported answers cannot be resumed.
- `Re-score` scores a run's stored answers again with the current scoring settings and replaces its scores. The agents do not run again; the judge, when on, calls its model again.
- **Tags** label an evaluation, its agents and its runs. A run's tags merge the three: the run's win over the agent's, which win over the evaluation's.
- `Search Runs`, on the `Evaluations` page, finds runs across every evaluation by a minimum score on any of the three scores, by tag, or baselines only.

## Placebo control

A score says how well an agent does, not why. A placebo control asks whether the agent's persona, its attached Prompts or its skills earn their place. Each agent runs next to a copy of itself where that text is replaced by a neutral text of the same length, delivered the same way. Optionally, it also runs next to a copy where the text is removed (the no-target arm). A text that does no better than its placebo adds length, not guidance.

### Set it up

In the evaluation's `Configuration` tab, open `Placebo control` and select `Set up`.

- **Targets.** `Persona`, `Attached Prompts`, `All skills`, or single skills, one target each. Prompts and skills targets need the `Full Loop with Tools` execution mode: in `LLM Only` the model sees the persona alone. An agent that lacks a target (no persona, no attached Prompt, a skill it is not bound to) gets no arm for it, and the comparison says so.
- **Trials per entry.** Each entry runs this many times in every arm, from 1 to 30 (5 by default).
- **No-target arm.** Also runs the agent with each target removed (on by default).
- **Custom placebo text.** Optional, at most 20,000 characters. Without it, the placebo comes from a neutral corpus shipped with the platform, in the original's language (English or French). Either way, the placebo shares no distinctive word with the names and descriptions it replaces, and its length is matched in the run model's tokens.

Exporting the evaluation carries the configuration. Importing it keeps every target except single skills, whose ids name skills of the instance it came from: the import says which it left out.

### Run it

In the evaluation's `Run` menu, select `Run placebo comparison`. It runs on the models you selected in the menu, or on all of them. Before it starts, the dialog shows:

- the runs, the agent executions (at most 2,000), the judge calls and the probe calls that measure each placebo in the model's tokens;
- an estimate of the tokens, from each agent and model's last measured run;
- the targets left out, its warnings, and every reason the comparison cannot run.

If the evaluation runs tool calls without approval, those tools run once per arm and trial. The dialog lists each agent's tool sources, and the comparison starts only once you switch on `Run them anyway`.

Scheduled runs never run a placebo comparison, and a comparison's runs never reuse an earlier answer.

### Read the results

The evaluation's `Overview` shows a `Placebo comparison` block with one row per agent, model and target:

- **Quality D**: the real agent's Overall Quality points minus its placebo's.
- **Tokens R**: the real agent's tokens divided by its placebo's. Below 1, the real agent is cheaper.
- **95 % intervals**: from 10,000 bootstrap resamples over the dataset entries.
- **Verdict**: `Beats placebo`, `Trade-off`, `Worse than placebo` or `No better than placebo`. It reads the p-values adjusted across the targets of one agent and model (Holm), below 0.05. With fewer than 3 entries it is `Not computable`, and below 10 entries it says to read it with care. A verdict that rests on tokens alone shows the lower bound of the quality difference next to it.
- **Against no target**: the real agent and its placebo, each compared with the no-target arm.
- For a skill target, how often each arm opened the skill (or its placebo) with `load_skill`.

The results come once every run of the comparison has finished. A row whose runs did not all complete has no verdict. Deleting one of its runs cancels the comparison; deleting every run of the evaluation removes it.

In `Activity`, `Search Runs`, the run detail and `Compare`, a comparison's runs carry a `Real`, `Placebo · <target>` or `No target · <target>` tag. They stay out of the leaders, the top 10 and the score charts, which rank configurations. The detail of a placebo run shows the placebo texts, their lengths against the originals, the corpus version, the seed and the language. A comparison's run cannot be re-run or re-scored on its own: run the comparison again.

The platform tools offer the same: `trigger_evaluation` takes a `placebo` option, `get_evaluation` returns the configuration, and `get_placebo_comparison` reads a comparison and its statistics.


## Fine-tune a model

**Evaluations > Training** fine-tunes an open-weight model on a dataset, on the
GPUs of a machine you enrolled as a runner: a DGX, a workstation, or a
Kubernetes node running a headless runner.

### Prepare the GPU machine

1. Install Docker, the NVIDIA driver (580 branch or later: the trainer runs on
   CUDA 13) and the NVIDIA container toolkit.
2. Enroll a headless runner on it and turn on its **Fine-tuning** capability.
3. Open **Training > Trainer on runners** and click **Install**. The runner
   pulls the trainer image, checks its version, tests the GPUs, and keeps the
   previous version so you can **Roll back**. With **Update automatically
   between jobs**, a platform upgrade that ships a new trainer updates it when
   no job runs.
   A roll back turns that switch off for the runner, so the next update does not
   bring back the version you left; turn it on again once a fixed version ships.

Models from gated Hugging Face repositories need `HF_TOKEN` in the runner's
environment.

If the machine also serves a model (vLLM on the same GPUs), a job cannot load
next to it. Add to the runner's `config.json` the commands that stop the
service before a job and start it again afterwards, each written as a list of
arguments:

```json
"training_pause": {
  "before": [["systemctl", "--user", "stop", "vllm"]],
  "after": [["systemctl", "--user", "start", "vllm"]]
}
```

The job page shows when the service was paused and resumed, and for how long.

### Train

1. Click **New training job**, then pick:
    - **SFT** to learn the expected answers of the dataset (a STIX bundle
      dataset teaches the model to answer with the bundle), or **DPO** to
      prefer the expected answer over the answers an evaluation run scored
      low;
    - the base model (a Hugging Face id), LoRA or QLoRA (4-bit, less memory).
      A model published quantized, such as an FP8 release, trains with LoRA
      as it is;
    - for a mixture-of-experts model, the expert weights to train, if any:
      left empty, the experts stay frozen and only the other layers learn;
    - **Run the model repository's code** when the model ships its tokenizer
      as code (Qwen4 does); allow it only for a repository you trust;
    - the share of entries held out for the evaluation, and the runner;
    - **Evaluate the trained model after training**, and an evaluation of the
      dataset, to score the trained model against its base (see below).
2. Click **Start**. The job page shows live the loss (raw and smoothed), the
   evaluation loss, the learning rate, the gradient norm, the throughput, the
   remaining time, every GPU's use, memory, temperature and power, and the
   trainer's logs. **Stop** ends the training at the next step.
3. Compare two jobs on the loss chart, or **Duplicate** a job to try other
   settings on the same split.

### Check what training changed

With **Evaluate the trained model after training** on, the trainer answers every
held-out entry twice once the training ends: with the trained adapter and
without it. The evaluation you chose scores both sets with its own metrics and
judge, as two runs named after the job (**· fine-tuned** and **· base**). The job
page then shows both scores and a verdict:

| Verdict | When |
|---|---|
| 🤩 Much better | the trained model scores 10 points or more above its base, on average |
| 🙂 Better | 2 points or more above |
| 😐 About the same | within 2 points |
| 🙁 Worse | 2 points or more below |
| 😵‍💫 Chaotic | a quarter of the entries or more gained 15 points or more while a quarter or more lost as much: the average hides it, read the runs |

The answers come from the model as the trainer loads it, without tools or an
agent. To evaluate it as your agents use it, serve the adapter with its base
model (the job page gives the `vllm serve` line), add the model to an
integration, and run an evaluation on the held-out entries.

### Train a model to work as an agent

A dataset of expected answers teaches a model the answer. To have an
open-weight model do an agent's work, calling the agent's tools itself, train
it on the runs the agent did well. Each training row is then a whole run: the
agent's system prompt, the tools it was offered, every tool call, every tool
result and the answer.

1. Run an evaluation of the agent, with a model that does the work well, on
   entries you keep for training. Never use the entries that will measure the
   trained model.
2. In **Evaluations > Training**, click **Dataset from traces**, then pick:
    - **Evaluation runs to read**: the finished runs of an agent;
    - **Minimum score** and **Scored on**: the judge's score, or one of the
      quality metrics of the runs. A result under it is left out, and one run
      is kept per prompt, the best scored;
    - **Keep apart the entries of**: the evaluations that will measure the
      trained model. None of their entries is written, nor the same prompt
      held by another dataset.
3. Read the preview: how many runs are kept, the tools they call, the longest
   run, and each result with its score, its assistant turns and its tool
   calls. A result left out says why; hover the reason to read what to do.
4. Click **Create and train**: the dataset is created and a training job
   opens on it. The job is marked **Agent trajectories** where an ordinary
   job is **Single-turn**.

The dataset is marked **For training** in **Evaluations > Datasets**. It is
for training only: its entries copy those your evaluations already score, so
evaluating it would score a model on what it was trained on. The evaluation
dataset pickers leave it out, linking it is refused, and an evaluation that
linked one earlier does not run until you unlink it. To measure the trained
model, evaluate the datasets the runs come from.

| Reason | What it means |
|---|---|
| Below the minimum score | the run did not do well enough to learn from |
| Entry of an evaluation kept apart | the entry measures the trained model: it never trains it |
| Tools not recorded | the run was made before runs kept their tool definitions: run the evaluation again |
| No final answer | the run stopped before answering (a budget, a cancel) |
| Another run answers this prompt better | one run is kept per prompt |
| Too large | the run does not fit in a training row |

What to know before training:

- The base model must support tool calls: its chat template has to render the
  tool definitions, the calls and their results, and keep the start of the
  conversation as it was once the model has answered (some templates show the
  system prompt only until the model's first answer). The trainer checks it
  before loading the model, and the job fails at once, naming the row, when it
  does not.
- A run longer than **Max sequence length** is cut, and what follows is not
  learned. The form gives the longest run in characters and the trainer's log
  in tokens: a run of dozens of tool calls needs a long sequence, and the
  memory that goes with it.
- Only the agent's own turns are learned. What a tool does on its side, such
  as asking a model of its own, is not.
- **Evaluate the trained model after training** is not offered: that step asks
  the model without its tools. Serve the adapter with its base model, with
  tool calling turned on in the server, add the model to an integration, and
  run the evaluation you kept apart with the agent on that model.
### Plan the trainings on your GPUs

**Training > Planning** shows every training job as a card on a board, by stage
(Planned, Queued, Training, Scoring, Review, Delivered, Failed or cancelled) or
by runner. When you create a job, give it a plan: an **objective**, a
**priority**, a **planned start** (empty: as soon as its runner is free) and
**Delivered when** (the held-out verdict the job must reach). Each card shows
the model, the data, the runner and its GPUs, the progress, the verdict and the
next action, so it says on its own what to do.

Drag a card to act on it: from Planned to Queued starts the job, from Queued or
Training to Failed stops it, from Review to Delivered delivers it with a note
(where the adapter is served), and an ended job dragged to Planned runs again.
By runner, drag a planned job to another runner to train it there.

An agent can deliver the board for you. The platform raises
`training_job.planned`, `training_job.due` (the planned start is reached),
`training_job.status_changed`, `training_job.scored` and
`training_job.delivered`; an administrator's assignment subscribed to them
(scope **Every object**) wakes on each and works the board with the training
tools (`get_training_job`, `next_training_job`, `start_training_job`,
`deliver_training_job`...): start each job at its planned start, start the
next job when a runner is freed, deliver the jobs that reach their verdict.

## Next step

Build a dataset from the questions your agents answer every day, then create an evaluation on it and run it on two models: the `Overview` tells you which one to keep.
