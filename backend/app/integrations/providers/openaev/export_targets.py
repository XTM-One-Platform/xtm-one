# SPDX-License-Identifier: Apache-2.0

"""Neutralise the lab targets of an OpenAEV scenario export before it is published.

A scenario is tested on a lab that reaches a real host; the archive shared on a
public catalogue must name only example hosts. :func:`neutralise_export`
rewrites the scenario JSON of an export archive in memory:

* the target fields of an inject's content (:data:`URL_FIELDS` and
  :data:`TARGET_FIELDS`), whatever its ``target_selector`` says, since a leftover
  list is published too: each host becomes :data:`EXAMPLE_HOST`, each address
  :data:`EXAMPLE_IPV4` / :data:`EXAMPLE_IPV6`, separators and URL parts kept. A
  field is read as a text or as a list, and written back in the form it had;
* the inject of every step of a chained scenario
  (``scenario_workflow.workflow_steps[].step_data``, an object or JSON text), read
  like a plain inject;
* a scope rule that holds a typed host (source ``MANUAL``, or ``CSV``, the same
  values pasted as a file): the value stays valid for its type, a ``DOMAIN`` a
  domain, an ``IP`` an address, an ``IP_SUBNET`` a network of a documentation range.
  A rule that holds an identifier (a team, a player, an asset) is never touched;
* ``scenario_mail_from``: a sender outside the example domains becomes
  :data:`EXAMPLE_SENDER`;
* the names and descriptions of the scenario, its injects and its scope rules, the
  texts of an inject's content (a URL's query and a template link included) and the
  conditions: the exact hosts neutralised above, and only those, get the same
  replacement. Every host is recorded over the whole scenario before a text is
  rewritten.

Nothing else is searched for hosts: a command payload, a free text, an organization
name or an e-mail address in an inject may name one, and the tool's answer says so.
A part whose shape cannot be read refuses the whole export.

What may stay mirrors ``policy/data/allowed-targets.yaml`` of the catalogue
repository: the RFC 2606 / RFC 6761 example names with their subdomains,
loopback and the documentation ranges. That repository stays the authority, but its
POL-003 check runs after the archive is committed: this module is what keeps a lab
host out of it, so it errs on the side of replacing. A platform variable
(``#{...}``, ``${...}``, ``{{...}}``) that is the whole host is never touched; one
glued to a real name (``#{x}.corp.net``) is replaced with it.

The archive itself is read and rewritten by :mod:`export_archive`.
"""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Callable
from contextlib import suppress
from dataclasses import asdict, dataclass
from typing import Any

from .export_archive import ExportArchiveError, OpenedObjects, object_list, rewrite_export

EXAMPLE_HOST = "host.example.com"
EXAMPLE_IPV4 = "192.0.2.10"
EXAMPLE_IPV6 = "2001:db8::10"
EXAMPLE_SENDER = "user@example.com"

#: The content fields that hold a URL, and those that hold one or several hosts, addresses
#: or URLs, over the injector contracts: HTTP query (``uri``), AI red teaming
#: (``target_endpoint``); the scanners (``targets``), Shodan (``hostname``, ``ip``), Censys
#: (``domain``), DNS enumeration (``domains``), TLS posture (``scope_domains``,
#: ``confirmed_out_of_scope_hosts``) and SMTP e-mail (``smtp_hostname``).
URL_FIELDS = ("uri", "target_endpoint")
TARGET_FIELDS = (
    "targets",
    "hostname",
    "domain",
    "domains",
    "ip",
    "scope_domains",
    "confirmed_out_of_scope_hosts",
    "smtp_hostname",
)

_INFORMATION_TEXTS = (
    "scenario_name",
    "scenario_subtitle",
    "scenario_description",
    "scenario_message_header",
    "scenario_message_footer",
)
_INJECT_TEXTS = ("inject_title", "inject_description")
_CONDITION_TEXTS = ("condition_name", "condition_description", "condition_key", "condition_value")
#: The sources of a scope rule whose value is an identifier, never a host.
_ID_RULE_SOURCES = ("ASSET", "ASSET_GROUP", "TEAM", "PLAYER", "SECURITY_PLATFORM")

#: Example names (RFC 2606, RFC 6761), each with its subdomains.
_ALLOWED_DOMAINS = ("example", "example.com", "example.net", "example.org", "test", "invalid", "localhost")
#: Loopback and the documentation ranges (RFC 5737, RFC 3849).
_ALLOWED_NETWORKS = tuple(
    ipaddress.ip_network(net)
    for net in ("127.0.0.0/8", "::1/128", "192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24", "2001:db8::/32")
)

