# The CTEM package

Issue #7232. The neutral CTEM code moves from flat `backend/app/services/ctem_*.py` modules into `services/ctem/<layer>/`, with imports going one way. No behaviour changes.

`backend/tests/test_ctem_layers.py` checks it, from three files in `backend/tests/data/`: `ctem_layers.toml` (the order, the layer of every module), `ctem_upward_imports.txt` (the imports still going the wrong way) and `ctem_cycles.txt` (the modules still in a cycle).

## What was measured

Static read of `main` at `4c321c63`, 29 December 2026: 208 flat modules and 13 already in the package.

| Figure | Value |
|---|---|
| Lines in the flat modules | 145,551 |
| Modules in an import cycle | 144, of which 142 in one |
| Share of the CTEM code in those modules | 87% |
| Imports of a CTEM module by another, inside a function | 1,953 of 2,304 |
| Pairs of modules where a lower layer imports a higher one | 195 |
| Private names used by another module | 101 |

The same read by definition (function, class, constant) gives the reason: **no definition of one module is in a cycle with a definition of another.** The only recursion is inside five modules. The import cycle comes from where the definitions sit, so moving definitions removes it. No event, registry or callback is needed to cut it.

With the layers below, 822 of 9,053 definitions sit in the wrong layer: 10,206 lines, 8% of the code. Moving them leaves no import going up.

This read follows names. It does not see a module loaded from a string, or a function passed as a value.

## Where it stands

| Figure | Start | After the `assets` cut | After the `signals` cut |
|---|---|---|---|
| Definitions in the wrong layer | 822 (10,206 lines) | 709 (9,123 lines) | 638 (8,521 lines) |
| Pairs of modules where a lower layer imports a higher one | 195 | 156 | 142 |
| Modules in an import cycle | 144 | 140 | 136 |

The `assets` cut moved 94 definitions, not the 140 simulated. `ctem_case_asset_table.py` reads cases, so it belongs to `cases` whole: only its 16 definitions about products and findings came down, and the case code it reads stays where it is.

The `signals` cut moved 80 definitions. The records of a pass and the Redis client went to `core`, the versions a signal states to `assets`: they read nothing higher, so the layers below `cases` can use them too. One constant is left for `signals`, `ctem_analyst_mark.MARKED_TYPE`: `ctem_signal_inbox.record` reads that module too, so the import stays until `record` moves to `cases`.

## Layers, lowest first

A module imports its own layer and the ones above it in this table.

| Layer | Holds |
|---|---|
| `core` | access rights, verticals, scoring, the shared small pieces |
| `assets` | primary assets, products, versions, the assets and devices of a case |
| `signals` | the signal, its inbox, listeners and declared sources |
| `risks` | accepted risks |
| `scoping` | the scope gate, exposure reads, settled and held decisions |
| `cases` | the case: opening, members, owner, versions over time, closing |
| `decisions` | gates, their answers, remediation decisions |
| `surface` | attack surface, crypto inventory, post-quantum readiness |
| `sources` | the scheduled reads of the connected sources |
| `ticketing` | tickets and their targets |
| `validation` | scenarios, retests, control measurement |
| `reporting` | case views, lists, metrics |
| `scheduling` | the passes, their slots, the case sweep, purge and resync |
| `repairs` | one-time repairs and backfills |

The order differs from the first sketch (cases below signals, risks and validation) because the code does: opening a case reads the signal, the accepted risks and the scope verdict. Every order tried with cases below them moves more code.

No other layer imports `repairs` in the end; two modules still do (`ctem_scope_gate_store`, `ctem_accepted_risk_fixed`) and are in the list to cut. Outside CTEM, `main.py`, `background_role.py`, the signals API and the CTEM administration tools do, and the test holds that list; two migrations do as well.

A module goes to `services/ctem/<layer>/<its name without ctem_>.py`. Two exceptions: `ctem_scanner_findings` becomes `sources/scanner_findings_sync.py`, since `sources/scanner_findings.py` exists, and `ctem/validation/contract.py` goes to `core`.

## Seams to cut

Each row is one pull request, or a few when it is too large to review. New files go straight into the package. The figures are a simulation, in this order. The count of modules can rise for a time, because splitting a module adds one; the share of code does not.

