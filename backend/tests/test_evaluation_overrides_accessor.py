"""An evaluated turn reads what a run changes in the agent through one accessor (#4613).

``evaluation_overrides`` reaches a turn from a run's version snapshot, its placebo
arm or a Platform Health sandbox run. Every read goes through
``EvaluationOverrides`` (``app/services/evaluation/overrides.py``), empty outside
evaluation mode, so a key a variant sets can never reach chat or an assignment
(``dev-docs/evaluation-variants.md``, D11).
"""

from __future__ import annotations

import ast
import uuid
from collections.abc import Iterable
from types import SimpleNamespace

import pytest

from app.models.agent_config_version import TRACKED_AGENT_CONFIG_FIELDS
from app.services.evaluation.overrides import (
    EMPTY_OVERRIDES,
    OVERRIDE_KEYS,
    EvaluationOverrides,
    configured_turn_max_iterations,
)
from app.services.fleet_runs import NO_FLEET, FleetRunDefaults
from tests.app_sources import APP_DIR, modules, tree

ACCESSOR_MODULE = "services/evaluation/overrides.py"
RAW_NAME = "evaluation_overrides"
_SKILL_ID = str(uuid.uuid4())
READ_METHODS = frozenset({"get", "keys", "items", "values", "pop", "setdefault", "copy", "__getitem__", "__contains__"})

Function = ast.FunctionDef | ast.AsyncFunctionDef


# --- The tripwire -------------------------------------------------------------


def _passes_through_accessor(node: ast.AST) -> bool:
    """A call that takes the raw mapping without reading a key from it."""
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    if isinstance(func, ast.Name):
        return func.id in {"EvaluationOverrides", "isinstance", "bool"}
    return (
        isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) and func.value.id == "EvaluationOverrides"
    )


def _names_in(node: ast.AST | None) -> set[str]:
    """The names whose mapping an expression *is*: the name itself, either branch of a
    conditional or a boolean, a copy (``dict(x)``, ``x.copy()``, ``{**x}``), a merge
    (``x | {...}``). A call that
    takes the mapping (``run_agent_chat(..., evaluation_overrides=x)``) returns something
    else, and the accessor's own argument is read through it."""
    if node is None or _passes_through_accessor(node):
        return set()
    if isinstance(node, ast.Name):
        return {node.id}
    if isinstance(node, ast.IfExp):
        return _names_in(node.body) | _names_in(node.orelse)
    if isinstance(node, ast.BoolOp):
        return set().union(*(_names_in(value) for value in node.values))
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        return _names_in(node.left) | _names_in(node.right)
    if isinstance(node, ast.NamedExpr | ast.Await):
        return _names_in(node.value)
    if isinstance(node, ast.Dict):
        return set().union(*(_names_in(v) for k, v in zip(node.keys, node.values, strict=True) if k is None))
    if isinstance(node, ast.Call):
        if isinstance(node.func, ast.Name) and node.func.id == "dict" and node.args:
            return _names_in(node.args[0])
        if isinstance(node.func, ast.Attribute) and node.func.attr == "copy":
            return _names_in(node.func.value)
    return set()


def _targets(node: ast.AST) -> Iterable[str]:
    if isinstance(node, ast.Name):
        yield node.id
    elif isinstance(node, ast.Tuple | ast.List):
        for element in node.elts:
            yield from _targets(element)


def _params(function: Function) -> list[str]:
    args = function.args
    return [a.arg for a in (*args.posonlyargs, *args.args)]


