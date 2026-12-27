"""The generic layers carry no workaround (architecture invariant 18).

XTM One is a generic platform: the agent loop, the tool base classes, the
memory, the chat and assignment orchestration and the prompt assembly work the
same for every integration, every language and every model. A fix shaped like
the incident that revealed it - a vendor's name, a tool's name, a list of the
words a model or a user happened to write - does not belong there; the owner
declares what it needs (the integration catalog, the provider adapter, the
``ToolDefinition``), the model answers in a structure, or the platform uses a
fact it holds.

The checks, on the parsed source of EVERY module of ``app/``, a new one
included, except those ``no_workaround_scope.py`` declares an adapter, a catalog
or seeded data with the reason:

* no import of an integration provider or of a vendor's channel adapter
  (relative imports resolved), and no string literal naming an integration
  provider (its catalog slug or display name, or a name built on the slug such
  as ``download_notion_file``) or a vendor channel. In the core layers
  (``CORE_LAYERS``) the name inside a sentence is refused too;
* no module-level collection or regular expression of natural-language
  PHRASES (two or more multi-word entries such as ``"please continue"`` or
  ``would you like``): a phrase list reading what a model or a person wrote is
  a prompt in another form, bound to one language and never complete;
* no WORD list: a module-level collection named for words (``..._WORDS``,
  ``..._VERBS``, ``..._TOKENS``, ...) or a case-insensitive regex of plain
  words, the same thing one word at a time.

What already breaks a rule is in ``data/no_workaround_baseline.json``, per
module, with the family it belongs to and what replaces it: the open part
(#6761). It only shrinks - an entry that no longer matches fails the build until
it is removed - and a new entry is never the fix.
"""

from __future__ import annotations

import ast
import functools
import json
import re
from collections import Counter
from fnmatch import fnmatchcase
from pathlib import Path

from tests import app_sources
from tests.no_workaround_scope import (
    CORE_LAYERS,
    DECLARED,
    KEPT,
    NOT_A_VENDOR,
    NOT_WORKAROUNDS,
    REGISTRATION_POINTS,
    declared_reason,
    is_core,
    not_open,
)

APP = app_sources.APP_DIR

#: Every module of ``app/`` no declaration leaves out.
CHECKED_MODULES: tuple[str, ...] = tuple(
    relative for path in app_sources.python_files() if declared_reason(relative := app_sources.relative(path)) is None
)

#: The open part: ``families`` (what the workaround is and what replaces it) and
#: ``modules`` (its family, and what it still holds of each kind).
BASELINE_PATH = Path(__file__).parent / "data" / "no_workaround_baseline.json"
BASELINE = json.loads(BASELINE_PATH.read_text(encoding="utf-8"))
OPEN: dict[str, dict] = BASELINE["modules"]

#: Vendor channel adapters (the generic ones, ``channels.base`` and
#: ``channels.router``, are the interface a generic layer goes through; the
#: web widget is the platform's own channel).
VENDOR_CHANNEL_MODULES = frozenset({"slack", "teams", "discord", "telegram", "whatsapp", "google_chat"})

#: The channel layer's generic interface; every other module of ``app/channels``
#: is a vendor's adapter (its submodules included, such as ``teams_graph_worker``).
GENERIC_CHANNEL_MODULES = frozenset({"__init__", "base", "notify_channel", "profile", "router", "types"})
VENDOR_CHANNEL_ADAPTERS = frozenset(path.stem for path in (APP / "channels").glob("*.py")) - GENERIC_CHANNEL_MODULES

#: Packages of adapters (``core/adapter_package.py``): a generic module reads one through the
#: package's own interface, never by importing a vendor's module from it.
ADAPTER_PACKAGES = (
    "app.channels.notify_channels",
    "app.channels.profiles",
    "app.integrations.connection_adapters",
    "app.integrations.poll_adapters",
    "app.integrations.tool_build_adapters",
    "app.integrations.webhook_adapters",
    "app.services.sign_in_directories",
)

#: Provider slugs too short or too common to tell from an ordinary literal
#: ("flow" is also the platform's own Flows); their catalog display names are
#: still matched.
COMMON_WORD_PROVIDERS = frozenset({"x", "flow"})