_NAME = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)*[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_VARIABLE = re.compile(r"#\{[^}]*\}|\$\{[^}]*\}|\{\{[^}]*\}\}")
#: One target of a list: anything but a separator, a variable kept whole.
_TARGET = re.compile(r"(?:#\{[^}]*\}|\$\{[^}]*\}|\{\{[^}]*\}\}|[^,\s])+")
#: What a variable is read as while a target is taken apart: no separator can hide in it.
_MASK = "\0"
#: A URL's scheme, only at the start: a ``://`` further in (a query) starts no authority.
_SCHEME = re.compile(r"\s*(?:[A-Za-z][A-Za-z0-9+.-]*:)?//")
#: A port, a port list or range, or a variable.
_PORT = re.compile(r"[0-9,\0-]*")
#: An address range a scanner reads (``10.1.2.1-50``, ``10.1.*.1``): never a host name.
_IPV4_LIKE = re.compile(r"[0-9.*-]+")


@dataclass(frozen=True)
class NeutralisedExport:
    """The archive to deliver, how many target values were replaced and what was read."""

    data: bytes
    replaced: int
    injects: int = 0
    steps: int = 0
    scope_rules: int = 0


@dataclass
class Neutralised:
    """How many target values of a scenario were replaced, over how many of its parts."""

    replaced: int = 0
    injects: int = 0
    steps: int = 0
    scope_rules: int = 0


def host_is_allowed(host: str) -> bool:
    """Whether *host*, a name or an address, may be named by a published scenario."""
    host = host.strip().strip("[]").lower().removesuffix(".")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
            address = address.ipv4_mapped  # the IPv4 address it reaches
        return any(address in network for network in _ALLOWED_NETWORKS)
    if not _NAME.fullmatch(host):
        return False
    return any(host == domain or host.endswith(f".{domain}") for domain in _ALLOWED_DOMAINS)


def _network_is_allowed(text: str) -> bool:
    try:
        network = ipaddress.ip_network(text, strict=False)
    except ValueError:
        return False
    return any(
        network.version == allowed.version and network.subnet_of(allowed)  # type: ignore[arg-type]
        for allowed in _ALLOWED_NETWORKS
    )


def _replacement(host: str) -> str:
    """The example value that stands in for *host*, or for a host and what follows it."""
    host = host.strip().strip("[]")
    if host.count(":") == 1:  # an unreadable port, never an IPv6 address
        host = host.partition(":")[0]
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        if ":" in host:
            return EXAMPLE_IPV6
        return EXAMPLE_IPV4 if _IPV4_LIKE.fullmatch(host) else EXAMPLE_HOST
    return EXAMPLE_IPV6 if address.version == 6 else EXAMPLE_IPV4


def _masked(text: str) -> str:
    """*text* with every variable masked, at the same length."""
    return _VARIABLE.sub(lambda match: _MASK * len(match.group(0)), text)


def _may_stay(masked: str) -> bool:
    """Whether a host (its variables masked) may be published: none, a variable alone, or an
    allowed host, a variable standing for one of its labels."""
    if not masked.replace(_MASK, "").strip(" .-_:[]"):
        return True
    return host_is_allowed(re.sub(f"{_MASK}+", "x", masked))


def _host_span(authority: str) -> tuple[int, int]:
    """The span of the host in a masked *authority* (``[user@]host[:port]``); all of it but the
    user when it cannot be told apart, so that a host in it never stays."""
    start = authority.rfind("@") + 1
    rest = authority[start:]
    whole = start, len(authority)
    if rest.startswith("["):
        end = rest.find("]")
        after = rest[end + 1 :]
        if end < 0 or (after and not (after[0] == ":" and _PORT.fullmatch(after[1:]))):
            return whole
        return start + 1, start + end
    if rest.count(":") > 1:  # an IPv6 address without brackets: no port
        return whole
    host, _, port = rest.partition(":")
    return (start, start + len(host)) if _PORT.fullmatch(port) else whole


class _Neutraliser:
    """Rewrites one scenario, remembering each host it replaced and by what."""

    def __init__(self) -> None:
        self.hosts: dict[str, str] = {}
        self.replaced = 0
        self._patterns: dict[bool, re.Pattern[str] | None] = {}

    def target(self, token: str) -> str:
        """*token* (a URL, ``host``, ``host:port``, an address or a network) with its host
        neutralised when it is not allowed; a variable host is left as it is."""
        masked = _masked(token)
        scheme = _SCHEME.match(masked)
        prefix_end = scheme.end() if scheme else 0
        body = masked[prefix_end:]
        cut = min((at for at in (body.find(mark) for mark in "/?#") if at >= 0), default=len(body))
        start, end = (prefix_end + at for at in _host_span(body[:cut]))
        host = token[start:end]
        if _may_stay(masked[start:end]):
            return token
        tail = token[prefix_end + cut :]
        replacement = _replacement(host)
        if not scheme and tail.startswith("/") and tail[1:].isdigit():
            # A network (``10.0.0.0/8``) outside the allowed ranges: one example address,
            # never the same prefix around it, which would still span real hosts.
            if _network_is_allowed(f"{host}{tail}"):
                return token
            self._name(f"{host}{tail}", replacement)
            tail = ""
        self._record(host, replacement)
        return token[:start] + replacement + token[end : prefix_end + cut] + tail

    def _name(self, host: str, replacement: str) -> None:
        """Remember *host* for the texts; one that holds a variable is never found in them."""
        host = host.strip()
        if host and not _VARIABLE.search(host):
            self._patterns.clear()
            self.hosts[host] = replacement
            if host.startswith("*.") and not host_is_allowed(host[2:]):
                self.hosts.setdefault(host[2:], replacement)

    def _record(self, host: str, replacement: str) -> None:
        self._name(host, replacement)
        self.replaced += 1

    def targets(self, text: str) -> str:
        """A target list (commas, spaces or new lines between the targets), each neutralised."""
        return _TARGET.sub(lambda match: self.target(match.group(0)), text)

    def scope_value(self, value: str, kind: Any) -> str:
        """The value of a typed scope rule, neutralised and still valid for its type *kind*."""
        text = value.strip()
        if kind == "IP_SUBNET":
            return self._subnet(value, text)
        if kind == "IP":
            if _may_stay(_masked(text)):
                return value
            replacement = EXAMPLE_IPV6 if text.count(":") > 1 else EXAMPLE_IPV4
            self._record(text, replacement)
            return replacement
        neutral = self.targets(text)
        if neutral == text:
            return value
        return EXAMPLE_HOST if kind == "DOMAIN" else neutral

    def _subnet(self, value: str, text: str) -> str:
        if _network_is_allowed(text) or not _masked(text).strip(f"{_MASK} "):
            return value
        address = text.partition("/")[0]
        version, prefix = (6 if ":" in address else 4), 0
        with suppress(ValueError):  # no network: the whole documentation range stands in for it
            prefix = ipaddress.ip_network(text, strict=False).prefixlen
        base, widest = ("2001:db8::", 32) if version == 6 else ("192.0.2.0", 24)
        replacement = f"{base}/{max(prefix, widest)}"
        self._name(address, EXAMPLE_IPV6 if version == 6 else EXAMPLE_IPV4)
        self._record(text, replacement)
        return replacement

    def sender(self, sender: str) -> str:
        _, at, domain = _masked(sender).rpartition("@")
        if not at or _may_stay(domain):
            return sender
        self.replaced += 1
        return EXAMPLE_SENDER

    def prose(self, text: str, *, dotted: bool = False) -> str:
        """*text* with each exact occurrence of a replaced host replaced, variables kept;
        only those with a dot or a colon when *dotted*."""
        if dotted not in self._patterns:
            self._patterns[dotted] = self._prose_pattern(dotted)
        pattern = self._patterns[dotted]
        if pattern is None:
            return text
        pieces: list[str] = []
        last = 0
        for variable in _VARIABLE.finditer(text):
            pieces.append(pattern.sub(self._prose_replacement, text[last : variable.start()]))
            pieces.append(variable.group(0))
            last = variable.end()
        pieces.append(pattern.sub(self._prose_replacement, text[last:]))
        return "".join(pieces)

    def _prose_pattern(self, dotted: bool) -> re.Pattern[str] | None:
        # Longest first, so a host never loses to a shorter one it contains. A host is matched
        # only as a whole: never inside a longer name, address or number.
        alternatives = []
        for host in sorted(self.hosts, key=len, reverse=True):
            if dotted and "." not in host and ":" not in host:
                continue
            escaped = re.escape(host)
            try:
                ipaddress.ip_address(host)
            except ValueError:
                alternatives.append(rf"(?<![\w-]){escaped}(?![\w-]|\.[\w-])")
            else:
                alternatives.append(rf"(?<![\w.:-]){escaped}(?![\w:-]|\.\w)")
        return re.compile("|".join(alternatives), re.IGNORECASE) if alternatives else None

    def _prose_replacement(self, match: re.Match[str]) -> str:
        found = match.group(0)
        for host, replacement in self.hosts.items():
            if host.lower() == found.lower():
                return replacement
        return found  # pragma: no cover - the pattern only matches recorded hosts


def _mapped(value: Any, change: Callable[[str], str]) -> Any:
    """*value* with *change* applied to each text it holds, its shape kept."""
    if isinstance(value, str):
        return change(value)
    if isinstance(value, list):
        return [_mapped(item, change) for item in value]
    if isinstance(value, dict):
        return {key: _mapped(item, change) for key, item in value.items()}
    return value


def _content_texts(content: dict[str, Any], neutraliser: _Neutraliser) -> None:
    """Replace the recorded hosts in every text of *content*, a URL's query included.

    Only names with a dot or a colon: a content also holds choices (a method, a selector),
    which a one-word host must not rewrite.
    """
    for key, value in content.items():
        content[key] = _mapped(value, lambda text: neutraliser.prose(text, dotted=True))


def neutralise_scenario(scenario: dict[str, Any]) -> Neutralised:
    """Neutralise *scenario* (an export's scenario JSON) in place; what was read and changed.

    ``ExportArchiveError`` when a part that may name a target cannot be read.
    """
    neutraliser = _Neutraliser()
    opened = OpenedObjects()
    injects = object_list(scenario, "scenario_injects")
    workflow = opened.read(scenario, "scenario_workflow") or {}
    steps = object_list(workflow, "workflow_steps")
    read = Neutralised(injects=len(injects), steps=len(steps))
    injects = injects + [data for step in steps if (data := opened.read(step, "step_data")) is not None]
    contents = [content for inject in injects if (content := opened.read(inject, "inject_content")) is not None]
    rules = object_list(workflow, "workflow_scope_rules")
    conditions = object_list(workflow, "workflow_standalone_conditions")
    for step in steps:
        conditions = conditions + object_list(step, "step_conditions")

    # First every host of the whole scenario, so that the texts below lose them all.
    for content in contents:
        for fields, change in ((URL_FIELDS, neutraliser.target), (TARGET_FIELDS, neutraliser.targets)):
            for key in fields:
                if key in content:
                    content[key] = _mapped(content[key], change)
    for rule in rules:
        kind, value = rule.get("workflow_scope_rule_value_type"), rule.get("workflow_scope_rule_value")
        if rule.get("workflow_scope_rule_source") in _ID_RULE_SOURCES or str(kind).endswith("_ID"):
            continue
        read.scope_rules += 1
        if value is None:
            continue
        if not isinstance(value, str):
            raise ExportArchiveError("workflow_scope_rule_value is not a text")
        rule["workflow_scope_rule_value"] = neutraliser.scope_value(value, kind)
    # The sender sits in ``scenario_information`` in an export; read the top level too.
    information = scenario.get("scenario_information")
    holders = [holder for holder in (information, scenario) if isinstance(holder, dict)]
    for holder in holders:
        sender = holder.get("scenario_mail_from")
        if isinstance(sender, str) and sender:
            holder["scenario_mail_from"] = neutraliser.sender(sender)

    if neutraliser.hosts:
        for objects, keys in (
            (holders, _INFORMATION_TEXTS),
            (injects, _INJECT_TEXTS),
            (rules, ("workflow_scope_rule_value_label",)),
            (conditions, _CONDITION_TEXTS),
        ):
            for item in objects:
                for key in keys:
                    if isinstance(item.get(key), str):
                        item[key] = neutraliser.prose(item[key])
        for content in contents:
            _content_texts(content, neutraliser)
    opened.write_back()
    read.replaced = neutraliser.replaced
    return read


def neutralise_export(data: bytes) -> NeutralisedExport:
    """*data*, a scenario export archive, with its lab targets neutralised.

    CPU-bound, and ``ExportArchiveError`` when it cannot be read: see :func:`rewrite_export`.
    """
    read = Neutralised()

    def change(scenario: dict[str, Any]) -> bool:
        nonlocal read
        read = neutralise_scenario(scenario)
        return bool(read.replaced)

    rewritten = rewrite_export(data, change)
    return NeutralisedExport(data=rewritten, **asdict(read))
