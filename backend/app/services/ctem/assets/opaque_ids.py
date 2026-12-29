# SPDX-License-Identifier: Apache-2.0

"""Names that are only identifiers."""

from __future__ import annotations

import re

#: #6306: an opaque device identifier (a UUID, braces allowed, or a 32 or 40 hex digit machine id): it names a
#: device to the source that sent it, never a host a reader can recognise.
_OPAQUE_ID = re.compile(
    r"\{?[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\}?|[0-9a-f]{32}|[0-9a-f]{40}", re.IGNORECASE
)


def is_opaque_identifier(value: object) -> bool:
    """#6306: whether *value* is an opaque device identifier (a UUID, a 32 or 40 hex digit id), never a host name."""
    return bool(_OPAQUE_ID.fullmatch(str(value or "").strip()))
