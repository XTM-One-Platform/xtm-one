# SPDX-License-Identifier: Apache-2.0

"""What every vulnerability scanner reader answers, and the parts they share (#3927, #7208).

A reader lives in its provider package (``findings.py``). It answers a :class:`ScannerRead`: the open findings per asset
the scanner lists, one :class:`ScannerFinding` per CVE, or the error of a read that was not whole. The daily sync
(``ctem_scanner_findings``) records what it answers.
"""

from __future__ import annotations

import contextvars
import logging
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING, Any

from app.services.exposure_finding_holds import DeviceActivity

if TYPE_CHECKING:
    from app.services.ctem.sources.code_findings import FindingSpec

logger = logging.getLogger(__name__)

#: The finding states a scanner reports open; any other state (fixed) closes. Qualys writes ``Re-Opened``.
OPEN_STATES = frozenset({"open", "reopened", "re-opened", "active", "new"})

CVE_ID = re.compile(r"^CVE-\d{4}-\d{4,}$")
_INSTALLED = re.compile(r"(?im)^\s*installed\s+version\s*:\s*(\S[^\r\n]*)$")
_FIXED = re.compile(r"(?im)^\s*fixed\s+version\s*:\s*(\S[^\r\n]*)$")


@dataclass(frozen=True)
class ScannerFinding:
    """One vulnerability one scanner reports on one asset, in the shape every scanner reader answers."""

    provider: str
    asset_id: str
    cve: str
    check_id: str
    asset_name: str = ""
    identity_keys: tuple[str, ...] = ()
    macs: tuple[str, ...] = ()
    check_name: str = ""
    severity: str = ""
    installed_version: str = ""
    fixed_version: str = ""
    solution: str = ""
    first_seen: str = ""
    last_seen: str = ""
    state: str = "open"

    @property
    def external_id(self) -> str:
        return f"{self.asset_id}:{self.cve}:{self.check_id}"

    @property
    def is_open(self) -> bool:
        return self.state.lower() in OPEN_STATES

    def as_record(self) -> dict[str, Any]:
        """The finding as the mapping :func:`ctem_code_findings.record_findings` reads, its key included."""
        return {**asdict(self), "external_id": self.external_id}


@dataclass
class ScannerRead:
    """What one scanner read answers: open findings per asset id (every asset of a complete read listed)."""

    findings: dict[str, list[ScannerFinding]] = field(default_factory=dict)
    error: str = ""
    #: The cryptographic components the same read states (#3976): certificate, TLS and SSH plugin outputs.
    crypto: list[Any] = field(default_factory=list)
    #: #5219: findings already in the shape of the provider's own :class:`FindingSpec` (Defender), recorded
    #: with the spec :attr:`ScannerReading.spec` names instead of :attr:`findings`, so their keys stay the ones recorded before.
    records: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    #: #5219: the rows the source answered (export rows, findings), said on the source's last run.
    rows: int = 0
    #: #6632: per asset id, its last data, on a source that stops listing the findings of a silent device; ``None``:
    #: the source is not known to, and a finding it no longer lists is fixed.
    activity: dict[str, DeviceActivity] | None = None


Reader = Callable[[str], Awaitable[ScannerRead]]
#: The exchange of a stored credential for the bearer a reader reads with: ``(bearer, reason)``.
TokenExchange = Callable[[str, str], Awaitable[tuple[str | None, str]]]


@dataclass(frozen=True)
class ScannerReading:
    """How the findings of one provider are read and recorded: the ``FINDINGS`` of the module its package declares."""

    read: Reader
    #: #5219: exchanges the stored credential before the read; ``None``: the read takes it as stored.
    exchange: TokenExchange | None = None
    #: The finding spec its read is recorded with; ``None``: the one every scanner shares.
    spec: FindingSpec | None = None


def versions_from_output(output: str) -> tuple[str, str]:
    """The installed and fixed versions a scanner check wrote in its output (``Installed version : x``), else ``""``."""
    text = str(output or "")
    installed = _INSTALLED.search(text)
    fixed = _FIXED.search(text)
    return (
        installed.group(1).strip()[:80] if installed else "",
        fixed.group(1).strip()[:80] if fixed else "",
    )


def cves_of(values: Any) -> list[str]:
    out = []
    for value in values if isinstance(values, list) else []:
        cve = str(value or "").strip().upper()
        if CVE_ID.match(cve):
            out.append(cve)
    return list(dict.fromkeys(out))


def strings(value: Any) -> list[str]:
    items = value if isinstance(value, list) else [value]
    return [str(v).strip() for v in items if str(v or "").strip()]


def mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


#: Pages read at most per sync for the paged scanners (Qualys, Rapid7): past it the read is cut.
MAX_PAGES = 200
#: Vulnerability definitions asked per knowledge-base read (the CVEs of a check).
KB_BATCH = 200

#: A check's CVEs and title, by the scanner's check id (QID, vulnerability id).
CheckIndex = dict[str, tuple[list[str], str]]


def finding_of(
    provider: str,
    asset_id: str,
    cve: str,
    check_id: str,
    *,
    name: str,
    keys: list[str],
    macs: list[str],
    title: str,
    severity: str,
    output: str,
    first_seen: str,
    last_seen: str,
    state: str,
) -> ScannerFinding:
    installed, fixed = versions_from_output(output)
    return ScannerFinding(
        provider=provider,
        asset_id=asset_id,
        cve=cve,
        check_id=check_id,
        asset_name=name,
        identity_keys=tuple(dict.fromkeys(k for k in keys if k)),
        macs=tuple(macs),
        check_name=title[:200],
        severity=severity,
        installed_version=installed,
        fixed_version=fixed,
        first_seen=first_seen,
        last_seen=last_seen,
        state=state,
    )


class CutReadError(Exception):
    """A paged read that failed or was cut: it records and closes nothing."""


#: #5403: what a read calls after each page or poll (the rows read so far), set by the sync that runs it.
ON_PAGE: contextvars.ContextVar[Callable[[int], Awaitable[None]] | None] = contextvars.ContextVar(
    "ctem_scanner_on_page", default=None
)


async def page_read(rows: int) -> None:
    """#5403: the sync's page hook (its run lease renewed, its run kept moving), when one is set; a failing hook
    never cuts the read. #7158: every reader calls it, so a long export is never shown as interrupted."""
    hook = ON_PAGE.get()
    if hook is None:
        return
    try:
        await hook(rows)
    except Exception:
        logger.debug("CTEM scanner page hook failed", exc_info=True)
