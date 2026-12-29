#!/usr/bin/env python
"""The Python codemod runner of this repository, called by the ``sandbox_codemod`` tool.

The tool runs it through the ``backend-codemod`` check (``.xtm-one/checks.toml``);
``frontend/scripts/codemod.mjs`` is its JavaScript twin and
``dev-docs/reference/sandbox-workspace.md`` ("sandbox_codemod") the contract.

Usage: ``python -m scripts.codemod STAGING``, the staging directory relative to
the working directory. It reads ``STAGING/request.json``::

    {"version": 1, "root": "../..", "transform": "work/imports.py", "files": ["xo/backend/app/a.py"]}

(``root``: the workspace root as seen from the working directory; ``transform``
and ``files``: workspace paths), imports the transform, a module that defines
``transform(path, source, parse)``, and calls it by keyword on each file.
``parse(text)`` is the ``ast`` tree of ``text``. The transform returns the new
text, or ``None`` to leave the file as it is. Each new text is checked with
``ast.parse`` and staged exactly as returned, never reformatted. It writes
``STAGING/result.json``::

    {"files": [{"path", "changed", "error"?, "parse_errors"?}]}   or   {"error", "files": []}

and each changed text under ``STAGING/out/``. It never writes a source file:
the tool reads the staged texts back and writes them all or nothing.
"""

from __future__ import annotations

import ast
import importlib.util
import json
import os
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

#: Characters of one error kept in the result.
MAX_ERROR_CHARS = 300


def inside(base: Path, path: str) -> Path:
    """*path* under *base*; ``ValueError`` when it is absolute or leaves *base*, so a request names its own tree only."""
    top = Path(os.path.abspath(base))
    full = Path(os.path.abspath(top / path))
    if os.path.isabs(path) or full == top or not full.is_relative_to(top):
        raise ValueError(f"{path}: outside {base}")
    return full


def message(error: BaseException) -> str:
    """The one line of *error* the result carries: its type and first line."""
    first = (str(error).splitlines() or [""])[0]
    return f"{type(error).__name__}: {first}"[:MAX_ERROR_CHARS]


def load_transform(path: Path) -> Callable[..., Any]:
    """The ``transform`` function of the module at *path*."""
    spec = importlib.util.spec_from_file_location("_codemod_transform", path)
    if spec is None or spec.loader is None:
        raise ImportError("not a Python module (.py)")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    transform: Callable[..., Any] | None = getattr(module, "transform", None)
    if transform is None or not callable(transform):
        raise ImportError("the module defines no transform(path, source, parse) function")
    return transform


def parse(text: str) -> ast.Module:
    """The syntax tree of *text* (a leading byte order mark is not part of the syntax)."""
    return ast.parse(text.removeprefix("\ufeff"))


def parse_errors(text: str) -> list[str]:
    """Why *text* is not valid Python; empty when it is."""
    try:
        parse(text)
    except SyntaxError as exc:
        return [f"{exc.msg} (line {exc.lineno})"[:MAX_ERROR_CHARS]]
    except (ValueError, RecursionError, MemoryError) as exc:
        return [message(exc)]
    return []


def transform_file(transform: Callable[..., Any], path: str, source: Path, out: Path) -> dict[str, Any]:
    """The result row of one file; its new text is staged at *out* when it changed."""
    try:
        # Bytes, not text mode: the line endings of the file reach the transform and its output unchanged.
        before = source.read_bytes().decode("utf-8")
        after = transform(path=path, source=before, parse=parse)
        if after is not None and not isinstance(after, str):
            raise TypeError(f"transform returned {type(after).__name__}, not the new text or None")
        if after is None or after == before:
            return {"path": path, "changed": False}
        staged = after.encode("utf-8")
    except (Exception, SystemExit) as exc:
        return {"path": path, "changed": False, "error": message(exc)}
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(staged)
    return {"path": path, "changed": True, "parse_errors": parse_errors(after)}


def run(staging: str) -> None:
    """Run the request of *staging*; a failure of the transform is written in the result, never raised."""
    directory = Path(staging)
    request = json.loads((directory / "request.json").read_text(encoding="utf-8"))
    root = Path(request.get("root") or ".")
    result: dict[str, Any]
    try:
        transform = load_transform(inside(root, request["transform"]))
    except (Exception, SystemExit) as exc:
        result = {"error": f"{request['transform']}: {message(exc)}", "files": []}
    else:
        out = directory / "out"
        result = {
            "files": [
                transform_file(transform, path, inside(root, path), inside(out, path)) for path in request["files"]
            ]
        }
    (directory / "result.json").write_text(json.dumps(result), encoding="utf-8")


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print("usage: python -m scripts.codemod STAGING", file=sys.stderr)
        return 2
    run(argv[0])
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
