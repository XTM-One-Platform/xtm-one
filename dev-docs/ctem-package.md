# The CTEM package

Issue #7232. The neutral CTEM code moves from flat `backend/app/services/ctem_*.py` modules into `services/ctem/<layer>/`, with imports going one way. No behaviour changes.

`backend/tests/test_ctem_layers.py` checks it. The order and the layer of every module are in `backend/tests/data/ctem_layers.toml`; the imports still going the wrong way are in `ctem_upward_imports.txt` beside it.

## What was measured

Static read of `main` at `4c321c63`, 29 December 2026: 208 flat modules and 13 already in the package.

| Figure | Value |
|---|---|
| Lines in the flat modules | 145,551 |
| Modules in the largest import cycle | 142 |
| Import statements between CTEM modules, inside a function | 1,953 of 2,304 |
| Pairs of modules where a lower layer imports a higher one | 188 |
| Private names used by another module | 101 |

The same read by definition (function, class, constant) gives the reason: **no definition of one module is in a cycle with a definition of another.** The only recursion is inside five modules. The import cycle comes from where the definitions sit, so moving definitions removes it. No event, registry or callback is needed to cut it.

With the layers below, 843 of 9,053 definitions sit in the wrong layer: 10,367 lines, 8.5% of the code. Moving them leaves no import going up.

This read follows names. It does not see a module loaded from a string, or a function passed as a value.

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
| `reporting` | case views, lists, metrics |
| `ticketing` | tickets and their targets |
| `validation` | scenarios, retests, control measurement |
| `scheduling` | the passes, their slots, purge and resync |
| `repairs` | one-time repairs and backfills; only the upgrade entry point, the API and migrations call them |

The order differs from the first sketch (cases below signals, risks and validation) because the code does: opening a case reads the signal, the accepted risks and the scope verdict. The sketch's order would move 15,607 lines.

A module goes to `services/ctem/<layer>/<its name without ctem_>.py`. Two exceptions: `ctem_scanner_findings` becomes `sources/scanner_findings_sync.py`, since `sources/scanner_findings.py` exists, and `ctem/validation/contract.py` goes to `core`.

## Seams to cut

Each row is one pull request, or a few when it is too large to review. New files go straight into the package. The figures are a simulation, in this order; another order can make the cycle grow for a time, because splitting a module adds one.

| Definitions moved into | Definitions | Lines | Cycle after | Upward pairs after |
|---|---|---|---|---|
| `assets` | 140 | 1,316 | 137 | 152 |
| `signals` | 69 | 602 | 134 | 138 |
| `cases` | 319 | 4,369 | 111 | 75 |
| `scheduling` | 3 | 85 | 85 | 72 |
| `reporting` | 25 | 300 | 77 | 70 |
| `scoping` | 230 | 2,875 | 63 | 47 |
| `risks` | 39 | 243 | 30 | 8 |
| `decisions`, `surface`, `sources`, `validation` | 18 | 577 | 30 | 0 |

- **Small shared pieces first.** `SYSTEM_ACTOR`, `as_utc`, `PendingEvents`, `case_data`, `locked_case`, `_event` and `_transition` depend on almost nothing. They go to `core` or the lowest layer that can hold them, under public names.
- **A low module that starts high work goes up.** `record_signal`, the inbox drain and `evaluate_after_record` run the scope gate and open cases, so they belong to `cases`; `signals` keeps the signal itself.
- **`ctem_case_loop.py`** gives 120 definitions to `scoping` (which fix, product or device a signal is about), 33 to other layers, and keeps 341. Those split by responsibility: opening and joining, recording on a case, merging and folding, closing and reopening, repairs of its own data. Its `sweep` goes to `surface`, the first layer that sees all it runs.
- **The last 30 modules of the cycle are inside `cases`**, with smaller cycles inside other layers. They are cut the same way before those files move.

## Moving the files

One layer per pull request, lowest first, as pure moves. Import paths and the 87 patch targets written as strings in tests change with them. No alias stays behind.

Checked at each move:

- **Product rules guard.** `tests/product_rules.py` reads `ctem_*.py` by name and `services/ctem/` by folder: the files it covers are counted before and after.
- **Pass slots.** `ctem_pass_release.py` hashes the name and the source of three passes' modules. A change to either gives the pass its slot back once after the deployment, and the attack surface pass spends provider credits. So the modules of one pass change in as few releases as possible.
- **Migrations.** Four Alembic migrations import CTEM modules; their imports follow.
- **Logger names** follow the module (`getLogger(__name__)`). Nothing in this repository filters on them; saved log queries and alerts outside it are checked before the first move.

## Limits

- 198 CTEM modules are also in an import cycle of 1,651 modules across `app/`. 35 modules outside CTEM both import it and are imported by it, `work_item` and `platform_events` among them. This work ends the cycles between CTEM modules; an import deferred because of code outside CTEM stays.
- `ctem_cases_refresh.py` imports `recompute_slot` from the API layer. It moves to a service when `cases` is cut.
- No repair is removed here. Which ones are still needed depends on the oldest version an upgrade may start from, which is not decided.