@functools.cache
def _catalog_names() -> tuple[dict[str, str], frozenset[str]]:
    from app.api.v1.integration_catalog import PROVIDER_CATALOG

    exact: dict[str, str] = {}
    slugs: set[str] = set()
    for slug, entry in PROVIDER_CATALOG.items():
        name = str(entry.get("name") or "").strip().lower()
        if name:
            exact[name] = slug
        if slug in COMMON_WORD_PROVIDERS:
            continue
        exact[slug.lower()] = slug
        if len(slug) >= 4:
            slugs.add(slug.lower())
    return exact, frozenset(slugs | VENDOR_CHANNEL_MODULES)


def _docstrings(module: ast.Module) -> set[int]:
    found: set[int] = set()
    for node in app_sources.walk(module):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            body = node.body
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                found.add(id(body[0].value))
    return found


_TOKEN_SPLIT = re.compile(r"[_\-.:/ ]+")


@functools.cache
def _checked(relative: str) -> ast.Module:
    """The module without its registration points and the imports only they use."""
    module = app_sources.tree(APP / relative)
    names = REGISTRATION_POINTS.get(relative)
    return _without(module, names) if names else module


def _defined(statement: ast.stmt) -> str | None:
    """The name a module-level statement defines, or the function a bare call calls."""
    if isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Call):
        return ast.unparse(statement.value.func)
    if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return statement.name
    if isinstance(statement, ast.Assign) and len(statement.targets) == 1:
        target: ast.expr = statement.targets[0]
    elif isinstance(statement, ast.AnnAssign):
        target = statement.target
    else:
        return None
    return target.id if isinstance(target, ast.Name) else None


def _without(module: ast.Module, names: frozenset[str]) -> ast.Module:
    kept = [statement for statement in module.body if _defined(statement) not in names]
    used = {node.id for statement in kept for node in ast.walk(statement) if isinstance(node, ast.Name)}
    body = [
        statement
        for statement in kept
        if not isinstance(statement, ast.ImportFrom)
        or any((alias.asname or alias.name) in used for alias in statement.names)
    ]
    return ast.Module(body=body, type_ignores=[])


@functools.cache
def _vendor_literals(relative: str) -> Counter[str]:
    found = _vendor_literals_in(_checked(relative), prose=is_core(relative))
    for literal in NOT_A_VENDOR.get(relative, frozenset()):
        found.pop(literal, None)
    return found


def _vendor_imports(relative: str) -> set[str]:
    return _vendor_imports_in(_checked(relative), package=_package_of(relative))


def _phrase_lists(relative: str) -> set[str]:
    return _phrase_lists_in(_checked(relative)) - not_open(relative)


def _word_lists(relative: str) -> set[str]:
    return _word_lists_in(_checked(relative)) - _phrase_lists(relative) - not_open(relative)


def _package_of(relative: str) -> str:
    return ".".join(["app", *relative.split("/")[:-1]])


@functools.cache
def _vendor_in_prose() -> re.Pattern[str]:
    exact, tokens = _catalog_names()
    names = sorted({name for name in exact if len(name) >= 4} | tokens, key=len, reverse=True)
    return re.compile(r"(?<![\w.-])(" + "|".join(map(re.escape, names)) + r")(?![\w-])", re.IGNORECASE)


def _vendor_literals_in(module: ast.Module, *, prose: bool = True) -> Counter[str]:
    """Literals naming a vendor (with *prose*, the vendor names a sentence holds too), counted by occurrence."""
    docstrings = _docstrings(module)
    exact, tokens = _catalog_names()
    in_prose = _vendor_in_prose()
    found: Counter[str] = Counter()
    for node in app_sources.walk(module):
        if not isinstance(node, ast.Constant) or not isinstance(node.value, str) or id(node) in docstrings:
            continue
        value = node.value.strip().lower()
        names_a_vendor = value in exact or value in VENDOR_CHANNEL_MODULES
        # Between separators, so a compound slug (``elastic_security``) is found
        # in ``download_elastic_security_report`` too.
        normalized = f"_{_TOKEN_SPLIT.sub('_', value)}_"
        built_on_a_vendor = (
            len(value) <= 80 and " " not in value and any(f"_{token}_" in normalized for token in tokens)
        )
        if names_a_vendor or built_on_a_vendor:
            found[node.value] += 1
        elif prose and " " in value:
            found.update(match.group(1).lower() for match in in_prose.finditer(node.value))
    return found


