# SPDX-License-Identifier: Apache-2.0

"""What the evidence of a signal says: its CVE, its products, their fixes and the versions that run."""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Iterable, Mapping
from typing import Any

from app.services.ctem.assets import fixed_version, version_verdict
from app.services.ctem.core.folded_text import fold

logger = logging.getLogger(__name__)


#: A CVE id anywhere in a text (#2558): a vulnerability patch case keys on it whatever the subject spelling.
CVE_ID = re.compile(r"\bCVE-\d{4}-\d{4,}\b", re.IGNORECASE)


#: The decision key set (ISO 8601) on a case signal its source closed, removed when the source reopens it (#6580).
CLOSED_AT_SOURCE = "closed_at_source"


def closed_at_source(signal: Any) -> bool:
    """Whether the source of *signal* closed it and did not reopen it since (pure)."""
    decision = getattr(signal, "decision", None)
    return isinstance(decision, dict) and bool(decision.get(CLOSED_AT_SOURCE))


PRODUCT_KEYS: tuple[str, ...] = ("products", "software")


#: Most products or platforms a case keeps a fix for (the evidence is source data, bounded). #6721: a Windows advisory
#: names more than 20 releases; past the bound the releases the devices run are kept first, the rest is logged.
MAX_FIXED_PLATFORMS = 64


#: Most running versions kept per product of a ``fixes`` entry (#2883).
MAX_FIX_RUNNING_VERSIONS = 20


#: Most release lines a case keeps a fix for per product (#3954); #6721: every build line of Windows fits.
MAX_FIX_LINES = 32


#: ``macOS 0 (<27.2)``: an entry of ``evidence.software_versions`` with the range its bracket closes.
_BRACKETED_RANGE = re.compile(r"(.+?)\s*[(\[]\s*(<[^()\[\]]+?)\s*[)\]]?\s*$")


def signal_cve(signal: Any) -> str:
    """The CVE id a signal is about, upper case, empty when none (#2558).

    Read from the evidence's ``cve`` first, then the subject reference and label.
    """
    evidence = getattr(signal, "evidence", None)
    evidence = evidence if isinstance(evidence, dict) else {}
    for value in (evidence.get("cve"), getattr(signal, "subject_ref", None), getattr(signal, "subject_label", None)):
        found = CVE_ID.search(value) if isinstance(value, str) else None
        if found:
            return found.group(0).upper()
    return ""


def evidence_values(evidence: dict[str, Any], keys: tuple[str, ...]) -> list[str]:
    """The folded, non-empty strings an evidence holds under *keys* (a string or a list each), in order."""
    values: list[str] = []
    for name in keys:
        raw = evidence.get(name)
        for item in raw if isinstance(raw, list) else [raw]:
            folded = fold(item) if isinstance(item, str) else ""
            if folded:
                values.append(folded)
    return list(dict.fromkeys(values))


def _run_first[T](entries: list[T], fixes: Callable[[T], Iterable[str]], running: set[Any], most: int) -> list[T]:
    """At most *most* of *entries*, those with a fix on a build line of *running* first, their order kept (#6721)."""
    if len(entries) <= most:
        return entries
    order = sorted(
        range(len(entries)), key=lambda i: not any(version_verdict.build_line(f) in running for f in fixes(entries[i]))
    )
    return [entries[i] for i in sorted(order[:most])]