def _raw_reads(sources: Iterable[tuple[str, ast.Module]]) -> list[str]:
    """Each place a key is read from the raw overrides mapping, or from a mapping taken from it.

    The mapping is followed from every name ``evaluation_overrides``, through the
    names assigned from it, and into the parameter of every function it is passed
    to, by position or keyword, until nothing new is reached.
    """
    path_of: dict[Function, str] = {}
    by_name: dict[str, list[Function]] = {}
    tainted: dict[Function, set[str]] = {}
    for path, module in sources:
        if path == ACCESSOR_MODULE:
            continue
        module_nodes = ast.walk(module)
        names_raw = False
        module_functions: list[Function] = []
        for node in module_nodes:
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                path_of[node] = path
                by_name.setdefault(node.name, []).append(node)
                module_functions.append(node)
            elif (isinstance(node, ast.Name) and node.id == RAW_NAME) or (
                isinstance(node, ast.arg) and node.arg == RAW_NAME
            ):
                names_raw = True
        if names_raw:
            for function in module_functions:
                if any(
                    (isinstance(n, ast.Name) and n.id == RAW_NAME) or (isinstance(n, ast.arg) and n.arg == RAW_NAME)
                    for n in ast.walk(function)
                ):
                    tainted[function] = {RAW_NAME}

    # A worklist: only the functions the mapping reaches are walked, again only when it reaches more of them.
    worklist = list(tainted)
    while worklist:
        function = worklist.pop()
        names = tainted[function]
        nodes = list(ast.walk(function))
        grew = True
        while grew:
            grew = False
            for node in nodes:
                if (
                    isinstance(node, ast.Assign | ast.AnnAssign | ast.NamedExpr)
                    and node.value is not None
                    and _names_in(node.value) & names
                ):
                    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                    for target in targets:
                        for name in _targets(target):
                            if name not in names:
                                names.add(name)
                                grew = True
        for node in nodes:
            if not isinstance(node, ast.Call) or _passes_through_accessor(node):
                continue
            callee = node.func.id if isinstance(node.func, ast.Name) else getattr(node.func, "attr", None)
            for target_function in by_name.get(callee or "", ()):
                params = _params(target_function)
                offset = 1 if isinstance(node.func, ast.Attribute) and params[:1] in (["self"], ["cls"]) else 0
                reached = [
                    params[offset + i]
                    for i, arg in enumerate(node.args)
                    if offset + i < len(params) and _names_in(arg) & names
                ]
                reached += [kw.arg for kw in node.keywords if kw.arg in params and _names_in(kw.value) & names]
                new = set(reached) - tainted.setdefault(target_function, set())
                if new:
                    tainted[target_function] |= new
                    worklist.append(target_function)

    def is_raw(node: ast.AST, names: set[str]) -> bool:
        return isinstance(node, ast.Name) and node.id in names

    findings: set[str] = set()
    for function, names in tainted.items():
        path = path_of[function]
        for node in ast.walk(function):
            read = (
                (isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Load) and is_raw(node.value, names))
                or (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr in READ_METHODS
                    and is_raw(node.func.value, names)
                )
                or (
                    isinstance(node, ast.Compare)
                    and any(isinstance(op, ast.In | ast.NotIn) for op in node.ops)
                    and any(is_raw(c, names) for c in node.comparators)
                )
                or (isinstance(node, ast.For | ast.comprehension) and is_raw(node.iter, names))
                or (
                    isinstance(node, ast.Call)
                    and any(kw.arg is None and is_raw(kw.value, names) for kw in node.keywords)
                )
            )
            if read:
                line = node.iter.lineno if isinstance(node, ast.comprehension) else node.lineno  # type: ignore[attr-defined]
                findings.add(f"{path}:{line} in {function.name}()")
    return sorted(findings)


def test_no_module_reads_an_override_but_through_the_accessor():
    """A key read from the raw mapping skips the evaluation-mode guard: it would reach chat."""
    assert _raw_reads(modules(APP_DIR)) == []


def _parsed(source: str) -> list[tuple[str, ast.Module]]:
    return [("services/example.py", ast.parse(source))]


@pytest.mark.parametrize(
    "source",
    [
        "def turn(evaluation_overrides):\n    return evaluation_overrides.get('persona')\n",
        "def turn(evaluation_overrides):\n    return 'persona' in evaluation_overrides\n",
        "def turn(evaluation_overrides):\n    return evaluation_overrides['persona']\n",
        "def turn(evaluation_overrides, on):\n"
        "    alias = evaluation_overrides if on else {}\n"
        "    return alias.get('persona')\n",
        "def build(db, overrides):\n    return overrides.get('persona')\n\n"
        "def engine(db, evaluation_overrides):\n    return build(db, evaluation_overrides)\n",
        "class Builder:\n    def build(self, mapping):\n        return mapping['persona']\n\n"
        "def engine(builder, evaluation_overrides):\n    return builder.build(mapping=evaluation_overrides)\n",
        "def turn(evaluation_overrides):\n    merged = evaluation_overrides | {'temperature': 0.2}\n"
        "    return merged.get('persona')\n",
    ],
    ids=["get", "in", "subscript", "alias", "positional-callee", "keyword-method", "merge"],
)
def test_the_tripwire_follows_the_mapping(source):
    assert len(_raw_reads(_parsed(source))) == 1


