# SPDX-License-Identifier: Apache-2.0

"""The CI guard of #7563: backend code names no third-party destination without somebody having configured it.

Every address written in ``backend/app`` is read from the syntax tree (a string that *is* a URL, an f-string's
head included; prose that quotes one is not). A module may name one when it is an integration provider, a channel
or an LLM provider, which call nothing before they are connected. Any other address is listed in
:data:`ALLOWED`, with who turns the call on or why there is none. Adding a line there is a product decision: the
platform sends no request to a third party unless an administrator configured it.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Iterator
from pathlib import Path

APP = Path(__file__).resolve().parents[1] / "app"

#: Code that runs only for something connected: integrations, channels, LLM providers, and the connect form's catalog.
_CONNECTED = re.compile(
    r"^(integrations/|channels/|llm/\w+_provider\.py$|api/v1/integration_(catalog|testing)\.py$"
    r"|services/agent_accounts/providers/|services/web_search_providers/|services/vault/"
    r"|services/sign_in_directories/|services/kb_source_\w+\.py$|a2a/)"
)
#: Not a destination: reserved names and XML or JSON schema identifiers.
_NOT_A_HOST = re.compile(
    r"^127\.|(^|\.)(example\.(com|org|net)|localhost|local|internal|test|invalid|example)$"
    r"|^(schemas\.|adaptivecards\.io$|docs\.oasis-open\.org$|json\.schemastore\.org$|www\.w3\.org$)"
)
_URL = re.compile(r"^(?:https?|wss?)://([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)(?=[/:?#]|$)")

_LINK = "a link shown to a person: the platform does not open it"
_BROWSER = "a source the browser may load (content policy or page), never asked by the backend"
_INTEGRATION = "called with the credential of an integration or account somebody connected"
_ASKED = "read when a person asks for it, in the action that names it"

#: module -> {host: why no configuration is missing}. The only place an exception is written.
ALLOWED: dict[str, dict[str, str]] = {
    "agents/builtin_agents.py": {
        "importdoc.ariane.filigran.io": "Filigran's own service, used by an agent an administrator enabled",
        "ttpextraction.ariane.filigran.io": "Filigran's own service, used by an agent an administrator enabled",
    },
    "api/v1/datasets.py": {"datasets-server.huggingface.co": _ASKED},
    "api/v1/llm_proxy_messages.py": {"api.anthropic.com": "the LLM provider an administrator configured"},
    "api/v1/schemas/settings.py": {"cloud.langfuse.com": "the default of a form, used once an administrator saves it"},
    "api/v1/settings.py": {"cloud.langfuse.com": "the default of a form, used once an administrator saves it"},
    "core/config.py": {
        "hub.filigran.io": "XTM Hub, asked once an administrator registers the platform",
        "filigran.io": _LINK,
    },
    "core/csp.py": {
        "www.youtube-nocookie.com": _BROWSER,
        "player.vimeo.com": _BROWSER,
        "fonts.googleapis.com": _BROWSER,
        "fonts.gstatic.com": _BROWSER,
    },
    "core/docs_links.py": {"filigran.io": _LINK},
    "core/undeclared_proxy.py": {"filigran.io": _LINK},
    "llm/model_catalog.py": {
        "github.com": "read once an administrator names or syncs the file, or the deployment does (source_configured)",
    },
    "main.py": {"cdn.jsdelivr.net": _BROWSER, "www.apache.org": _LINK, "filigran.io": _LINK},
    "models/langfuse_config.py": {"cloud.langfuse.com": "the default of a form, used once an administrator saves it"},
    "services/ctem/surface/pqc_compliance.py": {
        "csrc.nist.gov": _LINK,
        "www.chromium.org": _LINK,
        "media.defense.gov": _LINK,
    },
    "services/email.py": {
        "filigran.io": _LINK,
        "filigran-community.slack.com": _LINK,
        "www.linkedin.com": _LINK,
        "www.youtube.com": _LINK,
        "x.com": _LINK,
    },
    "services/evaluation/github_dataset_import.py": {
        "api.github.com": _ASKED,
        "raw.githubusercontent.com": _ASKED,
    },
    "services/google_chat_decision_cards.py": {"chat.googleapis.com": _INTEGRATION},
    "services/health/platform_checks.py": {"api.github.com": "setting version_check_enabled, off by default"},
    "services/integration_tools.py": {
        "www.googleapis.com": _INTEGRATION,
        "cloud.tenable.com": _INTEGRATION,
        "api.threatstream.com": _INTEGRATION,
        "platform.socradar.com": _INTEGRATION,
        "api.doppel.com": _INTEGRATION,
        "api.sumologic.com": _INTEGRATION,
        "www.youtube.com": _INTEGRATION,
    },
    "services/inventory/connectors/microsoft.py": {
        "graph.microsoft.com": _INTEGRATION,
        "api.securitycenter.microsoft.com": _INTEGRATION,
    },
    "services/inventory/source_catalog.py": {"intune.microsoft.com": _LINK, "security.microsoft.com": _LINK},
    "services/investigation_public_lookups.py": dict.fromkeys(
        (
            "services.nvd.nist.gov",
            "cveawg.mitre.org",
            "rdap.org",
            "internetdb.shodan.io",
            "crt.sh",
            "malpedia.caad.fkie.fraunhofer.de",
        ),
        "setting investigation_public_lookups_enabled, off by default",
    ),
    "services/langfuse_tracing.py": {"cloud.langfuse.com": "the tracing an administrator configured"},
    "services/mcp_packages/__init__.py": {"agent-plugins.org": "a schema identifier"},
    "services/nova_rule_sync.py": {"api.github.com": _INTEGRATION, "raw.githubusercontent.com": _INTEGRATION},
    "services/office_addin.py": {
        "appsforoffice.microsoft.com": _BROWSER,
        "ajax.aspnetcdn.com": _BROWSER,
        "browser.pipe.aria.microsoft.com": _BROWSER,
    },
    "services/presentation_guidance.py": {"filigran.io": _LINK},
    "services/presentation_spec.py": {"www.youtube-nocookie.com": _BROWSER, "player.vimeo.com": _BROWSER},
    "services/presentations.py": {
        "i.ytimg.com": "the thumbnail of a video a person put on a slide",
        "vimeo.com": "the thumbnail of a video a person put on a slide",
    },
    "services/repository_host_github.py": {"github.com": _INTEGRATION},
    "services/sandbox_workspace/packages.py": {
        "pypi.org": "the package index of the sandbox, asked when a run installs a package",
    },
    "services/scim.py": {"docs.xtm.one": _LINK},
    "services/slack_decision_cards.py": {"slack.com": _INTEGRATION},
    "services/slack_events.py": {"slack.com": _INTEGRATION},
    "services/telemetry.py": {
        "telemetry.one.filigran.io": "anonymous usage telemetry to Filigran: documented, with its own setting",
        "telemetry.one.staging.filigran.io": "anonymous usage telemetry to Filigran: documented, with its own setting",
    },
    "services/video_studio/compositor_page.py": {"studio.render": "the renderer's own page, answered locally"},
}


def _destinations(source: str) -> set[str]:
    """The hosts of the addresses *source* writes as a string."""
    tree = ast.parse(source)
    prose = {id(n.value) for n in ast.walk(tree) if isinstance(n, ast.Expr)}
    hosts = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Constant) or not isinstance(node.value, str) or id(node) in prose:
            continue
        match = None if re.search(r"\s", node.value) else _URL.match(node.value)
        if match and not _NOT_A_HOST.search(host := match.group(1).lower()):
            hosts.add(host)
    return hosts


def _named() -> Iterator[tuple[str, set[str]]]:
    for path in sorted(APP.rglob("*.py")):
        name = path.relative_to(APP).as_posix()
        source = path.read_text(encoding="utf-8")
        if "://" in source and not _CONNECTED.match(name) and (hosts := _destinations(source)):
            yield name, hosts


def _missing(name: str, hosts: set[str]) -> set[str]:
    return hosts - set(ALLOWED.get(name, {}))


def test_no_backend_module_gains_a_third_party_destination_nobody_configured() -> None:
    named = dict(_named())
    unlisted = {name: sorted(new) for name, hosts in named.items() if (new := _missing(name, hosts))}
    assert not unlisted, (
        f"{unlisted}: the platform asks no third-party service unless someone configured it (#7563). Put the call in "
        "an integration provider, or behind a setting that is off by default, then list it in ALLOWED with that reason."
    )
    gone = {name: sorted(extra) for name, hosts in ALLOWED.items() if (extra := set(hosts) - named.get(name, set()))}
    assert not gone, f"{gone}: no longer in the code, remove it from ALLOWED."


def test_the_guard_fails_on_a_planted_destination() -> None:
    planted = {
        'URL = "https://feeds.vendor.io/v1/list.json"': "feeds.vendor.io",
        'async def f(c, v): await c.get(f"https://api.vendor.io/{v}")': "api.vendor.io",
        'HOSTS = ("wss://stream.vendor.io",)': "stream.vendor.io",
    }
    for source, host in planted.items():
        assert _missing("services/ctem/new_module.py", _destinations(source)) == {host}
    # A listed module is not a free pass: another host in it fails too.
    assert _missing("services/health/platform_checks.py", {"api.github.com", "api.vendor.io"}) == {"api.vendor.io"}


def test_prose_and_reserved_names_are_not_destinations() -> None:
    source = '"""See https://vendor.io/doc."""\nA = "Read https://vendor.io/doc first"\nB = "https://x.example.com/a"\n'
    assert _destinations(source) == set()


def test_every_exception_says_why() -> None:
    assert all(len(reason) >= 15 for hosts in ALLOWED.values() for reason in hosts.values())
