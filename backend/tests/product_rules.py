# SPDX-License-Identifier: Apache-2.0

"""Finds product rules in a module: logic keyed on the name of a product, a system, a framework or a vendor.

Read by ``test_no_product_rules_ctem.py`` (architecture invariant 18). The names
are read from data the repository holds, never from a list kept for the guard
(:func:`vocabulary`); the places are the ones that decide (:func:`findings`).
"""

from __future__ import annotations

import ast
import functools
import re
from collections import Counter
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any, NamedTuple

from tests import app_sources

TESTS = Path(__file__).resolve().parent
#: The guard's own samples are not evidence that a product exists.
OWN_FILES = frozenset({"test_no_product_rules_ctem.py"})

_CPE = re.compile(r"cpe:(?:2\.3:|/)[aoh]:((?:\\.|[^:\s\"'`])+):((?:\\.|[^:\s\"'`])+)", re.IGNORECASE)
#: The distribution a system package is built for: ``pkg:deb/debian/openssl``.
_PURL = re.compile(r"pkg:(?:deb|rpm|apk)/([\w.-]+)/")
_NOT_ALNUM = re.compile(r"[^a-z0-9]+")
_VERSION_WORD = re.compile(r"v?\d[\w]*")
_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")


#: The CTEM modules of a provider package: they may name their own source, and nothing else.
_PROVIDER_MODULE = re.compile(
    r"integrations/providers/(\w+)/(?:signals|findings|crypto|surface|code_findings|control_members|retest"
    r"|deliveries|issue_details|repo_names|dependabot_\w+)\.py"
)


def is_guarded(module: str) -> bool:
    """Whether the guard reads *module*, a path relative to ``app/``."""
    if module.startswith("services/ctem/") or _PROVIDER_MODULE.fullmatch(module):
        return True
    return Path(module).name.startswith(("ctem_", "exposure_"))


def own_names(module: str) -> frozenset[str]:
    """The names of the provider whose package holds *module*: its key and its catalog name; none elsewhere."""
    from app.api.v1.integration_catalog import PROVIDER_CATALOG

    found = _PROVIDER_MODULE.fullmatch(module)
    if found is None:
        return frozenset()
    catalog: dict[str, Any] = dict(PROVIDER_CATALOG)
    provider = found[1]
    return frozenset(" ".join(words(text)) for text in (provider, str(catalog[provider]["name"])))


def words(text: str) -> tuple[str, ...]:
    """*text* as names compare: lower case, any separator a space (``mac_os``, ``.NET Framework``)."""
    return tuple(_NOT_ALNUM.sub(" ", text.lower()).split())


def _name(text: str) -> tuple[str, ...]:
    """The words of a product name without the version, release or edition that follows it."""
    found = words(text.replace("\\", ""))
    for index, word in enumerate(found):
        if index and _VERSION_WORD.fullmatch(word):
            return found[:index]
    return found


def _software_rows(module: ast.Module) -> Iterator[str]:
    """The vendor and the product of each fixture row that gives both, as a dict or as keyword arguments."""
    for node in ast.walk(module):
        pairs: list[tuple[object, ast.AST]] = []
        if isinstance(node, ast.Dict):
            pairs = [(k.value, v) for k, v in zip(node.keys, node.values, strict=True) if isinstance(k, ast.Constant)]
        elif isinstance(node, ast.Call):
            pairs = [(k.arg, k.value) for k in node.keywords]
        row = {k: v.value for k, v in pairs if isinstance(v, ast.Constant) and isinstance(v.value, str) and v.value}
        product = row.get("product") or row.get("name")
        if product and row.get("vendor"):
            yield from (row["vendor"], product)


@functools.cache
def _ordinary_words() -> frozenset[str]:
    """Words the code itself uses to name its variables, arguments and attributes, outside the guarded modules."""
    found: set[str] = set()
    for path, module in app_sources.modules():
        if is_guarded(path):
            continue
        for node in app_sources.walk(module):
            if isinstance(node, ast.Name):
                found.add(node.id)
            elif isinstance(node, ast.arg):
                found.add(node.arg)
            elif isinstance(node, ast.Attribute):
                found.add(node.attr)
    return frozenset(word.lower() for word in found)


@functools.cache
def vocabulary() -> dict[tuple[str, ...], str]:
    """Each known name (its words) -> ``system``, ``provider``, ``product``, or ``ordinary`` when code uses the word too.

    Read from the inventory's operating systems, the integration catalog, the package
    ecosystems, the security products an inventory recognises, and the CPEs, package
    URLs and software rows of the test fixtures. An ordinary word (``edge``) is not
    reported alone, its full name (``microsoft edge``) is.
    """
    from app.api.v1.integration_catalog import PROVIDER_CATALOG
    from app.services.ctem.assets.product_identity import ECOSYSTEM_TARGETS
    from app.services.flow_import_n8n_apps import CTEM_CANDIDATES
    from app.services.inventory import security_products, systems
    from app.services.inventory.connectors import microsoft

    # ``mac`` and ``win`` name a system after ``for`` alone: elsewhere they are a MAC address or a win.
    named = {words(n) for s in systems.SYSTEMS for n in (*systems.every_name(s.family), *s.publishers)}
    named -= {("mac",), ("win",)}
    named |= {words(name) for name, _family in microsoft._OS_FAMILY}
    catalog: dict[str, Any] = dict(PROVIDER_CATALOG)
    providers = {words(text) for slug, entry in catalog.items() for text in (slug, str(entry.get("name")))}
    products = {words(text) for product in security_products.SECURITY_PRODUCTS for text in product}
    products |= {words(name) for name, _use in CTEM_CANDIDATES.values()}
    products |= {words(name) for names in ECOSYSTEM_TARGETS.values() for name in names}
    for path in sorted(TESTS.glob("test_*.py")):
        if path.name in OWN_FILES:
            continue
        text = path.read_text(encoding="utf-8")
        for vendor, product in _CPE.findall(text):
            products |= {_name(vendor), _name(product)}
        products |= {words(publisher) for publisher in _PURL.findall(text)}
        if "vendor" in text:
            products |= {_name(value) for value in _software_rows(ast.parse(text))}
    ordinary = _ordinary_words()
    known = {
        name: "product" if len(name) > 1 or (name and name[0] not in ordinary) else "ordinary" for name in products
    }
    known |= {name: "provider" for name in providers}
    known |= {name: "system" for name in named}
    return {name: kind for name, kind in known.items() if sum(map(len, name)) >= 3 and len(name) <= 5}