| Definitions moved into | Definitions | Lines | Code in a cycle after | Modules in a cycle after | Upward pairs after |
|---|---|---|---|---|---|
| `assets` (done) | 140 | 1,316 | 85% | 139 | 154 |
| `signals` (done) | 69 | 602 | 83% | 136 | 140 |
| `scheduling` | 5 | 469 | 83% | 140 | 136 |
| `cases` | 319 | 4,369 | 69% | 111 | 70 |
| `scoping` | 230 | 2,875 | 62% | 105 | 47 |
| `reporting` | 6 | 252 | 57% | 98 | 45 |
| `risks` | 39 | 243 | 53% | 80 | 6 |
| `decisions`, `sources`, `surface` | 14 | 80 | 53% | 80 | 0 |

The 80 modules left are in cycles inside one layer:

| Layer | Modules in each cycle |
|---|---|
| `cases` | 30, 2 |
| `assets` | 15, 2 |
| `scoping` | 10, 2 |
| `signals` | 5 |
| `scheduling` | 5 |
| `validation` | 4 |
| `ticketing` | 3 |
| `reporting` | 2 |

They are cut the same way, layer by layer, before the files of that layer move. The target is zero in total.

- **Small shared pieces first.** `SYSTEM_ACTOR`, `as_utc`, `PendingEvents`, `case_data`, `locked_case`, `_event` and `_transition` depend on almost nothing. They go to `core` or the lowest layer that can hold them, under public names.
- **A low module that starts high work goes up.** `record_signal`, the inbox drain and `evaluate_after_record` run the scope gate and open cases, so they belong to `cases`; `signals` keeps the signal itself.
- **`ctem_case_loop.py`** gives 120 definitions to `scoping` (which fix, product or device a signal is about), 33 to other layers, and keeps 341. Those split by responsibility: opening and joining, recording on a case, merging and folding, closing and reopening, repairs of its own data. The target file of each one is added to this page before the `cases` cut starts. `sweep` goes to `scheduling`, since only a background pass calls it.
- **One attack surface cut.** `ctem_attack_surface.py` gives definitions to `cases`, `scoping` and `scheduling`. They leave in one pull request when the check allows it (see the pass slots below).

## Moving the files

One layer per pull request, lowest first, as pure moves. Import paths and the 87 patch targets written as strings in tests change with them. No alias stays behind.

Once a layer has no cycle and its files have moved, its imports of CTEM modules go to the top of the file, in a pull request of their own, and the layer joins `settled` in `ctem_layers.toml`: the test then refuses a CTEM import inside a function. The count is not held before that, because a fix in a module still in a cycle can need one. These imports name the module, not the function: more than a thousand test patches set an attribute on the module, and a name bound at load would escape them.

Checked at each move:

- **Product rules guard.** `tests/product_rules.py` reads `ctem_*.py` by name and `services/ctem/` by folder: the files it covers are counted before and after.
- **No-workaround guard.** `tests/test_no_workarounds.py` leaves the flat modules out and checks the package. Moved code it refuses keeps its exemption: its new file is named in `no_workaround_scope.py`, one by one, never the whole folder. Run this test before each push, because only the merge queue runs it.
- **Pass slots.** `ctem_pass_release.py` hashes the name and the source of three passes' modules. A change to either gives the pass its slot back once after the deployment, and the attack surface pass spends provider credits. So the modules of one pass change in as few releases as possible, and `PASS_MODULES` gains each new file that takes logic of a pass.
- **Migrations.** Four Alembic migrations import CTEM modules; their imports follow.
- **Logger names** follow the module (`getLogger(__name__)`). Nothing in this repository filters on them; saved log queries and alerts outside it are checked before the first move.

## Limits

- 199 CTEM modules are also in an import cycle of 1,983 modules across `app/`, imports under `TYPE_CHECKING` included. 35 modules outside CTEM both import it and are imported by it, `work_item` and `platform_events` among them. This work ends the cycles between CTEM modules. A CTEM import of code outside CTEM may stay deferred because of that wider cycle; a CTEM import of another CTEM module may not.
- `ctem_cases_refresh.py` imports `recompute_slot` from the API layer. It moves to a service when `cases` is cut.
- No repair is removed here. Which ones are still needed depends on the oldest version an upgrade may start from, which is not decided.