def signal_fixes_of(evidence: Any, runs: Iterable[str] = ()) -> list[dict[str, Any]]:
    """The ``fixes`` facts of a signal's evidence, cleaned and bounded (#2883, pure).

    Each entry is ``{product, fixed_version, running_versions}``: the version that fixes the
    CVE on that product and the versions the organization runs. A product fixed on several
    release lines (Node.js ``22.23.4``, ``24.22.1``, ``26.12.1``) keeps one entry per line
    (#3954, :func:`ctem_version_verdict.release_lines`); two entries on one line keep the higher
    fixed version and every running version. An entry without a product or a fixed version is
    dropped; nothing is read from free text.

    #6721: past :data:`MAX_FIXED_PLATFORMS` products (or :data:`MAX_FIX_LINES` lines of one), the releases a device
    runs are kept first: the system builds of *runs* and of the entries' own running versions. What is left out is
    logged.
    """
    from app.services.inventory import systems

    raw = evidence.get("fixes") if isinstance(evidence, dict) else None
    if isinstance(raw, dict):
        # #5928: ``{product: version}`` (or ``{product: [version, ...]}``), the shape a recorded signal may carry.
        raw = [
            {"product": product, "fixed_version": version}
            for product, value in raw.items()
            for version in (value if isinstance(value, list) else [value])
            if isinstance(product, str) and isinstance(version, (str, int, float))
        ]
    by_product: dict[str, list[dict[str, Any]]] = {}
    for entry in raw if isinstance(raw, list) else ():
        if not isinstance(entry, dict):
            continue
        product = " ".join(str(entry.get("product") or "").split())[:80]
        fixed = str(entry.get("fixed_version") or "").strip()[:100]
        if not product or not fixed:
            continue
        running_raw = entry.get("running_versions")
        running = [
            str(v).strip()[:100]
            for v in (running_raw if isinstance(running_raw, list) else [running_raw])
            if isinstance(v, (str, int, float)) and str(v).strip()
        ]
        # #6694: every name of a system (``mac_os``, ``Apple macOS``) is one product, written as first named.
        product_key = (systems.bare(product) or product).casefold()
        held = by_product.get(product_key)
        if held is None:
            held = by_product[product_key] = []
        held.append(
            {"product": held[0]["product"] if held else product, "fixed_version": fixed, "running_versions": running}
        )
    out: list[dict[str, Any]] = []
    running_lines = {
        line
        for v in (*runs, *(v for entries in by_product.values() for e in entries for v in e["running_versions"]))
        if (line := version_verdict.build_line(v)) is not None
    }
    kept_products = _run_first(
        list(by_product.items()), lambda item: (e["fixed_version"] for e in item[1]), running_lines, MAX_FIXED_PLATFORMS
    )
    if len(kept_products) < len(by_product):
        names = {key for key, _entries in kept_products}
        left = [entries[0]["product"] for key, entries in by_product.items() if key not in names]
        logger.info(
            "CTEM fixes: %d products past the %d kept: %s", len(left), MAX_FIXED_PLATFORMS, ", ".join(left[:20])
        )
    for _key, entries in kept_products:
        versions = [e["fixed_version"] for e in entries]
        lines = version_verdict.release_lines(versions)
        if systems.bare(entries[0]["product"]):
            # #6694: the release line of an operating system is its first number.
            lines.update({v: line for v in versions if (line := version_verdict.system_line(v)) is not None})
        per_line: dict[Any, dict[str, Any]] = {}
        for entry in entries:
            fix_line = lines[entry["fixed_version"]]
            kept = per_line.get(fix_line)
            if kept is None:
                per_line[fix_line] = dict(entry)
                continue
            if (fixed_version.compare_versions(entry["fixed_version"], kept["fixed_version"]) or 0) > 0:
                kept["fixed_version"] = entry["fixed_version"]
            kept["running_versions"] = [*kept["running_versions"], *entry["running_versions"]]
        kept_lines = _run_first(list(per_line.values()), lambda e: (e["fixed_version"],), running_lines, MAX_FIX_LINES)
        if len(kept_lines) < len(per_line):
            left_out = len(per_line) - len(kept_lines)
            logger.info(
                "CTEM fixes: %d release lines of %s past the %d kept", left_out, entries[0]["product"], MAX_FIX_LINES
            )
        ordered = sorted(
            kept_lines,
            key=lambda e: (
                fixed_version.parse_version(e["fixed_version"]) is None,
                fixed_version.parse_version(e["fixed_version"]) or (),
            ),
        )
        for entry in ordered:
            entry["running_versions"] = list(dict.fromkeys(entry["running_versions"]))[:MAX_FIX_RUNNING_VERSIONS]
            out.append(entry)
    return out