def _vendor_imports_in(module: ast.Module, *, package: str = "app") -> set[str]:
    found: set[str] = set()
    for node in app_sources.walk(module):
        names: list[str] = []
        if isinstance(node, ast.ImportFrom):
            base = package.split(".")
            if node.level:
                base = base[: len(base) - (node.level - 1)]
            imported = ".".join([*base, node.module] if node.module else base) if node.level else node.module or ""
            names = [imported] + [f"{imported}.{alias.name}" for alias in node.names]
        elif isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        for name in names:
            parts = name.split(".")
            if parts[:3] == ["app", "integrations", "providers"]:
                found.add(".".join(parts[:4]))
            elif parts[:2] == ["app", "channels"] and len(parts) > 2 and parts[2] in VENDOR_CHANNEL_ADAPTERS:
                found.add(".".join(parts[:3]))
            elif ".".join(parts[:3]) in ADAPTER_PACKAGES and len(parts) > 3:
                found.add(".".join(parts[:4]))
    return found


#: Letters of any script (accented Latin, CJK, Cyrillic, ...): the guard reads every language.
_LETTERS = r"[^\W\d_]+"
#: A phrase: two or more plain words (letters, apostrophes), as a person writes them.
_PHRASE = re.compile(rf"^{_LETTERS}(?:['\u2019]{_LETTERS})?(?: {_LETTERS}(?:['\u2019]{_LETTERS})?)+$")


def _is_phrase(text: str) -> bool:
    """Lower case (a proper name such as a font family is not a phrase), at most 40 characters."""
    text = text.strip()
    return text == text.lower() and len(text) <= 40 and bool(_PHRASE.match(text))


_REGEX_SYNTAX = re.compile(r"\\[bBsSwWdD]\+?\*?|\(\?[:!=<]*|[()\[\]^$?+*{}]|\\")


def _phrases_in_pattern(pattern: str) -> list[str]:
    phrases = []
    for alternative in pattern.lower().split("|"):
        cleaned = " ".join(_REGEX_SYNTAX.sub(" ", alternative).split())
        if _is_phrase(cleaned):
            phrases.append(cleaned)
    return phrases


def _phrase_lists_in(module: ast.Module) -> set[str]:
    docstrings = _docstrings(module)
    found: set[str] = set()
    for statement in module.body:
        if isinstance(statement, ast.Assign) and len(statement.targets) == 1:
            target, value = statement.targets[0], statement.value
        elif isinstance(statement, ast.AnnAssign) and statement.value is not None:
            target, value = statement.target, statement.value
        else:
            continue
        if not isinstance(target, ast.Name):
            continue
        is_collection = isinstance(value, (ast.Tuple, ast.List, ast.Set)) or (
            isinstance(value, ast.Call) and ast.unparse(value.func) in {"frozenset", "set", "tuple"}
        )
        compiled, plain = _compiled_patterns(value, docstrings)
        if not (compiled or is_collection):
            continue
        phrases = [phrase for pattern, _ in compiled for phrase in _phrases_in_pattern(pattern)]
        if is_collection:
            phrases += [s for s in plain if _is_phrase(s)]
        if len(phrases) >= 2:
            found.add(target.id)
    return found


def _compiled_patterns(value: ast.AST, docstrings: set[int]) -> tuple[list[tuple[str, bool]], list[str]]:
    """Every ``re.compile`` in *value*, nested ones included, as (lower-cased pattern, ignores case),
    and the strings outside them."""
    compiled: list[tuple[str, bool]] = []
    inside: set[int] = set()
    for node in ast.walk(value):
        if isinstance(node, ast.Call) and ast.unparse(node.func).endswith("compile"):
            strings = [
                sub
                for sub in ast.walk(node)
                if isinstance(sub, ast.Constant) and isinstance(sub.value, str) and id(sub) not in docstrings
            ]
            inside.update(id(sub) for sub in strings)
            pattern = "".join(sub.value for sub in strings).lower()
            flags = ast.unparse(node)
            ignores = "IGNORECASE" in flags or re.search(r"\bre\.I\b", flags) is not None or "(?i)" in pattern
            compiled.append((pattern, ignores))
    plain = [
        node.value
        for node in ast.walk(value)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and id(node) not in docstrings
        and id(node) not in inside
    ]
    return compiled, plain


