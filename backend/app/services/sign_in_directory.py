# Copyright (c) 2025-2026 Filigran SAS
#
# This file is part of the XTM One Enterprise Edition ("EE") and is
# licensed under the XTM One Enterprise Edition License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.

"""What single sign-on needs of the directory behind an identity provider.

A directory that sends its groups in a claim of its own, or by id, declares it
in ``services/sign_in_directories/<key>.py``; the sign-in routes read it here
and name none. Nothing here decides who signs in: a directory that cannot
answer leaves the group values as the identity provider sent them.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from app.core.adapter_package import AdapterPackage

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.core.sso_helpers import ResolvedSSOConfig

#: Group values, the SSO configuration in force and a session -> ``{group id: display name}``
#: for the values the directory knows by id. A value it cannot resolve is left out.
GroupNameResolver = Callable[[list[str], "ResolvedSSOConfig", "AsyncSession"], Awaitable[dict[str, str]]]


@dataclass(frozen=True)
class SignInDirectory:
    """The sign-in facts and behaviours of one directory."""

    #: The SAML claims that carry a person's groups, read before the common ones.
    group_claims: tuple[str, ...] = ()
    #: The names behind the group ids it sends, for a directory that sends ids.
    resolve_group_names: GroupNameResolver | None = None


_DIRECTORIES = AdapterPackage("app.services.sign_in_directories", SignInDirectory)


def directory_group_claims() -> tuple[str, ...]:
    """The group claims of every directory."""
    return tuple(claim for _key, directory in _DIRECTORIES.items() for claim in directory.group_claims)


async def resolve_group_names(group_values: list[str], cfg: ResolvedSSOConfig, db: AsyncSession) -> dict[str, str]:
    """``{group id: display name}`` for the *group_values* a directory sent by id and could name."""
    resolved: dict[str, str] = {}
    for _key, directory in _DIRECTORIES.items():
        if directory.resolve_group_names is not None:
            resolved.update(await directory.resolve_group_names(group_values, cfg, db))
    return resolved
