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

"""What a platform's publisher is: the file it imports, and the call that sends it.

A platform with dashboards of its own (``Can.PUBLISH_DASHBOARDS``) has one
module here, ``<id>_publish``, with

* ``TARGETS``: what a dashboard is exported to and published as there;
* ``build_file(target, draft)``: the file of one of them (:class:`ExportFile`);
* ``send(target, client, export)``: the import, through the person's own
  access; the id and the address of what the platform created.

``dashboard_publish`` finds it by the target and never names a platform.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from importlib import import_module
from typing import Any, Literal, Protocol, cast

from app.core.suite_products import Can, DashboardTarget, ProductId, products_with

logger = logging.getLogger(__name__)

#: What a dashboard is exported to: a platform's target, or an XTM One widget pack.
ExportFormat = Literal[DashboardTarget, "xtm"]

_SAFE_NAME = re.compile(r"[^\w .-]+")
_REMOTE_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,200}$")


class PublishError(Exception):
    """The dashboard could not be exported or published; the message is safe to show."""


@dataclass(slots=True)
class ExportFile:
    content: bytes
    filename: str
    media_type: str
    notes: list[str] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class Draft:
    """A dashboard on its way out."""

    title: str
    #: The working definition (version 2) of the stored dashboard.
    definition: dict
    #: Its widgets as they leave: the saved filters they name written in place.
    widgets: list[dict]

    @property
    def description(self) -> str | None:
        return self.definition.get("description")

    @property
    def file_stem(self) -> str:
        return (_SAFE_NAME.sub("_", self.title).strip() or "dashboard")[:80]


class Publisher(Protocol):
    TARGETS: tuple[DashboardTarget, ...]

    def build_file(self, target: str, draft: Draft) -> ExportFile: ...

    async def send(self, target: str, client: Any, export: ExportFile) -> tuple[str, str]: ...


def publisher_of(target: str) -> tuple[ProductId, Publisher] | None:
    """The platform *target* is a target of and its publisher; ``None`` when it is no platform's."""
    for source in products_with(Can.PUBLISH_DASHBOARDS):
        publisher = cast(Publisher, import_module(f"{__package__}.{source}_publish"))
        if target in publisher.TARGETS:
            return source, publisher
    return None


def checked_id(value: object, what: str) -> str:
    """The id *what* answered for the dashboard it created."""
    if not isinstance(value, str) or not _REMOTE_ID.match(value):
        logger.warning("Dashboard publish: %s answered no usable id: %r", what, str(value)[:100])
        raise PublishError(f"{what} did not say which dashboard it created.")
    return value