def signal_running_version(evidence: Any) -> str | None:
    """The running version(s) a signal's evidence reports, joined, else ``None`` (#2755, pure).

    Read from ``running_version`` and ``installed_version`` (a string or a list each), and from
    the ``running_versions`` of each ``fixes`` entry (#2883) when every product it names carries
    them: a product without its running version leaves the signal unverified.
    """

    if not isinstance(evidence, dict):
        return None
    values: list[Any] = []
    for name in ("running_version", "installed_version"):
        raw = evidence.get(name)
        values.extend(raw if isinstance(raw, list) else [raw])
    fixes = signal_fixes_of(evidence)
    if fixes and all(f["running_versions"] for f in fixes):
        values.extend(v for f in fixes for v in f["running_versions"])
    found = list(dict.fromkeys(str(v).strip() for v in values if isinstance(v, (str, int, float)) and str(v).strip()))
    return ", ".join(found)[:200] or None


def signal_ranges(signal: Any) -> list[tuple[str, str]]:
    """#6750: the ``(name, version)`` of the affected ranges of a signal's CVE (pure).

    Those the scope gate decided on, else the evidence's.
    """
    decision = getattr(signal, "decision", None)
    reconcile = decision.get("reconcile") if isinstance(decision, Mapping) else None
    kept = (reconcile.get("affected_ranges") if isinstance(reconcile, Mapping) else None) or ()
    found = [(str(p[0]), str(p[1])) for p in kept if isinstance(p, (list, tuple)) and len(p) == 2]
    evidence = getattr(signal, "evidence", None)
    return found or evidence_ranges(dict(evidence) if isinstance(evidence, Mapping) else {})


def evidence_ranges(evidence: dict[str, Any]) -> list[tuple[str, str]]:
    """#6750: the ``(name, version)`` of the affected ranges ``evidence.software_versions`` lists (pure)."""
    listed = evidence.get("software_versions")
    entries = listed if isinstance(listed, (list, tuple)) else ()
    total = evidence.get("software_versions_total")
    if isinstance(total, int) and total > len(entries):
        # A cut list may leave out the range a version is in: it states none.
        return []
    read = (_BRACKETED_RANGE.match(entry) for entry in entries if isinstance(entry, str))
    return list(dict.fromkeys((m[1].strip(), m[2].strip()) for m in read if m))


def affected_package(evidence: object) -> str:
    """The package a dependency alert names (its ``affected_package``), empty when none (#3485, pure)."""
    raw = evidence.get("affected_package") if isinstance(evidence, Mapping) else None
    return " ".join(raw.split()) if isinstance(raw, str) else ""


def plain_name(value: object) -> str:
    """*value* stripped when it is a plain product name, ``""`` for a composite reference (#2755).

    A reference that joins parts with ``:`` (``host-1:thunderbird:115.10.1:CVE-...``, a CPE)
    or names a CVE is not a product name.
    """
    text = " ".join(str(value or "").split()) if isinstance(value, str) else ""
    if not text or ":" in text or CVE_ID.search(text):
        return ""
    return text


def signal_products(signal: Any) -> list[str]:
    """Every product name a signal reports, as written, each once (#5928, pure).

    The plain ``software`` / ``products`` values, the products its ``fixes`` name, then a software
    subject's plain name: the products a patch case must compare before the inventory may close it.
    """
    evidence = getattr(signal, "evidence", None)
    evidence = evidence if isinstance(evidence, dict) else {}
    found: list[str] = []
    for name in PRODUCT_KEYS:
        raw = evidence.get(name)
        found += [p for item in (raw if isinstance(raw, list) else [raw]) if (p := plain_name(item))]
    found += [f["product"] for f in signal_fixes_of(evidence)]
    if getattr(signal, "subject_kind", None) == "software" and (p := plain_name(getattr(signal, "subject_ref", None))):
        found.append(p)
    folded: dict[str, str] = {}
    for product in found:
        folded.setdefault(fold(product), product)
    return list(folded.values())