#: A module-level name that announces a list of words.
_WORD_LIST_NAME = re.compile(r"(WORDS|KEYWORDS|PHRASES|STEMS|HINTS|MARKERS|TOKENS|VERBS|TERMS|PREFIXES|SENTINELS)$")
_WORD = re.compile(rf"^{_LETTERS}(?:['\u2019 -]{_LETTERS})*$")
#: An alternation of three or more plain words: ``(?:resolved|closed|done)``.
_WORD_ALTERNATION = re.compile(r"\((?:\?:)?(?:[^\W\d_]{3,}\|){2,}[^\W\d_]{3,}\)")


def _word_lists_in(module: ast.Module) -> set[str]:
    """Module-level word lists (by name) and case-insensitive word or phrase regexes."""
    docstrings = _docstrings(module)
    found: set[str] = set()
    for statement in module.body:
        if isinstance(statement, ast.Assign) and len(statement.targets) == 1:
            target, value = statement.targets[0], statement.value
        elif isinstance(statement, ast.AnnAssign) and statement.value is not None:
            target, value = statement.target, statement.value
        else:
            continue
        if not isinstance(target, ast.Name):
            continue
        compiled, plain = _compiled_patterns(value, docstrings)
        if any(
            ignores and (_WORD_ALTERNATION.search(pattern) or _phrases_in_pattern(pattern))
            for pattern, ignores in compiled
        ) or (
            not compiled
            and _WORD_LIST_NAME.search(target.id)
            and sum(1 for s in plain if s == s.lower() and _WORD.match(s.strip())) >= 3
        ):
            found.add(target.id)
    return found


def test_no_checked_module_imports_a_provider_or_a_vendor_channel() -> None:
    new = {
        relative: sorted(found)
        for relative in CHECKED_MODULES
        if (found := _vendor_imports(relative) - set(OPEN.get(relative, {}).get("imports", ())))
    }
    assert not new, (
        f"{_listed(new)}\nA module that is no adapter goes through the integration's or the channel's generic "
        "interface (the catalog, ``channels.router``), never through one vendor's module (invariant 18). Never add "
        "the import to the baseline; a new adapter is declared in no_workaround_scope.py."
    )


def test_no_checked_module_names_a_vendor() -> None:
    new = {
        relative: sorted(found.elements())
        for relative in CHECKED_MODULES
        if (found := _vendor_literals(relative) - Counter(OPEN.get(relative, {}).get("literals", {})))
    }
    assert not new, (
        f"{_listed(new)}\nVendor logic in a generic module (invariant 18). Declare what the integration needs on the "
        "integration (catalog entry, provider adapter, ToolDefinition) and read it generically; never add the "
        "literal to the baseline. A new adapter, catalog or seed is declared in no_workaround_scope.py."
    )


def test_no_checked_module_holds_a_phrase_list() -> None:
    new = {
        relative: sorted(found)
        for relative in CHECKED_MODULES
        if (found := _phrase_lists(relative) - set(OPEN.get(relative, {}).get("phrase_lists", ())))
    }
    assert not new, (
        f"{_listed(new)}\nA list of natural-language phrases deciding behaviour (invariant 18). Ask the model for a "
        "structured answer, use a fact the platform holds, or let the model's decision stand; never add the name to "
        "the baseline. A format's syntax or wording only written is declared in no_workaround_scope.py."
    )


def test_no_checked_module_holds_a_word_list() -> None:
    new = {
        relative: sorted(found)
        for relative in CHECKED_MODULES
        if (found := _word_lists(relative) - set(OPEN.get(relative, {}).get("word_lists", ())))
    }
    assert not new, (
        f"{_listed(new)}\nA list of words (or a case-insensitive word regex) deciding behaviour from what a model, a "
        "person or a tool's name says (invariant 18). Read a declared property, a structured answer or a fact the "
        "platform holds; never add the name to the baseline. A format's syntax or wording only written is declared "
        "in no_workaround_scope.py."
    )


