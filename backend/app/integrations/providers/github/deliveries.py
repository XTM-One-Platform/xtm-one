# SPDX-License-Identifier: Apache-2.0

"""The GitHub webhook deliveries as CTEM signals: a Dependabot, secret scanning or code scanning alert, an advisory.

``ctem_signal_listeners`` holds the table of the events and records; this module reads the payload, and closes what a
closed alert opened (#2436, #4207).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from app.services.ctem.cases import source_events
from app.services.ctem.signals import signal_listeners as listeners
from app.services.ctem.signals.deliveries import SourceDeliveries

from . import dependabot_close_guard as guard

if TYPE_CHECKING:
    from app.services.ctem.signals.listener import Listener

#: The Dependabot alert deliveries that close the members the alert's signal holds on its case.
DEPENDABOT_CLOSING_EVENTS: tuple[str, ...] = (
    "dependabot_alert.fixed",
    "dependabot_alert.dismissed",
    "dependabot_alert.auto_dismissed",
)
#: #2436: the secret and code scanning alert deliveries that close the members the alert's signal holds.
SECRET_SCANNING_CLOSING_EVENTS: tuple[str, ...] = ("secret_scanning_alert.resolved",)
CODE_SCANNING_CLOSING_EVENTS: tuple[str, ...] = ("code_scanning_alert.fixed", "code_scanning_alert.closed_by_user")
#: #4363: the GitHub deliveries that reopen an alert a closing delivery closed: its closed members reopen.
DEPENDABOT_REOPENING_EVENTS: tuple[str, ...] = (
    "dependabot_alert.reopened",
    "dependabot_alert.auto_reopened",
    "dependabot_alert.reintroduced",
)
SCANNING_REOPENING_EVENTS: tuple[str, ...] = (
    "secret_scanning_alert.reopened",
    "code_scanning_alert.reopened",
    "code_scanning_alert.reopened_by_user",
)


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def _dependabot_parts(payload: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    alert = payload.get("alert")
    repository = payload.get("repository")
    return (alert if isinstance(alert, dict) else {}), (repository if isinstance(repository, dict) else {})


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def dependabot_alert_id(payload: Mapping[str, Any]) -> str:
    """The dedupe id of a Dependabot alert: ``<repository id>:<alert number>``, ``""`` when either is missing.

    Alert numbers restart in every repository, so the repository id is part of the key.
    """
    alert, repository = _dependabot_parts(payload)
    number, repo_id = alert.get("number"), repository.get("id")
    if number in (None, "") or repo_id in (None, ""):
        return ""
    return f"{repo_id}:{number}"


def dependabot_signal_name(package: object, repository: object, *, cve_id: object = "", ghsa_id: object = "") -> str:
    """The name a Dependabot alert's signal reads under (pure).

    ``<advisory>: <package> in <repository>``: the CVE id when the alert has one, else its GHSA
    id, else no prefix; the repository by its name, its owner left out. Two alerts on one
    package in two repositories, or two advisories on one package, never read the same.
    ``""`` when the alert names no package.
    """
    name = _text(package)
    if not name:
        return ""
    repo = _text(repository).rsplit("/", 1)[-1].strip()
    name = f"{name} in {repo}" if repo else name
    advisory = _text(cve_id).upper() or _text(ghsa_id)
    return f"{advisory}: {name}" if advisory else name


def _score_number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        return None
    try:
        number = float(value)
    except ValueError:
        return None
    return number if number > 0 else None


def _vector_version(entry: Mapping[str, Any]) -> str | None:
    """The CVSS major version a ``vector_string`` names (``CVSS:3.1/...`` is ``3``), else ``None``."""
    vector = _text(entry.get("vector_string"))
    if vector.upper().startswith("CVSS:"):
        major = vector[5:].split(".", 1)[0].split("/", 1)[0].strip()
        return major if major.isdigit() else None
    return None


def dependabot_cvss_scored(advisory: Mapping[str, Any]) -> tuple[float, str | None] | None:
    """The CVSS base score of an advisory and its major version (``4``, ``3``), ``None`` when unscored (#4442, pure).

    ``cvss_severities`` v4 first, then v3, then the legacy ``cvss`` (its version read from its vector);
    GitHub writes a score of 0 when the advisory is not scored in a version, read as none.
    """
    severities = _dict(advisory.get("cvss_severities"))
    for entry, version in (
        (_dict(severities.get("cvss_v4")), "4"),
        (_dict(severities.get("cvss_v3")), "3"),
        (_dict(advisory.get("cvss")), None),
    ):
        score = _score_number(entry.get("score"))
        if score is not None:
            return score, version or _vector_version(entry)
    return None


def dependabot_cvss(advisory: Mapping[str, Any]) -> float | None:
    """The CVSS base score of a Dependabot alert's advisory, ``None`` when it gives none (#4362, pure)."""
    scored = dependabot_cvss_scored(advisory)
    return scored[0] if scored else None


def dependabot_epss(advisory: Mapping[str, Any]) -> float | None:
    """The EPSS probability (0 to 1) of a Dependabot alert's advisory, ``None`` when GitHub gives none (#4362, pure)."""
    raw = advisory.get("epss")
    entries = raw if isinstance(raw, list) else [raw]
    for entry in entries:
        score = _score_number(_dict(entry).get("percentage"))
        if score is not None and score <= 1:
            return score
    return None


def advisory_score_evidence(advisory: Mapping[str, Any]) -> dict[str, Any]:
    """The evidence score keys an advisory gives (#4362, #4442, pure): CVSS, its version, EPSS.

    Read from a Dependabot alert's ``security_advisory`` or from GitHub's global advisory
    (``GET /advisories/{ghsa_id}``), which share these fields; a score it does not give is left out.
    """
    out: dict[str, Any] = {}
    scored = dependabot_cvss_scored(advisory)
    if scored is not None:
        out["cvss_base_score"] = scored[0]
        if scored[1]:
            out["cvss_version"] = scored[1]
    epss = dependabot_epss(advisory)
    if epss is not None:
        out["epss"] = epss
    return out


def dependabot_signal(row: Listener, payload: Mapping[str, Any]) -> dict[str, Any] | None:
    """A GitHub Dependabot alert as a path 3 signal on its repository (#1331, slice 2).

    The repository's full name, its id and its identity key (``github.com:repository:<id>``,
    the key the GitHub asset source writes) go to ``evidence.assets``, so the scope gate
    resolves the signal to the repository asset. The package, the vulnerable range and the
    first patched version come from the alert; nothing is written back to GitHub.
    """
    from app.integrations.providers.github.code_host import GITHUB_HOST
    from app.services.inventory.connectors.code import repository_key

    alert, repository = _dependabot_parts(payload)
    external_id = dependabot_alert_id(payload)
    if not external_id:
        return None
    dependency = _dict(alert.get("dependency"))
    package = _dict(dependency.get("package"))
    advisory = _dict(alert.get("security_advisory"))
    vulnerability = _dict(alert.get("security_vulnerability"))
    patched = _dict(vulnerability.get("first_patched_version"))
    name = _text(package.get("name"))
    full_name = _text(repository.get("full_name"))
    evidence: dict[str, Any] = {"event": f"dependabot_alert.{_text(payload.get('action'))}"}
    facts = {
        "affected_package": name,
        "ecosystem": _text(package.get("ecosystem")),
        "manifest_path": _text(dependency.get("manifest_path")),
        "scope": _text(dependency.get("scope")),
        "vulnerable_range": _text(vulnerability.get("vulnerable_version_range")),
        "severity": _text(vulnerability.get("severity") or advisory.get("severity")).lower(),
        "ghsa_id": _text(advisory.get("ghsa_id")),
        "cve_id": _text(advisory.get("cve_id")),
        "summary": _text(advisory.get("summary"))[:300],
        "repository": full_name,
        "alert_url": _text(alert.get("html_url")),
    }
    evidence.update({k: v for k, v in facts.items() if v})
    # #4362: the advisory's own scores, read by the case when OpenCTI holds none for the CVE; #4442: with
    # the CVSS version the score comes from.
    evidence.update(advisory_score_evidence(advisory))
    fixed = _text(patched.get("identifier"))[:100]
    if fixed:
        evidence["fixed_version"] = fixed
    # #5230: the advisory's CWEs ([{cwe_id, name}]), kept on the finding and pushed where a destination takes them.
    from app.services.exposure_findings import cwe_ids

    if cwes := list(cwe_ids(advisory.get("cwes"))):
        evidence["cwes"] = cwes
    repo_id = repository.get("id")
    assets = [full_name]
    if repo_id not in (None, ""):
        assets += [str(repo_id).strip(), repository_key(GITHUB_HOST, repo_id)]
    evidence["assets"] = list(dict.fromkeys(a for a in assets if a))
    evidence.update(repository_scope(repository))
    ref = name or full_name or f"dependabot alert {external_id}"
    # The subject stays the package (dedupe and case keys); the label names the advisory and the
    # repository too, so a list of alerts on one package reads one row per alert.
    label = dependabot_signal_name(name, full_name, cve_id=facts["cve_id"], ghsa_id=facts["ghsa_id"])
    # The label is composed from the evidence: the scope gate reads no CVE out of it, so the
    # gate's inputs stay those of the package-named signal (#3530).
    evidence[listeners.DISPLAY_LABEL] = True
    return {
        "external_id": external_id,
        "ref": ref,
        "label": label or ref,
        # #5951: the advisory's own description, kept on the finding.
        "description": _text(advisory.get("description")),
        "evidence": evidence,
    }


def repository_advisory_id(payload: Mapping[str, Any]) -> str:
    """The dedupe id of a repository advisory: ``<repository id>:<GHSA id>``, ``""`` when either is missing."""
    advisory, repository = _dict(payload.get("repository_advisory")), _dict(payload.get("repository"))
    ghsa, repo_id = _text(advisory.get("ghsa_id")), repository.get("id")
    if not ghsa or repo_id in (None, ""):
        return ""
    return f"{repo_id}:{ghsa}"


def _advisory_packages(advisory: Mapping[str, Any]) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for entry in advisory.get("vulnerabilities") or []:
        if not isinstance(entry, dict):
            continue
        package = _dict(entry.get("package"))
        row = {
            "name": _text(package.get("name"))[:200],
            "ecosystem": _text(package.get("ecosystem"))[:50],
            "vulnerable_range": _text(entry.get("vulnerable_version_range"))[:200],
            "patched_versions": _text(entry.get("patched_versions"))[:200],
        }
        row = {k: v for k, v in row.items() if v}
        if row:
            out.append(row)
    return out[:20]


def _repository_advisory_signal(payload: Mapping[str, Any]) -> dict[str, Any] | None:
    """A published repository security advisory as a path 1 signal (#1410).

    The organization published a vulnerability in its own repository, a product it
    ships. The subject is the CVE id when there is one, else the GHSA id, so the same
    CVE from OpenCTI lands on the same subject; the repository goes to ``evidence.assets``
    (full name, id, identity key) as for a Dependabot alert. Only an advisory in state
    ``published`` counts: a private report or a draft records nothing.
    """
    from app.integrations.providers.github.code_host import GITHUB_HOST
    from app.services.inventory.connectors.code import repository_key

    advisory, repository = _dict(payload.get("repository_advisory")), _dict(payload.get("repository"))
    if _text(advisory.get("state")).lower() != "published":
        return None
    external_id = repository_advisory_id(payload)
    if not external_id:
        return None
    ghsa, cve = _text(advisory.get("ghsa_id")), _text(advisory.get("cve_id")).upper()
    full_name = _text(repository.get("full_name"))
    packages = _advisory_packages(advisory)
    evidence: dict[str, Any] = {"event": f"repository_advisory.{_text(payload.get('action'))}"}
    facts = {
        "ghsa_id": ghsa,
        "cve": cve,
        "severity": _text(advisory.get("severity")).lower(),
        "summary": _text(advisory.get("summary"))[:300],
        "advisory_url": _text(advisory.get("html_url")),
        "published_at": _text(advisory.get("published_at")),
        "repository": full_name,
    }
    evidence.update({k: v for k, v in facts.items() if v})
    cvss = _dict(advisory.get("cvss")).get("score")
    if isinstance(cvss, int | float) and not isinstance(cvss, bool):
        evidence["cvss_base_score"] = cvss
    if packages:
        evidence["affected_packages"] = packages
    repo_id = repository.get("id")
    assets = [full_name]
    if repo_id not in (None, ""):
        assets += [str(repo_id).strip(), repository_key(GITHUB_HOST, repo_id)]
    evidence["assets"] = list(dict.fromkeys(a for a in assets if a))
    evidence.update(repository_scope(repository))
    ref = cve or ghsa
    label = _text(advisory.get("summary"))[:300] or ref
    return {
        "external_id": external_id,
        "ref": ref,
        "label": label,
        "description": _text(advisory.get("description")),  # #5951
        "evidence": evidence,
    }


def scanning_alert_id(payload: Mapping[str, Any]) -> str:
    """The dedupe id of a secret or code scanning alert: ``<repository id>:<kind>:<alert number>``, ``""`` when
    either is missing (numbers restart per repository and per alert kind)."""
    alert, repository = _dict(payload.get("alert")), _dict(payload.get("repository"))
    number, repo_id = alert.get("number"), repository.get("id")
    kind = "secret" if "secret_type" in alert or "secret_type_display_name" in alert else "code"
    if number in (None, "") or repo_id in (None, ""):
        return ""
    return f"{repo_id}:{kind}:{number}"


def _repository_assets(repository: Mapping[str, Any]) -> list[str]:
    from app.integrations.providers.github.code_host import GITHUB_HOST
    from app.services.inventory.connectors.code import repository_key

    full_name, repo_id = _text(repository.get("full_name")), repository.get("id")
    assets = [full_name]
    if repo_id not in (None, ""):
        assets += [str(repo_id).strip(), repository_key(GITHUB_HOST, repo_id)]
    return list(dict.fromkeys(a for a in assets if a))


def repository_scope(repository: Mapping[str, Any]) -> dict[str, bool]:
    """#4205: whether the delivery's repository is a fork or archived, the flags the GitHub asset sync
    leaves out by default (``keep_repository``), so the scope gate tells a repository the sync never
    imports from one it has not imported yet. Only a true flag is written."""
    from app.services.ctem.scoping.scope_gate import REPOSITORY_ARCHIVED, REPOSITORY_FORK

    flags = {REPOSITORY_FORK: repository.get("fork") is True, REPOSITORY_ARCHIVED: repository.get("archived") is True}
    return {key: True for key, value in flags.items() if value}


def secret_scanning_signal(payload: Mapping[str, Any]) -> dict[str, Any] | None:
    """#2436: a GitHub secret scanning alert as a path 10 signal on its repository.

    The secret type, its validity and the alert link are kept; the secret itself (``secret``) is never read.
    """
    alert, repository = _dict(payload.get("alert")), _dict(payload.get("repository"))
    if "secret_type" not in alert and "secret_type_display_name" not in alert:
        return None
    external_id = scanning_alert_id(payload)
    if not external_id:
        return None
    secret_type = _text(alert.get("secret_type_display_name")) or _text(alert.get("secret_type"))
    full_name = _text(repository.get("full_name"))
    evidence: dict[str, Any] = {"event": f"secret_scanning_alert.{_text(payload.get('action'))}"}
    facts = {
        "secret_type": secret_type[:200],
        "validity": _text(alert.get("validity")).lower(),
        "repository": full_name,
        "alert_url": _text(alert.get("html_url")),
    }
    evidence.update({k: v for k, v in facts.items() if v})
    if isinstance(alert.get("publicly_leaked"), bool):
        evidence["publicly_leaked"] = alert["publicly_leaked"]
    evidence["assets"] = _repository_assets(repository)
    evidence.update(repository_scope(repository))
    ref = f"{full_name} {secret_type}".strip() or f"secret scanning alert {external_id}"
    return {"external_id": external_id, "ref": ref, "label": ref, "evidence": evidence}


def code_scanning_signal(payload: Mapping[str, Any]) -> dict[str, Any] | None:
    """#2436: a GitHub code scanning alert as a path 3 signal on its repository: rule, severity, tool, file."""
    alert, repository = _dict(payload.get("alert")), _dict(payload.get("repository"))
    rule = _dict(alert.get("rule"))
    if not rule:
        return None
    external_id = scanning_alert_id(payload)
    if not external_id:
        return None
    instance = _dict(alert.get("most_recent_instance"))
    location = _dict(instance.get("location"))
    full_name = _text(repository.get("full_name"))
    evidence: dict[str, Any] = {"event": f"code_scanning_alert.{_text(payload.get('action'))}"}
    facts = {
        "rule_id": _text(rule.get("id"))[:200],
        "rule": _text(rule.get("description"))[:300],
        "severity": _text(rule.get("security_severity_level") or rule.get("severity")).lower(),
        "tool": _text(_dict(alert.get("tool")).get("name"))[:100],
        "affected_file": _text(location.get("path"))[:300],
        "repository": full_name,
        "alert_url": _text(alert.get("html_url")),
    }
    evidence.update({k: v for k, v in facts.items() if v})
    # #5230: the rule's CWE tags (``external/cwe/cwe-089``).
    from app.services.exposure_findings import cwe_ids

    if cwes := list(cwe_ids(rule.get("tags"))):
        evidence["cwes"] = cwes
    evidence["assets"] = _repository_assets(repository)
    evidence.update(repository_scope(repository))
    ref = facts["rule_id"] or full_name or f"code scanning alert {external_id}"
    label = facts["rule"] or ref
    # #5951: the rule's long help when the source gives one, else its short description.
    description = _text(rule.get("full_description") or rule.get("help") or rule.get("description"))
    return {
        "external_id": external_id,
        "ref": ref,
        "label": label,
        "description": description,
        "evidence": evidence,
    }


def signal(row: Listener, payload: Mapping[str, Any]) -> dict[str, Any] | None:
    """The GitHub row's signal: a repository advisory (path 1), a Dependabot alert (path 3), a secret
    scanning alert (path 10) or a code scanning alert (path 3, #2436)."""
    if row.source == "secret_scanning":
        return secret_scanning_signal(payload)
    if row.source == "code_scanning":
        return code_scanning_signal(payload)
    if row.trigger_path == "new_vulnerability":
        return _repository_advisory_signal(payload)
    return dependabot_signal(row, payload)


async def close_dependabot(event_key: str, payload: Mapping[str, Any], integration_id: str | None) -> None:
    """A Dependabot closing delivery (#4207): a person's ``dismissed`` closes; ``fixed`` and ``auto_dismissed`` check.

    The version the alert's manifest pins on the default branch is read first
    (``dependabot_close_guard``): patched or gone closes with that evidence in
    the note; still vulnerable records a ``source_contradiction`` event and keeps the
    members open; unreadable closes nothing (the next delivery or sync tries again).
    """
    external_id = dependabot_alert_id(payload)
    if not external_id:
        return
    if event_key not in guard.GUARDED_EVENTS:
        await source_events.close_at_source("github", external_id)
        return
    verdict = await guard.check(payload, integration_id)
    if verdict.action == guard.CLOSE:
        await source_events.close_at_source("github", external_id, note=verdict.note)
    elif verdict.action == guard.CONTRADICTION:
        await source_events.contradict_at_source("github", external_id, verdict.note, verdict.facts)


async def close_alert(event_key: str, payload: Mapping[str, Any], integration_id: str | None, _replay: bool) -> None:
    """A closing delivery: a Dependabot alert is checked first; a resolved secret or a fixed code alert (#2436) closes."""
    if event_key in DEPENDABOT_CLOSING_EVENTS:
        await close_dependabot(event_key, payload, integration_id)
    else:
        await source_events.close_at_source("github", scanning_alert_id(payload))


def reopened_id(event_key: str, payload: Mapping[str, Any]) -> str:
    """The id of the alert a reopening delivery is about (#4363)."""
    return dependabot_alert_id(payload) if event_key in DEPENDABOT_REOPENING_EVENTS else scanning_alert_id(payload)


DELIVERIES = SourceDeliveries(
    signal=signal,
    acts_on=(*DEPENDABOT_CLOSING_EVENTS, *SECRET_SCANNING_CLOSING_EVENTS, *CODE_SCANNING_CLOSING_EVENTS),
    act=close_alert,
    reopens_on=(*DEPENDABOT_REOPENING_EVENTS, *SCANNING_REOPENING_EVENTS),
    reopened_id=reopened_id,
)