@pytest.mark.parametrize(
    "source",
    [
        "def turn(evaluation_overrides, on):\n"
        "    overrides = EvaluationOverrides.of(evaluation_overrides, evaluation_mode=on)\n"
        "    return overrides.get('persona')\n",
        "def turn(evaluation_overrides):\n    return isinstance(evaluation_overrides, dict)\n",
        "def engine(evaluation_overrides, more):\n    evaluation_overrides.update(more)\n    evaluation_overrides['persona'] = ''\n",
    ],
    ids=["accessor", "isinstance", "writes"],
)
def test_the_tripwire_lets_the_accessor_and_writes_through(source):
    assert _raw_reads(_parsed(source)) == []


def _is_accessor_of(node: ast.AST | None) -> bool:
    """``EvaluationOverrides.of(...)``."""
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "of"
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "EvaluationOverrides"
    )


def _accessor_names(function: Function) -> set[str]:
    """The names that hold an accessor in a function: a parameter typed
    ``EvaluationOverrides``, or a name assigned from ``EvaluationOverrides.of(...)``."""
    arguments = function.args
    names = {
        arg.arg
        for arg in (*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs)
        if isinstance(arg.annotation, ast.Name) and arg.annotation.id == "EvaluationOverrides"
    }
    for node in ast.walk(function):
        if isinstance(node, ast.Assign) and _is_accessor_of(node.value):
            names |= {target.id for target in node.targets if isinstance(target, ast.Name)}
        elif isinstance(node, ast.AnnAssign) and _is_accessor_of(node.value) and isinstance(node.target, ast.Name):
            names.add(node.target.id)
    return names


def _accessor_keys_read(sources: Iterable[tuple[str, ast.Module]]) -> set[str]:
    """The keys read with ``.get("key")`` / ``.has("key")`` on an accessor, never on a
    plain mapping that happens to share its name."""
    keys: set[str] = set()
    for _path, module in sources:
        for function in ast.walk(module):
            if not isinstance(function, Function):
                continue
            names = _accessor_names(function)
            for node in ast.walk(function):
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr in {"get", "has"}
                    and (
                        _is_accessor_of(node.func.value)
                        or (isinstance(node.func.value, ast.Name) and node.func.value.id in names)
                    )
                    and node.args
                    and isinstance(node.args[0], ast.Constant)
                    and isinstance(node.args[0].value, str)
                ):
                    keys.add(node.args[0].value)
    return keys


@pytest.mark.parametrize(
    ("source", "read"),
    [
        (
            "def turn(raw):\n    overrides = EvaluationOverrides.of(raw, evaluation_mode=True)\n"
            "    return overrides.get('persona')\n",
            {"persona"},
        ),
        ("def turn(raw):\n    return EvaluationOverrides.of(raw, evaluation_mode=True).has('persona')\n", {"persona"}),
        ("def cap(overrides: EvaluationOverrides):\n    return overrides.has('max_iterations')\n", {"max_iterations"}),
        ("def turn(run_overrides):\n    return run_overrides.get('persona')\n", set()),
        ("def turn(overrides: dict):\n    return overrides.get('persona')\n", set()),
    ],
    ids=["assigned", "inline", "typed-parameter", "plain-dict", "dict-parameter"],
)
def test_only_an_accessor_counts_as_reading_a_key(source, read):
    assert _accessor_keys_read(_parsed(source)) == read


