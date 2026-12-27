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

"""Every source a knowledge base can be synced from.

A new source is one module declaring a
:class:`~app.services.kb_source_reader.KBSource` and one line here: the sync
source routes, the package import, the scheduler and the agents' tools read
this table.
"""

from app.services.kb_source_drata import DRATA
from app.services.kb_source_github import GITHUB, GITHUB_PUBLIC
from app.services.kb_source_google_drive import GOOGLE_DRIVE
from app.services.kb_source_microsoft_drive import MICROSOFT_DRIVE
from app.services.kb_source_notion import NOTION
from app.services.kb_source_reader import KBSource
from app.services.kb_source_website import WEBSITE

SOURCES: dict[str, KBSource] = {
    source.source_type: source
    for source in (NOTION, MICROSOFT_DRIVE, GOOGLE_DRIVE, GITHUB, GITHUB_PUBLIC, WEBSITE, DRATA)
}
