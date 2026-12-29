# The CTEM package

Issue #7232. The neutral CTEM code is in `backend/app/services/ctem/<layer>/`, with imports going one way. No `services/ctem_*.py` module is left, and no alias of one.

`backend/tests/test_ctem_layers.py` checks it, with no exception list: every module is in a layer, no import goes to a higher layer, no module is in an import cycle, and a CTEM module imports another one at the top of the file. `backend/tests/data/ctem_layers.toml` holds the order of the layers.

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

Cases are above signals, risks and scoping because the code reads that way: opening a case reads the signal, the accepted risks and the scope verdict.

No other layer imports `repairs`. Outside CTEM, the test holds the list of the modules that do.

## Where new code goes

- **A new module** goes to the lowest layer that holds everything it reads. Code that knows a vendor goes to `integrations/providers/<provider>/`.
- **A lower layer needs a definition of a higher one**: move that definition down when it reads nothing higher, or the caller up. No event, registry or callback was needed to cut the cycle: no definition of one module was in a cycle with a definition of another, only where they sat was wrong.
- **Import the module, not the function** (`from app.services.ctem.cases import case_merge`): more than a thousand test patches set an attribute on the module, and a name bound at load would escape them.
- **Two agent constants** are read inside the functions that use them (`cases/case_routing.py`, `decisions/execution_failure_cases.py`), because `app.agents` loads the CTEM tools, which load this package.

## What a file name still decides

- **Pass slots.** `scheduling/pass_release.py` hashes the name and the source of three passes' modules. A change to either gives the pass its slot back once after the deployment, and the attack surface pass spends provider credits. `PASS_MODULES` gains each new file that takes logic of a pass.
- **No-workaround guard.** `tests/test_no_workarounds.py` checks the package. A module moved from the flat files that it refuses is named in `no_workaround_scope.py`, one by one, never the whole folder.
- **Provider imports.** `tests/data/ctem_provider_imports.txt` lists the provider imports the package still has. It only shrinks.
- **Logger names** follow the module (`getLogger(__name__)`), so they changed with the move: a saved log query on `app.services.ctem_` reads `app.services.ctem.` now.

## Upgrade repairs

The 39 one-time repairs that release 1.261228.1 already runs, with the same version, are removed; an older installation upgrades to it first (`UPGRADING.md`). `signal_routes_upgrade` stays: it also writes the first signal sources and routes of a new organization. The other modules of `repairs/` are called by an administrator, the signals API or a migration.

## Limit

CTEM modules are also in a wider import cycle across `app/` (`work_item` and `platform_events` among others), so a CTEM import of code outside CTEM may stay inside a function. A CTEM import of another CTEM module may not.