def kind_of(name: str) -> str:
    """What :func:`vocabulary` says of *name*, its words joined by a space."""
    return vocabulary()[tuple(name.split())]


@functools.cache
def _by_first_word() -> dict[str, tuple[tuple[str, ...], ...]]:
    found: dict[str, list[tuple[str, ...]]] = {}
    for name in vocabulary():
        found.setdefault(name[0], []).append(name)
    return {first: tuple(sorted(names, key=len, reverse=True)) for first, names in found.items()}


def names_in(text: str) -> list[str]:
    """The known names *text* holds as whole words, the longest first where two overlap."""
    read, found, index = words(text), [], 0
    known = _by_first_word()
    while index < len(read):
        for name in known.get(read[index], ()):
            if read[index : index + len(name)] == name:
                found.append(" ".join(name))
                index += len(name)
                break
        else:
            index += 1
    return found


_OPTIONAL_GAP = re.compile(r"(?:\[[ _.\\\-s]+\]|\\s| |_|-)[?*]")
_ESCAPE = re.compile(r"\\[bBsSwWdDAZ]")


def names_in_pattern(pattern: str) -> list[str]:
    """:func:`names_in` for a regular expression: ``red ?hat`` holds ``redhat`` and ``red hat``."""
    found: Counter[str] = Counter()
    for gap in ("", " "):
        found |= Counter(names_in(_ESCAPE.sub(" ", _OPTIONAL_GAP.sub(gap, pattern)).replace("\\.", ".")))
    return sorted(found.elements())


_TEXT_TESTS = frozenset(
    [
        "startswith",
        "endswith",
        "removeprefix",
        "removesuffix",
        "find",
        "index",
        "count",
        "partition",
        "rpartition",
        "split",
        "replace",
        "like",
        "ilike",
        "contains",
        "add",
        "get",
        "pop",
    ]
)


#: A longer string is a sentence, not a value a rule compares.
_PROSE = 80


def _is_regex(call: ast.Call) -> bool:
    return isinstance(call.func, ast.Attribute) and isinstance(call.func.value, ast.Name) and call.func.value.id == "re"


class Finding(NamedTuple):
    name: str
    form: str
    #: The module-level constant, function or class that holds it.
    holder: str
    line: int


def _holders(statement: ast.stmt) -> list[str]:
    if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return [statement.name]
    targets = [*getattr(statement, "targets", ()), getattr(statement, "target", None)]
    return [target.id for target in targets if isinstance(target, ast.Name)]


def findings(module: ast.Module) -> list[Finding]:
    """Every product rule of *module*: a name in a table, a regular expression or a test, or in a definition's own name."""
    return [found for statement in module.body for found in _findings_in(statement)]


def _findings_in(statement: ast.stmt) -> list[Finding]:
    found: dict[tuple[int, int], Finding] = {}
    holders = _holders(statement)
    holder = holders[0] if holders else ""

    def report(node: ast.AST, form: str, names: Iterable[str]) -> None:
        for position, name in enumerate(names):
            found.setdefault((id(node), position), Finding(name, form, holder, getattr(node, "lineno", 0)))

    def strings(node: ast.AST, form: str) -> None:
        for sub in ast.walk(node):
            if isinstance(sub, ast.Constant) and isinstance(sub.value, str) and len(sub.value) <= _PROSE:
                report(sub, form, names_in(sub.value))

    nodes = list(ast.walk(statement))
    for node in nodes:  # first: a pattern inside a table is read as a pattern
        if isinstance(node, ast.Call) and _is_regex(node) and node.args:
            for sub in ast.walk(node.args[0]):
                if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
                    report(sub, "regex", names_in_pattern(sub.value))
    if isinstance(statement, (ast.Assign, ast.AnnAssign)):
        for name in holders:
            report(statement, "constant", names_in(name))
        if statement.value is not None:
            strings(statement.value, "table")
    for node in nodes:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            report(node, "definition", names_in(_CAMEL.sub(" ", node.name)))
        elif isinstance(node, ast.Compare):
            for side in (node.left, *node.comparators):
                if isinstance(side, (ast.Constant, ast.Tuple, ast.List, ast.Set, ast.Dict)):
                    strings(side, "comparison")
        elif isinstance(node, ast.MatchValue):
            strings(node.value, "comparison")
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in _TEXT_TESTS:
            for argument in node.args:
                if isinstance(argument, (ast.Constant, ast.Tuple, ast.JoinedStr)):
                    strings(argument, "text test")
        elif isinstance(node, (ast.Tuple, ast.List, ast.Set, ast.Dict)):
            for element in node.keys if isinstance(node, ast.Dict) else node.elts:
                if isinstance(element, ast.Constant):
                    strings(element, "table")
    return sorted(found.values(), key=lambda entry: (entry.line, entry.name))
