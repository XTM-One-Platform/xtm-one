# SPDX-License-Identifier: Apache-2.0

"""The vulnerabilities of a GitLab project's dependency list as findings: the signal of each (#7208)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from app.services.ctem.sources.code_findings import FindingSpec


def signal_fields(finding: Mapping[str, Any]) -> dict[str, Any] | None:
    """The signal of one GitLab dependency finding, ``None`` without its key (pure)."""
    external_id = str(finding.get("external_id") or "").strip()
    if not external_id:
        return None
    package = str(finding.get("package") or "").strip()
    repository = str(finding.get("repository") or "").strip()
    evidence: dict[str, Any] = {"event": "gitlab_dependency_vulnerability"}
    facts = {
        "affected_package": package,
        "installed_version": str(finding.get("version") or ""),
        "purl": str(finding.get("purl") or ""),
        "manifest_path": str(finding.get("manifest_path") or ""),
        "severity": str(finding.get("severity") or ""),
        "summary": str(finding.get("name") or "")[:300],
        "repository": repository,
        "finding_url": str(finding.get("url") or ""),
    }
    evidence.update({k: v for k, v in facts.items() if v and v != "unknown"})
    assets = [repository, str(finding.get("repository_id") or ""), str(finding.get("identity_key") or "")]
    evidence["assets"] = list(dict.fromkeys(a for a in assets if a))
    ref = package or repository or f"gitlab finding {external_id}"
    return {"external_id": external_id, "ref": ref, "label": ref, "evidence": evidence}


#: The GitLab dependency findings, routed as the ``gitlab:sync`` source (#7468).
GITLAB = FindingSpec("gitlab", "code_flaw", "inside", "code", signal_fields, source_kind="sync")