def test_every_override_key_is_read_through_the_accessor():
    """A key in the catalog that nothing reads would let a run set a value the turn ignores."""
    assert OVERRIDE_KEYS - _accessor_keys_read(modules(APP_DIR)) == set()


# --- The producers write only catalog keys ------------------------------------------


def test_every_tracked_config_field_is_an_override_key():
    assert set(TRACKED_AGENT_CONFIG_FIELDS) <= OVERRIDE_KEYS


def test_the_snapshot_overrides_write_only_catalog_keys():
    module = tree(APP_DIR / "services/evaluation_engine.py")
    resolver = next(
        node
        for node in ast.walk(module)
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "resolve_run_snapshot_overrides"
    )
    written = {
        node.slice.value
        for node in ast.walk(resolver)
        if isinstance(node, ast.Subscript)
        and isinstance(node.ctx, ast.Store)
        and isinstance(node.slice, ast.Constant)
        and isinstance(node.slice.value, str)
    }
    assert written and written <= OVERRIDE_KEYS


@pytest.mark.parametrize(
    ("arm", "target"),
    [
        (arm, target)
        for arm in ("placebo", "no_target")
        for target in (
            {"kind": "persona"},
            {"kind": "prompts"},
            {"kind": "skills"},
            {"kind": "skill", "skill_id": _SKILL_ID},
        )
    ],
    ids=lambda value: value if isinstance(value, str) else value["kind"],
)
def test_a_control_arm_writes_only_catalog_keys(arm, target):
    from app.services.evaluation.placebo_runs import control_arm_overrides

    element = {"ref_id": _SKILL_ID, "name": "n", "description": "d", "content": "c"}
    run = SimpleNamespace(arm=arm, placebo_target=target)
    agent = SimpleNamespace(skill_ids=[_SKILL_ID])
    overrides = control_arm_overrides(run, agent, {"elements": [element]})  # type: ignore[arg-type]
    assert overrides and set(overrides) <= OVERRIDE_KEYS


# --- The accessor ------------------------------------------------------------------


def test_outside_evaluation_mode_nothing_is_read():
    overrides = EvaluationOverrides.of({"persona": "x", "temperature": 0.1}, evaluation_mode=False)
    assert overrides is EMPTY_OVERRIDES
    assert not overrides.has("persona")
    assert overrides.get("temperature") is None


def test_a_key_set_to_none_is_told_from_a_key_not_set():
    overrides = EvaluationOverrides.of({"guardrails": None}, evaluation_mode=True)
    assert overrides.has("guardrails") and overrides.get("guardrails") is None
    assert not overrides.has("temperature")


def test_a_key_outside_the_catalog_is_a_programming_error():
    with pytest.raises(KeyError):
        EMPTY_OVERRIDES.get("tempreature")


def test_a_stored_key_outside_the_catalog_is_ignored():
    overrides = EvaluationOverrides.of({"retired_field": 1, "temperature": 0.2}, evaluation_mode=True)
    assert repr(overrides) == "EvaluationOverrides(['temperature'])"


# --- The iteration cap --------------------------------------------------------------


_FLEET = FleetRunDefaults(fleet_id=uuid.uuid4(), max_iterations=30)


@pytest.mark.parametrize(
    ("own", "fleet", "overrides", "expected"),
    [
        (12, _FLEET, {}, 12),
        (None, _FLEET, {}, 30),
        (None, NO_FLEET, {}, 10),
        (12, _FLEET, {"max_iterations": 4}, 4),
        # Unset when the run was created: the agent had no cap of its own.
        (12, _FLEET, {"max_iterations": None}, 30),
        (12, NO_FLEET, {"max_iterations": None}, 10),
        # ``True`` is an ``int`` to Python, not a cap.
        (12, _FLEET, {"max_iterations": True}, 30),
    ],
    ids=["own", "fleet", "platform", "replayed", "replayed-unset-fleet", "replayed-unset-platform", "replayed-true"],
)
def test_the_cap_is_the_agents_else_its_fleets_else_the_platforms(own, fleet, overrides, expected):
    resolved = configured_turn_max_iterations(own, fleet, 10, EvaluationOverrides.of(overrides, evaluation_mode=True))
    assert resolved == expected
