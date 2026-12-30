# SPDX-License-Identifier: Apache-2.0

"""The edition of a connected OpenCTI (#7347).

PIRs belong to OpenCTI's Enterprise Edition: a Community Edition refuses every read of them, and
each refusal is logged as a warning. A reader asks the edition first and leaves the PIRs alone when
there are none to read. The answer is never kept: an OpenCTI that is upgraded is read at the next pass.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from typing import Any

#: ``license_validated`` is what OpenCTI's own Enterprise Edition check reads.
EDITION_QUERY = "query XtmEdition { settings { platform_enterprise_edition { license_validated } } }"


async def is_community_edition(gql: Callable[[str, dict[str, Any]], Awaitable[tuple[Any, str | None]]]) -> bool:
    """Whether the OpenCTI behind *gql* says it runs without an Enterprise Edition license.

    Only that clear answer counts. An OpenCTI that did not answer, refused the account or does not
    know the field is no Community Edition: the caller reads on, and a real failure is still reported.
    """
    data, err = await gql(EDITION_QUERY, {})
    settings = data.get("settings") if not err and isinstance(data, Mapping) else None
    licence = settings.get("platform_enterprise_edition") if isinstance(settings, Mapping) else None
    return isinstance(licence, Mapping) and licence.get("license_validated") is False
