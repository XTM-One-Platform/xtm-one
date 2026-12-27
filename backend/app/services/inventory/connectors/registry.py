# SPDX-License-Identifier: Apache-2.0

"""The reader of an inventory source, from the module its catalog entry names (#6761).

A connector is imported when its source is first asked, so listing the sources loads none of them.
"""

from __future__ import annotations

from importlib import import_module
from typing import cast

from app.services.inventory.connectors.reading import SourceReader
from app.services.inventory.source_catalog import BY_KEY


def reader_of(source: str) -> SourceReader:
    """The reader of the catalog's *source* (a ``KeyError`` for any other key)."""
    return cast("SourceReader", import_module(f"{__package__}.{BY_KEY[source].reader}").READER)
