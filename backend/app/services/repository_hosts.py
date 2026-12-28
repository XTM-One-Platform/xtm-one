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

"""Every code host whose repositories the platform reads.

A new host is one module declaring a
:class:`~app.services.repository_host_base.RepositoryHost` and one line here.
"""

from app.services.repository_host_base import RepositoryFile, RepositoryFolder, RepositoryHost
from app.services.repository_host_github import GitHubHost
from app.services.repository_host_gitlab import GitLabHost

HOSTS: dict[str, RepositoryHost] = {host.provider: host for host in (GitHubHost(), GitLabHost())}

#: The hosts that read a file or a folder named by its web URL.
_URL_HOSTS = {provider: host for provider, host in HOSTS.items() if host.reads_urls}


def reads_urls(provider: str) -> bool:
    """Whether an integration of *provider* can read a file or a folder named by its web URL."""
    return provider in _URL_HOSTS


def url_host_names() -> str:
    """The product names of the hosts whose files are read by their web URL, as a message words them."""
    return " or ".join(host.reader.label for host in _URL_HOSTS.values())


def file_at(url: str | None, *, ref_override: str | None = None) -> RepositoryFile | None:
    """The repository file *url* names, ``None`` when no host knows the URL."""
    found = (host.file_at(url, ref_override=ref_override) for host in _URL_HOSTS.values())
    return next((file for file in found if file is not None), None)


def folder_at(url: str) -> RepositoryFolder:
    """The repository folder *url* names; the first host's ``ValueError`` when no host knows the URL."""
    refusals: list[ValueError] = []
    for host in _URL_HOSTS.values():
        try:
            return host.folder_at(url)
        except ValueError as exc:
            refusals.append(exc)
    raise refusals[0]
