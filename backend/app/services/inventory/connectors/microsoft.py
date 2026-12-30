# SPDX-License-Identifier: Apache-2.0

"""Microsoft Intune and Defender for Endpoint as scheduled asset sources (#1251).

Two sources of the ``assets`` section, read with the administrator's connected
Microsoft integration:

- ``intune``: Graph ``deviceManagement/managedDevices`` (devices, OS, serial,
  Entra device id) and ``detectedApps`` (software with versions);
- ``defender``: Defender for Endpoint ``/api/machines`` (machines, OS build,
  exposure level, Entra device id) and ``/api/machines/SoftwareInventoryByMachine``
  (software with versions, one export for the whole tenant). #5219: the asset sync reads no finding;
  ``/api/machines/SoftwareVulnerabilitiesByMachine`` (Defender Vulnerability Management) is read by the
  findings reader of ``ctem_scanner_findings`` on its own schedule, whatever the inventory imported.

The mapping is pure (no I/O) and tested on fixtures: a device becomes an asset
row carrying its identity keys (serial, Entra device id, hostname, MAC, IP),
its OS and when the source last saw it; its software becomes a software
document anchored on that row (``organization_asset_software_docs``), so the
profile stays a list of devices while the store attaches the software, with
source ``intune`` (class ``mdm``) or ``defender`` (class ``edr``) and the
precedence of ``organization_asset_identity.DEFAULT_PRECEDENCE``.

The readers page through the APIs (``@odata.nextLink``), wait out a 429 with its
``Retry-After`` (bounded), and answer a missing permission with the scope to grant.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections import deque
from collections.abc import AsyncIterator, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.failures import FailureKind, failure, kind_of
from app.core.utils import format_exception_message
from app.services.inventory.asset_identity import OWN_RECORD_ID, repeats_own_id, split_host_name
from app.services.inventory.connectors.reading import READ_ALL, CredentialReader, DevicesRead

logger = logging.getLogger(__name__)

INTUNE = "intune"
DEFENDER = "defender"
SOURCES: tuple[str, ...] = (INTUNE, DEFENDER)

GRAPH_BASE = "https://graph.microsoft.com/v1.0"
#: A managed device's ``detectedApps`` exist on the beta endpoint only: v1.0 answers HTTP 400 for
#: ``managedDevices/{id}/detectedApps`` (its managedDevice has no such relationship).
GRAPH_BETA = "https://graph.microsoft.com/beta"
MDE_BASE = "https://api.securitycenter.microsoft.com/api"
GRAPH_SCOPE = "https://graph.microsoft.com/.default"
MDE_SCOPE = "https://api.securitycenter.microsoft.com/.default"

#: The permissions each source needs, named in the error when the API refuses.
REQUIRED_SCOPES: dict[str, tuple[str, ...]] = {
    INTUNE: ("DeviceManagementManagedDevices.Read.All",),
    # Vulnerability.Read.All: the vulnerability export of #3927; without it the devices and software still sync.
    # User.Read.All: the logged-on users of #4911, read only when the Device owner switch is on.
    DEFENDER: ("Machine.Read.All", "Software.Read.All", "Vulnerability.Read.All", "User.Read.All"),
}
#: The filters each source supports, in the order the Sources panel shows them.
FILTERS: dict[str, tuple[str, ...]] = {
    INTUNE: ("operating_system", "compliance", "ownership", "last_seen_days"),
    DEFENDER: ("os_platform", "health_status", "exposure_level", "last_seen_days"),
}
#: Graph page size (managedDevices accepts up to 1000).
_PAGE = 999
#: Detected apps read per device at most (a device with more is reported cut).
MAX_APPS_PER_DEVICE = 2000
#: Concurrent ``detectedApps`` reads.
_APP_CONCURRENCY = 8
#: Retries of a throttled (429) or unavailable (503) call; the wait is the server's Retry-After, capped.
_RETRIES = 4
_MAX_WAIT_S = 30.0
#: The answer of a call still throttled after every retry.
_THROTTLED = "throttled, retry later"
#: Concurrency of the second pass over the devices whose apps read stayed throttled:
#: lower than the first pass, so the tenant's rate limit has room.
_APP_RETRY_CONCURRENCY = 2
#: #6836: how long that second pass goes on, checked before each device; one still throttled when it is spent is
#: unread. The 12 reads observed (25 to 27 Dec 2026) logged their last throttled device within 2 minutes of the
#: start of the pass, so 5 minutes leave more than twice that. No longer: the due syncs run one after the other,
#: and a tenant that stays closed must not hold them.
_APP_RETRY_BUDGET_S = 300.0
#: Machines whose logged-on users are read for the owner (#4911), at most; the rest keep no owner, counted.
MAX_OWNER_READS = 5000
#: Why a Defender machine's owner is empty when the Device owner switch is on (#4911), as a tag and a reason.
OWNER_NONE_SEEN = "none_seen"
OWNER_UNREAD = "unread"
OWNER_REASONS: dict[str, str] = {
    OWNER_NONE_SEEN: "no user seen by the source",
    OWNER_UNREAD: "the source's logged-on users could not be read",
}

# ── Mapping (no I/O) ──────────────────────────────────────────────────

#: Operating system (lower-cased prefix) -> (category, subcategory).
_OS_TAXONOMY: tuple[tuple[str, tuple[str, str]], ...] = (
    ("ipados", ("mobile_device", "tablet")),
    ("ios", ("mobile_device", "smartphone")),
    ("android", ("mobile_device", "smartphone")),
    ("windowsserver", ("host", "server")),
    ("windows server", ("host", "server")),
    ("windows", ("host", "workstation")),
    ("macos", ("host", "workstation")),
    ("mac os", ("host", "workstation")),
    ("linux", ("host", "server")),
    ("ubuntu", ("host", "server")),
    ("redhat", ("host", "server")),
    ("centos", ("host", "server")),
    ("debian", ("host", "server")),
    ("chrome", ("host", "laptop")),
)
#: Normalised OS family of a raw operating system name.
_OS_FAMILY: tuple[tuple[str, str], ...] = (
    ("ipados", "iPadOS"),
    ("ios", "iOS"),
    ("android", "Android"),
    ("windows", "Windows"),
    ("macos", "macOS"),
    ("mac os", "macOS"),
    ("chrome", "ChromeOS"),
    ("linux", "Linux"),
    ("ubuntu", "Linux"),
    ("redhat", "Linux"),
    ("centos", "Linux"),
    ("debian", "Linux"),
)
_UNKNOWN_DATES = ("0001-01-01", "1601-01-01")


def _text(value: Any, limit: int = 200) -> str:
    return str(value or "").strip()[:limit]


def _seen(value: Any) -> str:
    text = _text(value, 40)
    return "" if not text or text.startswith(_UNKNOWN_DATES) else text


def os_family(name: str) -> str:
    low = (name or "").strip().lower()
    for prefix, family in _OS_FAMILY:
        if low.startswith(prefix):
            return family
    return (name or "").strip()[:80]


def taxonomy(os_name: str, *, chassis: str = "", model: str = "") -> tuple[str, str]:
    low = (os_name or "").strip().lower()
    category, subcategory = "generic_asset", ""
    for prefix, pair in _OS_TAXONOMY:
        if low.startswith(prefix):
            category, subcategory = pair
            break
    if category == "host" and chassis.strip().lower() == "laptop":
        subcategory = "laptop"
    if category == "mobile_device" and "ipad" in model.lower():
        subcategory = "tablet"
    return category, subcategory


def server_from_os(subcategory: str, os_name: str, *, stated: bool = False) -> bool:
    """Whether ``server`` was read from a Linux system alone (#7380): people work on Linux computers too.

    *stated*: another fact of the source's own record shows a server (its machine type, a cloud provider).
    """
    return subcategory == "server" and not stated and os_family(os_name) == "Linux"


def _hostname_and_fqdn(name: str) -> tuple[str, str]:
    hostname, fqdn = split_host_name((name or "").strip().rstrip("."))
    return hostname[:255], fqdn[:255]


def _mac(value: Any) -> list[str]:
    text = _text(value, 64)
    if len(text) == 12 and all(c in "0123456789abcdefABCDEF" for c in text):
        text = ":".join(text[i : i + 2] for i in range(0, 12, 2))
    return [text] if text else []


def intune_device_row(device: dict[str, Any], *, include_owner: bool = False) -> dict[str, Any]:
    """An Intune managed device as an asset row with its identity keys and OS (source ``intune``)."""
    os_name = _text(device.get("operatingSystem"), 80)
    category, subcategory = taxonomy(
        os_name, chassis=_text(device.get("chassisType"), 40), model=_text(device.get("model"), 200)
    )
    tags = [f"os:{os_name.lower()}"] if os_name else []
    compliance = _text(device.get("complianceState"), 40).lower()
    if compliance:
        tags.append(f"compliance:{compliance}")
    ownership = _text(device.get("managedDeviceOwnerType"), 40).lower()
    if ownership and ownership != "unknown":
        tags.append(f"ownership:{ownership}")
    name = _text(device.get("deviceName")) or _text(device.get("id"))
    hostname, fqdn = _hostname_and_fqdn(name)
    row: dict[str, Any] = {
        "name": name,
        "category": category,
        "subcategory": subcategory,
        "server_from_os": server_from_os(subcategory, os_name),
        "tags": tags,
        "source": INTUNE,
        "external_id": _text(device.get("id")),
        "serial": _text(device.get("serialNumber")),
        "device_id": _text(device.get("azureADDeviceId")).lower(),
        "hostname": hostname,
        "fqdn": fqdn,
        "mac": _mac(device.get("wiFiMacAddress")) + _mac(device.get("ethernetMacAddress")),
        "os_family": os_family(os_name),
        "os_version": _text(device.get("osVersion"), 80),
        "last_seen": _seen(device.get("lastSyncDateTime")),
    }
    if row["device_id"] == "00000000-0000-0000-0000-000000000000":
        row["device_id"] = ""
    if repeats_own_id(INTUNE, row["external_id"], row["device_id"]):
        # #7442: Intune's own record id, not the Entra device id: that one is unknown.
        row[OWN_RECORD_ID], row["device_id"] = row["device_id"], ""
    owner = _text(device.get("userDisplayName"))
    if include_owner and owner:
        # The primary user is the device user (#5583), never an owner.
        row["device_user"] = owner
    return row


def intune_software(apps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Intune detected apps as software entries (``version`` ``unknown`` when Intune gives none).

    A Microsoft Store / MSIX app comes with its package signing certificate subject as publisher
    and its package identity as name (#4148): both are read as the readable pair
    (``software_names.normalize_software``), the reported strings kept as ``raw_vendor`` and
    ``raw_product``. A Windows app named ``<Product> version <x.y.z>`` is stored as ``<Product>``
    (#5870), its reported name kept as ``raw_product``.
    """
    from app.services.software_names import normalize_software, version_suffix

    out: dict[tuple[str, str, str], dict[str, Any]] = {}
    for app in apps:
        reported = _text(app.get("displayName"), 300)
        if not reported:
            continue
        # A name that ends with ``version <x.y.z>`` (#5870) is stored as the product; that version
        # stands in when Intune reports none.
        version = _text(app.get("version"), 100) or version_suffix(reported) or "unknown"
        named = normalize_software(_text(app.get("publisher"), 200), reported)
        vendor, product = named["vendor"][:200], named["product"][:300]
        entry: dict[str, Any] = {"vendor": vendor, "product": product, "version": version}
        if named["raw_vendor"]:
            entry["raw_vendor"] = named["raw_vendor"]
        if named["raw_product"]:
            entry["raw_product"] = named["raw_product"]
        out.setdefault((vendor.lower(), product.lower(), version.lower()), entry)
    return list(out.values())


def defender_owner(logon_users: list[dict[str, Any]], machine_id: str = "") -> str:
    """The account a machine's logged-on users name as its owner (#4911), ``""`` when none.

    Defender's ``/machines/{id}/logonusers`` lists the accounts seen on the machine over its window,
    with no count per machine: the most frequent one is the user whose most prevalent machine is this
    one, else the one seen last. Network-only logons (a share, a service) never name an owner.
    The account is written ``DOMAIN\\name`` when Defender gives the domain.
    """
    users = [
        u for u in logon_users if isinstance(u, dict) and _text(u.get("accountName")) and not u.get("isOnlyNetworkUser")
    ]
    if not users:
        return ""
    here = [u for u in users if machine_id and _text(u.get("mostPrevalentMachineId")) == machine_id]
    best = max(here or users, key=lambda u: (_seen(u.get("lastSeen")), _text(u.get("accountName"))))
    name, domain = _text(best.get("accountName")), _text(best.get("accountDomain"))
    return f"{domain}\\{name}"[:200] if domain else name


#: Defender ``healthStatus`` values of a machine that checks in but whose sensor sends no activity (#5617).
SILENT_HEALTH: frozenset[str] = frozenset(
    {"nosensordata", "impairedcommunication", "nosensordataimpairedcommunication"}
)


def _in_a_cloud(machine: Mapping[str, Any]) -> bool:
    """Whether Defender names the cloud provider that runs *machine* (``vmMetadata``, #7380).

    Microsoft's reference of the Machine resource leaves the property out: absent, it says nothing.
    """
    metadata = machine.get("vmMetadata")
    provider = _text(metadata.get("cloudProvider"), 40).lower() if isinstance(metadata, Mapping) else ""
    return provider not in ("", "none", "unknown")


def defender_machine_row(machine: dict[str, Any], *, owner: str | None = None) -> dict[str, Any]:
    """A Defender for Endpoint machine as an asset row (source ``defender``).

    Exposure, health, risk and onboarding status are tags (``exposure:``, ``health:``, ``risk:``,
    ``onboarding:``). The Machine resource has no antivirus property, so no tag gives it (#7186).
    *owner* is given only when the administrator opted in (``include_owner``, #4911): the account of
    :func:`defender_owner`, or ``""`` with the tag ``owner:none_seen`` (no user seen by the source).
    """
    os_platform = _text(machine.get("osPlatform"), 80)
    category, subcategory = taxonomy(os_platform)
    tags = [f"os:{os_platform.lower()}"] if os_platform else []
    # The endpoint protection state (#2863): health and onboarding, so a loop asking "is the EDR on
    # and reporting on this device" reads it from the inventory, never a person.
    for key, prefix in (
        ("exposureLevel", "exposure"),
        ("healthStatus", "health"),
        ("riskScore", "risk"),
        ("onboardingStatus", "onboarding"),
    ):
        value = _text(machine.get(key), 40).lower()
        if value and value != "none":
            tags.append(f"{prefix}:{value}")
    name = _text(machine.get("computerDnsName")) or _text(machine.get("id"))
    hostname, fqdn = _hostname_and_fqdn(name)
    ips = [_text(machine.get("lastIpAddress"), 64), _text(machine.get("lastExternalIpAddress"), 64)]
    version = _text(machine.get("version"), 80)
    build = machine.get("osBuild")
    row: dict[str, Any] = {
        "name": name,
        "category": category,
        "subcategory": subcategory,
        "server_from_os": server_from_os(subcategory, os_platform, stated=_in_a_cloud(machine)),
        "tags": tags,
        "source": DEFENDER,
        "external_id": _text(machine.get("id")),
        "device_id": _text(machine.get("aadDeviceId")).lower(),
        "hostname": hostname,
        "fqdn": fqdn,
        "ip": [ip for ip in ips if ip],
        "os_family": os_family(os_platform),
        "os_version": version,
        "os_build": str(build).strip()[:80] if build not in (None, "") else "",
        "last_seen": _seen(machine.get("lastSeen")),
        # #6627: tells a computer Defender recorded again from two live machines sharing a device id.
        "first_seen": _seen(machine.get("firstSeen")),
    }
    # #5617: lastSeen is a check-in; the health says whether the sensor sends activity. A sensor that
    # checks in with NoSensorData (or that cannot send) is silent: its last activity is not the check-in.
    health = _text(machine.get("healthStatus"), 40).lower()
    if health == "active":
        row["sensor_status"] = "active"
        row["sensor_active_at"] = row["last_seen"]
    elif health in SILENT_HEALTH:
        row["sensor_status"] = "silent"
    if owner:
        row["device_user"] = owner
    elif owner is not None:
        tags.append(f"owner:{OWNER_NONE_SEEN}")
    return row


def defender_software_by_machine(entries: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """The ``SoftwareInventoryByMachine`` export grouped by machine id, as software entries.

    Each entry carries the files the version is installed at (``install_path``, the export's
    ``diskPaths``, #4872), so a case keyed on one copy of a product reads that copy only.
    """
    out: dict[str, dict[tuple[str, str, str], dict[str, Any]]] = {}
    for entry in entries:
        machine = _text(entry.get("deviceId") or entry.get("machineId"))
        product = _text(entry.get("softwareName"), 300)
        if not machine or not product:
            continue
        vendor = _text(entry.get("softwareVendor"), 200)
        version = _text(entry.get("softwareVersion"), 100) or "unknown"
        item = out.setdefault(machine, {}).setdefault(
            (vendor.lower(), product.lower(), version.lower()),
            {
                "vendor": vendor,
                "product": product,
                "version": version,
            },
        )
        for path in _disk_paths(entry.get("diskPaths")):
            paths = item.setdefault("install_path", [])
            if path not in paths:
                paths.append(path)
    return {machine: list(items.values()) for machine, items in out.items()}


def _disk_paths(value: Any) -> list[str]:
    """The ``diskPaths`` of an inventory entry (#4872): a list, or a JSON-like text of one, as paths."""
    if isinstance(value, str):
        value = [p.strip().strip("'\"") for p in value.strip().strip("[]").split(",")]
    items = value if isinstance(value, (list, tuple)) else ()
    return list(dict.fromkeys(p for p in (_text(i, 300) for i in items) if p))


#: The Defender Vulnerability Management export of every device's vulnerable software (#3927), one tenant-wide read.
#: #5403: pages of 10,000 rows, each mapped then dropped, so one raw page is the most the read holds.
VULNERABILITIES_URL = f"{MDE_BASE}/machines/SoftwareVulnerabilitiesByMachine?pageSize=10000"
#: Vulnerability rows read at most; a cut export closes nothing (a device it did not reach says nothing).
MAX_VULNERABILITY_ROWS = 2_000_000


#: #5380: a KB article id as Defender writes it (``KB5034441``, or the bare number ``5034441``).
_KB_ID = re.compile(r"^(?:kb)?(\d{6,8})$", re.IGNORECASE)
#: #5380: a text that is a version and nothing else (``122.0.2365.80``, ``v1.0.1``, ``2:1.1.1w-0ubuntu1``).
_VERSION_ONLY = re.compile(r"^v?\d+(?:[.\-_+~:][0-9A-Za-z]+)+$")


def defender_fixed_version(entry: Mapping[str, Any]) -> str:
    """#5380: the fixed version of one export row: a KB id, or the update when it is a version; else ``""`` (pure).

    For third-party software Defender writes the vendor advisory's sentence in
    ``recommendedSecurityUpdate``; that text is kept as ``recommended_update`` and never read as a version.
    """
    from app.services.ctem.assets.fixed_version import parse_version

    for key in ("recommendedSecurityUpdateId", "fixingKbId", "recommendedSecurityUpdate"):
        text = _text(entry.get(key), 100)
        kb = _KB_ID.match(text)
        if kb and (key != "recommendedSecurityUpdate" or text.lower().startswith("kb")):
            return f"KB{kb.group(1)}"
    update = _text(entry.get("recommendedSecurityUpdate"), 100)
    if _VERSION_ONLY.match(update) and parse_version(update) is not None:
        return update
    return ""


def defender_cvss(value: Any) -> float | None:
    """#5380: the export's ``cvssScore`` as a CVSS base score (0 excluded, at most 10), else ``None`` (pure)."""
    if isinstance(value, bool):
        return None
    try:
        score = float(value)
    except (TypeError, ValueError):
        return None
    return score if 0 < score <= 10 else None


def defender_vulnerabilities_by_machine(
    entries: Iterable[dict[str, Any]], machines: dict[str, dict[str, Any]], *, keep_unlisted: bool = False
) -> dict[str, list[dict[str, Any]]]:
    """The ``SoftwareVulnerabilitiesByMachine`` export as findings per machine id (#3927, pure).

    *machines* maps each machine read to its asset row (its identity): every one of them is listed,
    with no finding when Defender reports none, so a clean rescan closes its cases. One finding per
    (device, CVE, software), keyed ``<deviceId>:<cveId>:<vendor>/<software>``: an upgrade that leaves
    the CVE open keeps its key and carries the new installed version. *keep_unlisted* (#5219, the
    findings reader): a device of the export missing from *machines* is kept with the name the export
    gives, never dropped; the findings never depend on which devices an inventory imported.
    """
    out: dict[str, dict[str, dict[str, Any]]] = {machine: {} for machine in machines}
    add_defender_vulnerabilities(out, entries, machines, keep_unlisted=keep_unlisted)
    return {machine: list(found.values()) for machine, found in out.items()}


def add_defender_vulnerabilities(
    out: dict[str, dict[str, dict[str, Any]]],
    entries: Iterable[dict[str, Any]],
    machines: dict[str, dict[str, Any]],
    *,
    keep_unlisted: bool = False,
) -> None:
    """#5403: the findings of *entries* (one page of the export) added to *out* in place, keyed per machine id.

    The page-by-page form of :func:`defender_vulnerabilities_by_machine`: a reader maps each page as it arrives
    and drops it, so the raw export is never held whole; a (device, CVE, software) key already added is kept.
    """
    for entry in entries:
        machine = _text(entry.get("deviceId") or entry.get("machineId"))
        cve = _text(entry.get("cveId"), 40).upper()
        product = _text(entry.get("softwareName"), 300)
        if not machine or not cve or not product:
            continue
        if machine not in out:
            if not keep_unlisted:
                continue
            out[machine] = {}
        vendor = _text(entry.get("softwareVendor"), 200)
        key = f"{machine}:{cve}:{vendor.lower()}/{product.lower()}"
        if key in out[machine]:
            continue
        row = machines.get(machine) or {}
        out[machine][key] = {
            "external_id": key,
            "cve_id": cve,
            "vendor": vendor,
            "product": product,
            "version": _text(entry.get("softwareVersion"), 100),
            "severity": _text(entry.get("vulnerabilitySeverityLevel"), 40),
            "exploitability": _text(entry.get("exploitabilityLevel"), 60),
            # #5380: the update Defender names, as it names it (a KB title, a vendor advisory's sentence).
            "recommended_update": _text(entry.get("recommendedSecurityUpdate"), 200),
            "fixed_version": defender_fixed_version(entry),
            "fix_available": entry.get("securityUpdateAvailable")
            if isinstance(entry.get("securityUpdateAvailable"), bool)
            else None,
            "cvss": defender_cvss(entry.get("cvssScore")),
            "first_seen": _seen(entry.get("firstSeenTimestamp")),
            "last_seen": _seen(entry.get("lastSeenTimestamp")),
            "device_id": machine,
            "device_name": row.get("name") or _text(entry.get("deviceName")),
            "identity_keys": [v for v in (row.get("device_id"), row.get("hostname"), row.get("fqdn")) if v],
        }


def intune_odata_filter(filters: dict[str, Any], *, now_iso: str = "") -> str:
    """The Graph ``$filter`` of an Intune read (every filter given, ANDed); empty when none."""
    parts: list[str] = []
    for key, prop in (
        ("operating_system", "operatingSystem"),
        ("compliance", "complianceState"),
        ("ownership", "managedDeviceOwnerType"),
    ):
        values = _values(filters, key)
        if values:
            parts.append("(" + " or ".join(f"{prop} eq '{_odata(v)}'" for v in values) + ")")
    if now_iso and filters.get("last_seen_days"):
        parts.append(f"lastSyncDateTime ge {now_iso}")
    return " and ".join(parts)


def defender_odata_filter(filters: dict[str, Any], *, now_iso: str = "") -> str:
    """The Defender ``$filter`` of a machines read; empty when none."""
    parts: list[str] = []
    for key, prop in (
        ("os_platform", "osPlatform"),
        ("health_status", "healthStatus"),
        ("exposure_level", "exposureLevel"),
    ):
        values = _values(filters, key)
        if values:
            parts.append("(" + " or ".join(f"{prop} eq '{_odata(v)}'" for v in values) + ")")
    if now_iso and filters.get("last_seen_days"):
        parts.append(f"lastSeen ge {now_iso}")
    return " and ".join(parts)


def _values(filters: dict[str, Any], key: str) -> list[str]:
    raw = filters.get(key)
    if raw in (None, ""):
        return []
    items = raw if isinstance(raw, list) else [raw]
    return [str(v).strip() for v in items if str(v).strip()]


def _odata(value: str) -> str:
    return value.replace("'", "''")[:100]


def missing_scope_message(source: str, status: int) -> str:
    scopes = ", ".join(REQUIRED_SCOPES.get(source, ()))
    label = "Microsoft Intune" if source == INTUNE else "Microsoft Defender for Endpoint"
    return (
        f"{label} refused the read (HTTP {status}): grant the connected Microsoft integration "
        f"the permission {scopes} and consent it, then run the source again"
    )


#: Why a source is not available, as a code the import card words in the user's language (#1251, UX round 1 B3).
REASON_NOT_CONNECTED = "not_connected"
REASON_NO_TOKEN = "no_token"  # noqa: S105 - a reason code, not a secret


def not_connected_message(source: str) -> str:
    """Why *source* cannot be read: no integration of its own provider (the import card adds where to connect it)."""
    label = "Microsoft Intune" if source == INTUNE else "Microsoft Defender"
    return f"no {label} integration is connected"


def no_token_message(source: str) -> str:
    """Why *source* cannot be read: its integration exists but holds no credential to read with."""
    label = "Microsoft Intune" if source == INTUNE else "Microsoft Defender"
    return failure(f"no token for the {label} integration: authorize it again", FailureKind.NO_CREDENTIAL)


def has_credential(integ: Any) -> bool:
    """Whether an integration row can be read with (no API call): connected, with a stored credential.

    A row created but never authorized, or disconnected, is not a readable source (#1251, UX round 1 B1).
    """
    if getattr(integ, "status", "") != "connected":
        return False
    return any(
        getattr(integ, field, None)
        for field in ("access_token_enc", "refresh_token_enc", "api_key_enc", "client_secret_enc", "extra_config_enc")
    )


# ── Connection (I/O) ──────────────────────────────────────────────────


async def _integration(db: Any, user_id: str, provider: str) -> Any:
    """The administrator's own integration of *provider*, else a company-managed one they may use."""
    import uuid

    from sqlalchemy import case, select

    from app.api.v1.helpers import integration_visible_filter
    from app.models.integration import Integration

    result = await db.execute(
        select(Integration)
        .where(Integration.provider == provider, await integration_visible_filter(db, user_id))
        .order_by(case((Integration.user_id == uuid.UUID(str(user_id)), 0), else_=1), Integration.created_at)
        .limit(1)
    )
    return result.scalars().first()


async def access_token(db: Any, user_id: str, source: str) -> tuple[str | None, str]:
    """A bearer token for *source* (Graph for Intune, Defender for Endpoint for Defender), or the reason."""
    from app.services import integration_tools as it

    provider = INTUNE if source == INTUNE else DEFENDER
    integ = await _integration(db, user_id, provider)
    if integ is None:
        return None, not_connected_message(source)
    token = await it._get_token(db, str(integ.id), provider, user_id=user_id)
    if not token:
        return None, no_token_message(source)
    if source == INTUNE:
        return token, ""
    return await mde_token(token, str(integ.id))


async def mde_token(token: str, integration_id: str) -> tuple[str | None, str]:
    """A Defender for Endpoint bearer from a Defender integration's stored credential, or the reason (#5219).

    The credential is the delegated marker (an OAuth integration: its consent is exchanged for the ``.default``
    scope of the Defender for Endpoint API) or the app credentials (``tenant||client_id||secret``).
    """
    from app.integrations.providers.entra_delegated_tokens import acquire_delegated_token

    label = "Microsoft Defender"
    if token == "__oauth__":  # noqa: S105 - the delegated marker of integration_tools, not a secret
        mde = await acquire_delegated_token(integration_id, MDE_SCOPE)
        return (
            (mde, "")
            if mde
            else (None, failure(f"no token for the {label} integration: authorize it again", FailureKind.NO_CREDENTIAL))
        )
    from app.integrations.providers import defender as mde_provider

    tenant, client_id, secret = mde_provider._parse_token(token)
    mde = await mde_provider._get_token(tenant, client_id, secret, MDE_SCOPE)
    return (
        (mde, "")
        if mde
        else (
            None,
            failure(f"no token for the {label} integration: check its app registration", FailureKind.NO_CREDENTIAL),
        )
    )


async def connection_status(db: Any, user_id: str, source: str) -> tuple[bool, str, str]:
    """Whether *source* has an integration this administrator may read with (no API call).

    Answers ``(available, reason, reason_code)``; the code is one of ``not_connected`` and ``no_token``.
    """
    provider = INTUNE if source == INTUNE else DEFENDER
    integ = await _integration(db, user_id, provider)
    if integ is None:
        return False, not_connected_message(source), REASON_NOT_CONNECTED
    if not has_credential(integ):
        return False, no_token_message(source), REASON_NO_TOKEN
    return True, "", ""


# ── Reading (I/O) ─────────────────────────────────────────────────────


@dataclass
class EndpointRead:
    """What an endpoint source answered: rows, the software of each row, counts and the error that stopped it."""

    rows: list[dict[str, Any]] = field(default_factory=list)
    software: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    total: int | None = None
    truncated: bool = False
    error: str | None = None
    software_rows: int = 0
    software_cut: int = 0
    #: Devices whose software could not be read (a failed per-device read, a partial inventory):
    #: their stored software is kept, never taken for "no software".
    software_unread: set[str] = field(default_factory=set)
    #: The first reason a software read failed (said in the run status, never a silent zero).
    software_error: str = ""
    # #5219: no findings field: the findings reader of ``ctem_scanner_findings`` reads the vulnerabilities, apart.
    #: Machines whose logged-on users could not be read for the owner (#4911): no owner, tag ``owner:unread``.
    owner_unread: set[str] = field(default_factory=set)
    #: The first reason an owner read failed (a missing ``User.Read.All``), "" when none did.
    owner_error: str = ""
    #: Why an owner is empty, by machine id, when the switch is on (``OWNER_REASONS`` values).
    owner_reasons: dict[str, str] = field(default_factory=dict)


async def _get_json(client: Any, url: str, headers: dict[str, str], source: str) -> tuple[dict[str, Any] | None, str]:
    """GET *url*, waiting out 429 and 503 with Retry-After (bounded); answers (json, error)."""
    for attempt in range(_RETRIES + 1):
        resp = await client.get(url, headers=headers)
        if resp.status_code in (429, 503):
            if attempt >= _RETRIES:
                # Still throttled after every wait: said as such, so a caller can read it again later.
                return None, failure(f"{source}: {_THROTTLED}", FailureKind.THROTTLED)
            try:
                wait = float(resp.headers.get("Retry-After") or 2**attempt)
            except ValueError:
                wait = float(2**attempt)
            await asyncio.sleep(min(max(wait, 0.5), _MAX_WAIT_S))
            continue
        if resp.status_code in (401, 403):
            return None, missing_scope_message(source, resp.status_code)
        if resp.status_code >= 400:
            detail = _error_detail(resp)
            text = f"{source}: HTTP {resp.status_code}" + (f" ({detail})" if detail else "")
            return None, failure(text, resp.status_code)
        return resp.json(), ""
    return None, failure(f"{source}: {_THROTTLED}", FailureKind.THROTTLED)


def _error_detail(resp: Any) -> str:
    """The API's own error message (Graph and Defender: ``error.message``), cut short; "" when none."""
    try:
        body = resp.json()
    except Exception:  # not JSON: the status says enough
        return ""
    error = body.get("error") if isinstance(body, dict) else None
    message = error.get("message") if isinstance(error, dict) else None
    return _text(message, 160)


#: The answer of a read whose next page link points at a page it already read (#5216): it would never end.
PAGE_LOOP = "the next page link repeats a page already read"


async def _paged(
    client: Any, url: str, headers: dict[str, str], source: str, limit: int, *, phase: str = ""
) -> tuple[list[dict[str, Any]], bool, str]:
    """Every page of *url* (``limit`` items at most); *phase* names the read in the import's progress (#5216).

    A next link already followed ends the read with an error instead of reading the same pages forever.
    """
    from app.services import import_progress

    items: list[dict[str, Any]] = []
    next_url: str | None = url
    followed: set[str] = set()
    while next_url:
        if next_url in followed:
            return items, False, f"{source}: {PAGE_LOOP}"
        followed.add(next_url)
        data, err = await _get_json(client, next_url, headers, source)
        if err or data is None:
            return items, False, err or f"{source}: no answer"
        page = [v for v in data.get("value") or [] if isinstance(v, dict)]
        items.extend(page)
        if phase:
            import_progress.page(phase, len(page))
        if len(items) >= limit:
            return items[:limit], bool(data.get("@odata.nextLink")) or len(items) > limit, ""
        next_url = data.get("@odata.nextLink")
    return items, False, ""


class PageError(Exception):
    """#5403: a page of a streamed read that failed, or a next link already followed; its message is the reason."""


async def each_page(client: Any, url: str, headers: dict[str, str], source: str) -> AsyncIterator[list[dict[str, Any]]]:
    """#5403: each page of *url* in turn, never every page at once; raises :class:`PageError` on a failed page.

    The streamed form of :func:`_paged` for an export too large to hold (Defender's vulnerability export of a
    large tenant): the caller maps one page and drops it before the next is asked for.
    """
    next_url: str | None = url
    followed: set[str] = set()
    while next_url:
        if next_url in followed:
            raise PageError(f"{source}: {PAGE_LOOP}")
        followed.add(next_url)
        data, err = await _get_json(client, next_url, headers, source)
        if err or data is None:
            raise PageError(err or f"{source}: no answer")
        next_url = data.get("@odata.nextLink")
        page = [v for v in data.get("value") or [] if isinstance(v, dict)]
        del data
        yield page
        del page  # the page is the caller's until the next one: never two raw pages held


def _since(filters: dict[str, Any]) -> str:
    from datetime import UTC, datetime, timedelta

    try:
        days = int(filters.get("last_seen_days") or 0)
    except (TypeError, ValueError):
        days = 0
    if days <= 0:
        return ""
    return (datetime.now(UTC) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


async def read_intune(token: str, filters: dict[str, Any], *, limit: int, client: Any = None) -> EndpointRead:
    """Managed devices and their detected apps, paged (``limit`` devices at most)."""
    from urllib.parse import quote

    from app.core.egress import egress_client

    result = EndpointRead()
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    query = f"$top={_PAGE}"
    odata = intune_odata_filter(filters, now_iso=_since(filters))
    if odata:
        query += f"&$filter={quote(odata)}"
    own = client is None
    http = client or egress_client(timeout=60)
    try:
        if own:
            http = await http.__aenter__()
        devices, cut, err = await _paged(
            http, f"{GRAPH_BASE}/deviceManagement/managedDevices?{query}", headers, INTUNE, limit, phase="devices"
        )
        if err:
            result.error = err
            return result
        include_owner = bool(filters.get("include_owner"))
        result.rows = [intune_device_row(d, include_owner=include_owner) for d in devices]
        result.total, result.truncated = len(devices), cut
        sem = asyncio.Semaphore(_APP_CONCURRENCY)
        throttled: deque[dict[str, Any]] = deque()

        def unread(row: dict[str, Any], reason: str) -> None:
            logger.info("Intune detected apps of %s unreadable: %s", row["external_id"], reason)
            result.software_unread.add(row["external_id"])
            result.software_error = result.software_error or reason

        async def apps_of(row: dict[str, Any]) -> None:
            async with sem:
                url = f"{GRAPH_BETA}/deviceManagement/managedDevices/{row['external_id']}/detectedApps"
                apps, app_cut, app_err = await _paged(http, url, headers, INTUNE, MAX_APPS_PER_DEVICE, phase="software")
            if kind_of(app_err) is FailureKind.THROTTLED:
                # Read again at the end of the run, slower, instead of keeping
                # its old software (95 devices left unread on a tenant, 24 Nov 2026).
                throttled.append(row)
                return
            if app_err:
                unread(row, app_err)
                return
            software = intune_software(apps)
            result.software[row["external_id"]] = software
            result.software_rows += len(software)
            result.software_cut += int(app_cut)

        await asyncio.gather(*(apps_of(r) for r in result.rows if r["external_id"]))
        if throttled:
            logger.info("Intune: reading the detected apps of %d throttled devices again", len(throttled))
            deadline = time.monotonic() + _APP_RETRY_BUDGET_S

            async def read_again() -> None:
                # #6836: a device throttled again goes back to the end of the queue: the pass starts while the
                # tenant is still closed, and one try each left its first devices unread on every run.
                while throttled and time.monotonic() < deadline:
                    await apps_of(throttled.popleft())

            await asyncio.gather(*(read_again() for _ in range(_APP_RETRY_CONCURRENCY)))
            for row in throttled:
                unread(row, failure(f"{INTUNE}: {_THROTTLED}", FailureKind.THROTTLED))
        return result
    except Exception as exc:  # reported, never guessed
        logger.warning("Intune read failed: %s", format_exception_message(exc))
        result.error = failure(f"{INTUNE}: {type(exc).__name__}", exc)
        return result
    finally:
        if own:
            await http.__aexit__(None, None, None)


async def _read_owners(
    http: Any, headers: dict[str, str], machines: list[dict[str, Any]], result: EndpointRead
) -> None:
    """Each machine's row with its owner from its logged-on users (#4911): bounded, parallel, never failing.

    One ``logonusers`` call per machine, :data:`MAX_OWNER_READS` machines at most, :data:`_APP_CONCURRENCY`
    at a time. A failed read (a missing ``User.Read.All``, a throttle) leaves that owner empty, tags the
    row ``owner:unread`` and is counted in ``owner_unread``; the sync goes on.
    """
    from app.services import import_progress

    sem = asyncio.Semaphore(_APP_CONCURRENCY)
    owners: dict[str, str] = {}

    async def owner_of(machine_id: str) -> None:
        async with sem:
            data, err = await _get_json(http, f"{MDE_BASE}/machines/{machine_id}/logonusers", headers, DEFENDER)
        import_progress.page("owners", 1)
        if err or data is None:
            result.owner_unread.add(machine_id)
            result.owner_error = result.owner_error or err or f"{DEFENDER}: no answer"
            return
        owners[machine_id] = defender_owner([u for u in data.get("value") or [] if isinstance(u, dict)], machine_id)

    ids = [_text(m.get("id")) for m in machines if _text(m.get("id"))]
    result.owner_unread.update(ids[MAX_OWNER_READS:])
    await asyncio.gather(*(owner_of(i) for i in ids[:MAX_OWNER_READS]))
    if result.owner_unread:
        logger.info("Defender owners of %d machines unread: %s", len(result.owner_unread), result.owner_error)
        result.owner_error = result.owner_error or f"{DEFENDER}: owners read for {MAX_OWNER_READS} machines at most"
    rows: list[dict[str, Any]] = []
    for machine in machines:
        machine_id = _text(machine.get("id"))
        if machine_id in result.owner_unread or not machine_id:
            row = defender_machine_row(machine)
            row["tags"].append(f"owner:{OWNER_UNREAD}")
            result.owner_reasons[machine_id] = OWNER_REASONS[OWNER_UNREAD]
        else:
            row = defender_machine_row(machine, owner=owners.get(machine_id, ""))
            if not row.get("device_user"):
                result.owner_reasons[machine_id] = OWNER_REASONS[OWNER_NONE_SEEN]
        rows.append(row)
    result.rows = rows


async def read_defender(token: str, filters: dict[str, Any], *, limit: int, client: Any = None) -> EndpointRead:
    """Machines and the tenant's software inventory export, paged (``limit`` machines at most).

    With ``include_owner`` (#4911, opt-in as for Intune) each machine's owner is read from its logged-on users.
    """
    from urllib.parse import quote

    from app.core.egress import egress_client

    result = EndpointRead()
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    query = ""
    odata = defender_odata_filter(filters, now_iso=_since(filters))
    if odata:
        query = f"?$filter={quote(odata)}"
    own = client is None
    http = client or egress_client(timeout=120)
    try:
        if own:
            http = await http.__aenter__()
        machines, cut, err = await _paged(
            http, f"{MDE_BASE}/machines{query}", headers, DEFENDER, limit, phase="devices"
        )
        if err:
            result.error = err
            return result
        if bool(filters.get("include_owner")):
            await _read_owners(http, headers, machines, result)
        else:
            result.rows = [defender_machine_row(m) for m in machines]
        result.total, result.truncated = len(machines), cut
        wanted = {r["external_id"] for r in result.rows}
        inventory, _cut, inv_err = await _paged(
            http,
            f"{MDE_BASE}/machines/SoftwareInventoryByMachine?pageSize=50000",
            headers,
            DEFENDER,
            2_000_000,
            phase="software",
        )
        if inv_err:
            # Machines without software still sync; the error names the missing permission.
            # A failed or partial inventory says nothing about the machines it did not reach.
            logger.info("Defender software inventory unreadable: %s", inv_err)
            result.error = None
            result.software_unread = set(wanted)
            result.software_error = inv_err
        else:
            by_machine = defender_software_by_machine(inventory)
            for machine_id, software in by_machine.items():
                if machine_id in wanted:
                    result.software[machine_id] = software
                    result.software_rows += len(software)
        # #5219: no vulnerability read here: the findings reader (ctem_scanner_findings) owns it.
        return result
    except Exception as exc:
        logger.warning("Defender read failed: %s", format_exception_message(exc))
        result.error = failure(f"{DEFENDER}: {type(exc).__name__}", exc)
        return result
    finally:
        if own:
            await http.__aexit__(None, None, None)


#: The fixed values of the endpoint filters (the APIs' own enumerations, #1251).
FILTER_VALUES: dict[str, dict[str, tuple[str, ...]]] = {
    INTUNE: {
        "operating_system": ("Windows", "macOS", "iOS", "iPadOS", "Android", "Linux"),
        "compliance": ("compliant", "noncompliant", "inGracePeriod", "conflict", "error", "unknown"),
        "ownership": ("company", "personal"),
        "last_seen_days": ("7", "30", "90"),
        "include_owner": ("true",),
    },
    DEFENDER: {
        "os_platform": (
            "Windows11",
            "Windows10",
            "WindowsServer2022",
            "WindowsServer2019",
            "macOS",
            "Linux",
            "iOS",
            "Android",
        ),
        "health_status": ("Active", "Inactive", "ImpairedCommunication", "NoSensorData"),
        "exposure_level": ("High", "Medium", "Low", "None"),
        "last_seen_days": ("7", "30", "90"),
        "include_owner": ("true",),
    },
}


class _MicrosoftReader(CredentialReader):
    async def connection(self, db: AsyncSession, user_id: str, source: str) -> tuple[bool, str, str]:
        return await connection_status(db, user_id, source)

    async def credential(self, db: AsyncSession, user_id: str, source: str) -> tuple[str | None, str]:
        return await access_token(db, user_id, source)

    async def assets(self, token: str, source: str, filters: dict[str, Any]) -> DevicesRead:
        reader = read_intune if source == INTUNE else read_defender
        return await reader(token, filters, limit=READ_ALL)

    def filter_values(self, source: str) -> Mapping[str, tuple[str, ...]]:
        return FILTER_VALUES[source]


READER = _MicrosoftReader("device")