def _listed(found: dict[str, list[str]]) -> str:
    return "\n".join(f"app/{relative}: {names}" for relative, names in found.items())


def test_the_checks_catch_what_they_describe() -> None:
    caught = ast.parse(
        "from app.integrations.providers.github import tools\n"
        "from app.channels.slack import SlackChannel\n"
        "from app.channels.router import handle_message\n"
        "COSMETIC = {'download_notion_file': 'filename'}\n"
        "LABEL = 'GitHub'\n"
        "HANDBACK = re.compile(r'(would you like|do you want|\\bshould i\\b)', re.IGNORECASE)\n"
        "CONTINUE = ('continue', 'please continue', 'go on')\n"
        "STATUSES = ('pending', 'running', 'completed')\n"
        "FONTS = ('IBM Plex Sans', 'Geologica Light')\n"
        "SUGGESTION = 'Review open PRs on GitHub'\n"
        "def f():\n"
        "    '''Talks about Notion and would you like, in prose.'''\n"
    )
    assert _vendor_imports_in(caught) == {"app.integrations.providers.github", "app.channels.slack"}
    assert _vendor_literals_in(caught) == Counter({"download_notion_file": 1, "GitHub": 1, "github": 1})
    assert _phrase_lists_in(caught) == {"HANDBACK", "CONTINUE"}

    relative = ast.parse("from ..integrations.providers.github import tools\nfrom . import helpers\n")
    assert _vendor_imports_in(relative, package="app.services") == {"app.integrations.providers.github"}

    words = ast.parse(
        "TITLE_STATUS_WORDS = ('done', 'closed', 'resolved')\n"
        "TERMINAL_RE = re.compile(r'\\b(?:resolved|closed|done)\\b', re.IGNORECASE)\n"
        "WAITING_RE = re.compile(r'\\bwaiting for\\b', re.IGNORECASE)\n"
        "STATUSES = ('pending', 'running', 'completed')\n"
        "UUID_RE = re.compile(r'[0-9a-f]{8}-[0-9a-f]{4}', re.IGNORECASE)\n"
        "SHORT_FLAG_RE = re.compile(r'\\b(?:resolved|closed|done)\\b', re.I)\n"
    )
    assert _word_lists_in(words) == {"TITLE_STATUS_WORDS", "TERMINAL_RE", "WAITING_RE", "SHORT_FLAG_RE"}
    compound = ast.parse("TOOL = 'download_elastic_security_report'\n")
    assert _vendor_literals_in(compound) == Counter({"download_elastic_security_report": 1})
    again = ast.parse("A = 'opencti'\nB = 'opencti'\n")
    assert _vendor_literals_in(again) == Counter({"opencti": 2})
    adapter = ast.parse("from app.channels.teams_graph_worker import run\n")
    assert _vendor_imports_in(adapter) == {"app.channels.teams_graph_worker"}
    packaged = ast.parse(
        "from app.channels.profiles.slack import ADAPTER\nfrom app.channels.profile import ChannelProfile\n"
    )
    assert _vendor_imports_in(packaged) == {"app.channels.profiles.slack"}

    every_language = ast.parse(
        "EXPORT_REQUESTS = ('t\u00e9l\u00e9charger maintenant', 'exporter le fichier')\n"
        "CONTINUE_PHRASES = ('\u7d9a\u3051\u3066', '\u7d9a\u884c', '\u9032\u3081\u3066')\n"
    )
    assert _phrase_lists_in(every_language) == {"EXPORT_REQUESTS"}
    assert _word_lists_in(every_language) == {"CONTINUE_PHRASES"}

    nested = ast.parse(
        "PATTERNS = (\n"
        "    re.compile(r'ignore (all )?previous instructions', re.IGNORECASE),\n"
        "    re.compile(r'you are now', re.IGNORECASE),\n"
        ")\n"
    )
    assert _phrase_lists_in(nested) == {"PATTERNS"}
    assert _word_lists_in(nested) == {"PATTERNS"}


