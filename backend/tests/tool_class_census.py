# SPDX-License-Identifier: Apache-2.0

"""Every tool the platform knows, with the class each consumer of the classification gives it.

``tests/data/tool_classes.tsv`` was written by this module on the code as it was
before the class was declared on the definitions (#6761): whether a call of a
tool asks a person is a security boundary, so ``test_tool_classes.py`` compares
every tool with that file, one by one.

Three sources, none left out: the tools of the integrations and of the channel
bots (their builders, called with a dummy credential), the built-in groups, and
every other ``ToolDefinition`` written under ``app/`` whose name is a literal or a
constant (the sandbox workspace, the memory, the delegation tools: built inside a
run only). :func:`undeclared_definitions` reads the definitions themselves, so a
tool none of the three finds still fails the test.
"""

from __future__ import annotations

import ast
import importlib
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from app.tools.base import CallableToolExecutor, ToolDefinition, offers_workset_ingest
from app.tools.effects import Effects
from tests import app_sources

SNAPSHOT = Path(__file__).with_name("data") / "tool_classes.tsv"

#: The columns of the snapshot after the name.
COLUMNS = ("source", "approval", "badge", "named_write", "workset", "impact", "mcp", "title")


@dataclass(frozen=True)
class KnownTool:
    source: str
    definition: ToolDefinition


def integration_tools() -> Iterator[KnownTool]:
    """The tools of every integration and every channel bot."""
    from app.api.v1.integration_catalog import build_dummy_token
    from app.services.integration_tools import CHANNEL_BOT_TOOLS, PROVIDER_TOOLS

    for kind, builders in (("integration", PROVIDER_TOOLS), ("channel", CHANNEL_BOT_TOOLS)):
        for provider, builder in builders.items():
            # A builder that raises fails the census: a provider left out would go unchecked.
            for definition in builder(build_dummy_token(provider), CallableToolExecutor(), refresh_fn=lambda: None):
                yield KnownTool(kind, definition)


def builtin_tools() -> Iterator[KnownTool]:
    """The definitions the built-in catalog is written from."""
    from app.services.builtin_tool_catalog import build_builtin_tool_member_catalog

    built: dict[str, ToolDefinition] = {}
    plain = ToolDefinition.__init__

    def _recording(self: ToolDefinition, *args: object, **kwargs: object) -> None:
        plain(self, *args, **kwargs)  # type: ignore[arg-type]
        built.setdefault(self.name, self)

    ToolDefinition.__init__ = _recording  # type: ignore[method-assign]
    try:
        catalog = build_builtin_tool_member_catalog(include_disabled=True)
    finally:
        ToolDefinition.__init__ = plain  # type: ignore[method-assign]
    written = written_tools()
    for name in {definition["name"]: None for definitions in catalog.values() for definition in definitions}:
        yield KnownTool("builtin", built.get(name) or written.get(name) or ToolDefinition(name=name, description=""))


def _definition_calls() -> Iterator[tuple[Path, ast.Call]]:
    """Every ``ToolDefinition(...)`` call written under ``app/``."""
    for path in app_sources.python_files():
        if "ToolDefinition(" not in app_sources.source(path):
            continue
        for node in ast.walk(app_sources.tree(path)):
            if isinstance(node, ast.Call) and ast.unparse(node.func).split(".")[-1] == "ToolDefinition":
                yield path, node


def _name_of(path: Path, call: ast.Call) -> str | None:
    """The name *call* gives its tool, when it is a literal or a constant its module holds or imports."""
    written = [keyword.value for keyword in call.keywords if keyword.arg == "name"] or call.args[:1]
    if not written:
        return None
    if isinstance(written[0], ast.Constant):
        return str(written[0].value)
    if not isinstance(written[0], ast.Name) or not written[0].id.isupper():
        return None
    module = ".".join(("app", *path.relative_to(app_sources.APP_DIR).with_suffix("").parts))
    return str(getattr(importlib.import_module(module), written[0].id))


def written_definitions() -> Iterator[ToolDefinition]:
    """The tools of :func:`_definition_calls` whose name is written, each with the effects written beside it."""
    for path, call in _definition_calls():
        name = _name_of(path, call)
        if name is None:
            continue
        effects = next((ast.unparse(k.value) for k in call.keywords if k.arg == "effects"), "")
        declared = getattr(Effects, effects.removeprefix("Effects.")) if effects.startswith("Effects.") else None
        yield ToolDefinition(name=name, description="", effects=declared)


def written_tools() -> dict[str, ToolDefinition]:
    """:func:`written_definitions` by name, the first one of a name."""
    tools: dict[str, ToolDefinition] = {}
    for definition in written_definitions():
        tools.setdefault(definition.name, definition)
    return tools


def undeclared_definitions() -> list[str]:
    """The ``ToolDefinition(...)`` calls that state no ``effects``, as ``module: name``."""
    return sorted(
        f"{path.relative_to(app_sources.APP_DIR).as_posix()}: "
        + ast.unparse(next((k.value for k in call.keywords if k.arg == "name"), call.func))
        for path, call in _definition_calls()
        if not any(keyword.arg == "effects" for keyword in call.keywords)
    )


def known_tools() -> dict[str, KnownTool]:
    """Every tool of the platform by name; the first source that builds it wins."""
    tools: dict[str, KnownTool] = {}
    for tool in (*integration_tools(), *builtin_tools()):
        tools.setdefault(tool.definition.name, tool)
    for name, definition in sorted(written_tools().items()):
        tools.setdefault(name, KnownTool("run", definition))
    return tools


def classes_of(tool: KnownTool) -> tuple[str, ...]:
    """What each consumer answers for *tool*, in the order of :data:`COLUMNS`."""
    from app.services.mcp_tool_metadata import tool_to_mcp
    from app.services.tool_classification import definition_tool_type, effects_of
    from app.tools.agent_loop import _is_named_write

    name = tool.definition.name
    effects = effects_of(tool.definition)
    told = tool_to_mcp(tool.definition)
    hints = [key.removesuffix("Hint") for key, value in told["annotations"].items() if value is True]
    return (
        tool.source,
        effects.access,
        definition_tool_type(tool.definition),
        "named" if _is_named_write(name, effects) else "-",
        "workset" if offers_workset_ingest(tool.definition) else "-",
        (effects.impact or "never") if tool.source == "integration" else "-",
        "+".join(hints) or "-",
        told["title"],
    )


def render(classes: dict[str, tuple[str, ...]]) -> str:
    rows = ["\t".join(("name", *COLUMNS))]
    rows += ["\t".join((name, *row)) for name, row in sorted(classes.items())]
    return "\n".join(rows) + "\n"


def read_snapshot() -> dict[str, tuple[str, ...]]:
    lines = SNAPSHOT.read_text(encoding="utf-8").splitlines()[1:]
    return {name: tuple(row) for name, *row in (line.split("\t") for line in lines)}
