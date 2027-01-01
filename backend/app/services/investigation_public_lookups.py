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

"""The public, keyless lookups of the ``web-general`` investigation pack.

Off until an administrator turns them on (#7563): each one sends the subject to
a third-party service. ``investigation_packs`` leaves them out of every pack, a
built one included, while :func:`public_lookups_enabled` is false.

A catalog: each service is described by the address it answers at and the
subjects it answers for, and read the same way (``investigation_packs``). A new
service is a new row.
"""

from __future__ import annotations

from typing import NamedTuple


def public_lookups_enabled() -> bool:
    """Whether an administrator lets investigations query these services."""
    from app.core.security_options import security_option

    return bool(security_option("investigation_public_lookups_enabled"))


class PublicLookup(NamedTuple):
    """One service, queried by formatting the subject into a URL."""

    name: str
    #: ``{value}`` is the subject, after ``value_transform``.
    url_template: str
    subject_types: tuple[str, ...]
    #: ``investigation_packs.VALUE_TRANSFORMS``.
    value_transform: str | None = None


#: Every service below was verified to serve content to a plain server-side
#: fetch - which eliminated most of the obvious candidates and is worth
#: recording, because a pack whose sources return nothing produces a run full of
#: honest `empty` steps that looks like a broken feature:
#:
#: * NVD's HTML detail page is a client-rendered app (10 characters of text);
#:   its JSON API is used instead.
#: * The abuse.ch browse pages are likewise JS shells (343 characters of
#:   boilerplate), and their APIs are POST-only or need an auth key.
#: * CISA's KEV catalogue search answers 403 to a non-browser client.
#: * MITRE ATT&CK has no public search endpoint (``/search/`` is a 404).
#:
#: There is deliberately **no source for `hash` subjects**: no keyless GET
#: endpoint survived the check (MalwareBazaar and ThreatFox are POST + key,
#: VirusTotal needs a key). A hash subject therefore produces an empty plan,
#: which the orchestrator reports as such rather than silently querying
#: sources that cannot answer - covering hashes is what the integration-backed
#: packs of the full feature are for.
PUBLIC_LOOKUPS: tuple[PublicLookup, ...] = (
    PublicLookup("NVD", "https://services.nvd.nist.gov/rest/json/cves/2.0?cveId={value}", ("cve",)),
    PublicLookup("CVE.org record", "https://cveawg.mitre.org/api/cve/{value}", ("cve",)),
    # Qualified even though the three RDAP sources can never appear in one run -
    # `plan_for` filters by the run's single subject type, so they are disjoint.
    # The confusion is across runs: an analyst comparing an IP investigation with
    # a domain one otherwise sees the same source name against two endpoints.
    PublicLookup("RDAP registration (IP)", "https://rdap.org/ip/{value}", ("ip",)),
    PublicLookup("Shodan InternetDB", "https://internetdb.shodan.io/{value}", ("ip",)),
    PublicLookup("RDAP registration (domain)", "https://rdap.org/domain/{value}", ("domain",)),
    PublicLookup("Certificate Transparency (crt.sh)", "https://crt.sh/?q={value}&output=json", ("domain",)),
    # A `url` subject reaches the host-keyed sources through the `host`
    # transform; without it a URL would have no applicable source at all.
    PublicLookup("RDAP registration (host)", "https://rdap.org/domain/{value}", ("url",), "host"),
    PublicLookup("Certificate Transparency (host)", "https://crt.sh/?q={value}&output=json", ("url",), "host"),
    PublicLookup(
        "Malpedia actor",
        "https://malpedia.caad.fkie.fraunhofer.de/actor/{value}",
        ("threat_actor", "campaign", "unknown"),
        "slug",
    ),
    PublicLookup("Malpedia family", "https://malpedia.caad.fkie.fraunhofer.de/details/{value}", ("malware",), "slug"),
)

#: The addresses above: what tells one of these lookups from a URL somebody typed in a pack.
PUBLIC_LOOKUP_TEMPLATES: frozenset[str] = frozenset(lookup.url_template for lookup in PUBLIC_LOOKUPS)