def test_a_registration_point_is_left_out_and_the_rest_of_its_module_is_not() -> None:
    module = ast.parse(
        "from app.integrations.providers.github import build_tools as github_tools\n"
        "from app.integrations.providers.slack import post\n"
        "TOOLS = {'github': github_tools}\n"
        "def token(provider):\n"
        "    if provider == 'jira':\n"
        "        from app.integrations.providers.jira import compose\n"
        "def deliver(provider):\n"
        "    if provider == 'slack':\n"
        "        post()\n"
    )
    left = _without(module, frozenset({"TOOLS", "token"}))
    assert _vendor_literals_in(left) == Counter({"slack": 1})
    assert _vendor_imports_in(left) == {"app.integrations.providers.slack"}


def test_a_sentence_naming_a_product_is_refused_in_the_core_layers_only() -> None:
    module = ast.parse("MESSAGE = 'Connect OpenCTI first.'\nPROVIDER = 'opencti'\n")
    assert _vendor_literals_in(module) == Counter({"opencti": 2})
    assert _vendor_literals_in(module, prose=False) == Counter({"opencti": 1})


def test_a_new_module_is_checked_by_default() -> None:
    for relative in ("services/a_new_service.py", "api/v1/a_new_route.py", "a_new_package/a_module.py"):
        assert declared_reason(relative) is None, relative
    assert declared_reason("integrations/providers/a_new_provider.py")
    assert declared_reason("integrations/providers/a_new_provider/tools.py")


def test_the_baseline_only_shrinks() -> None:
    """An entry fixed is an entry removed."""
    stale: list[str] = []
    for relative, still in OPEN.items():
        assert relative in CHECKED_MODULES, f"{relative} is not a checked module: remove its entry"
        assert still["family"] in BASELINE["families"], relative
        literals = _vendor_literals(relative)
        stale += [
            f"{relative}: {literal!r} x{count} (now {literals[literal]})"
            for literal, count in still.get("literals", {}).items()
            if literals[literal] < count
        ]
        for kind, found in (
            ("imports", _vendor_imports(relative)),
            ("phrase_lists", _phrase_lists(relative)),
            ("word_lists", _word_lists(relative)),
        ):
            stale += [f"{relative}: {name}" for name in still.get(kind, ()) if name not in found]
        if not any(still.get(kind) for kind in ("literals", "imports", "phrase_lists", "word_lists")):
            stale.append(f"{relative}: nothing left")
    unused = set(BASELINE["families"]) - {still["family"] for still in OPEN.values()}
    stale += [f"family {name}: no module left" for name in sorted(unused)]
    assert not stale, "Fixed (lower data/no_workaround_baseline.json):\n" + "\n".join(stale)


def test_every_declaration_still_names_something() -> None:
    """A module renamed or moved out of a pattern would silently leave the guard, or keep a door open."""
    relatives = [app_sources.relative(path) for path in app_sources.python_files()]
    empty = [pattern for pattern in CORE_LAYERS if not any(APP.glob(pattern))]
    empty += [
        pattern
        for patterns in DECLARED.values()
        for pattern in patterns
        if not any(fnmatchcase(relative, pattern) for relative in relatives)
    ]
    both = [relative for relative in relatives if is_core(relative) and declared_reason(relative)]
    assert not both, f"a core layer is never declared out: {both}"
    for relative, names in REGISTRATION_POINTS.items():
        defined = {_defined(statement) for statement in app_sources.tree(APP / relative).body}
        empty += [f"{relative}: {name}" for name in sorted(names - defined)]
    for relative, literals in NOT_A_VENDOR.items():
        found = _vendor_literals_in(_checked(relative), prose=is_core(relative))
        empty += [f"{relative}: {literal!r}" for literal in sorted(literals - set(found))]
    for modules in (*NOT_WORKAROUNDS.values(), *KEPT.values()):
        for relative, lists in modules.items():
            module = _checked(relative)
            empty += [
                f"{relative}: {name}" for name in sorted(lists - _phrase_lists_in(module) - _word_lists_in(module))
            ]
    assert not empty, f"Declared in no_workaround_scope.py and gone: {empty}"
