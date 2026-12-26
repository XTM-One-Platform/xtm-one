"""Neutralising the lab targets of an OpenAEV scenario export (``export_targets``).

The Scenario Publisher commits the export to the public ``scenarios`` catalogue:
the archive that leaves XTM One must name only example hosts, while every other
member and every member's zip metadata stay as the platform wrote them.
"""

from __future__ import annotations

import io
import ipaddress
import json
import zipfile

import pytest

from app.integrations.providers.openaev.export_archive import ExportArchiveError
from app.integrations.providers.openaev.export_targets import (
    EXAMPLE_HOST,
    EXAMPLE_IPV4,
    EXAMPLE_IPV6,
    EXAMPLE_SENDER,
    TARGET_FIELDS,
    URL_FIELDS,
    host_is_allowed,
    neutralise_export,
    neutralise_scenario,
)


def _nuclei(targets: str, **extra) -> dict:
    return {
        "inject_title": extra.pop("title", "Scan"),
        "inject_description": extra.pop("description", ""),
        "inject_content": {
            "target_selector": "manual",
            "targets": targets,
            "template_url": "https://raw.githubusercontent.com/projectdiscovery/nuclei-templates/main/x.yaml",
            **extra,
        },
    }


def _http(uri: str) -> dict:
    return {"inject_title": "Query", "inject_content": {"method": "GET", "uri": uri}}


def _scenario(*injects: dict, mail_from: str = "openaev@example.com", description: str = "") -> dict:
    return {
        "export_version": 1,
        "scenario_information": {
            "scenario_name": "Lab",
            "scenario_description": description,
            "scenario_mail_from": mail_from,
        },
        "scenario_injects": list(injects),
    }


def _content(scenario: dict, index: int = 0) -> dict:
    return scenario["scenario_injects"][index]["inject_content"]


# ── Scenario rewriting ─────────────────────────────────────────────────────


def test_nuclei_manual_target_becomes_the_example_host():
    scenario = _scenario(_nuclei("honey.scanme.sh"))
    assert neutralise_scenario(scenario).replaced == 1
    assert _content(scenario)["targets"] == EXAMPLE_HOST
    # The template URL is no target: it stays.
    assert _content(scenario)["template_url"].startswith("https://raw.githubusercontent.com/")


def test_a_target_list_keeps_its_separators_and_url_parts():
    scenario = _scenario(_nuclei("a.real.com, 10.1.2.3\nhttps://b.real.org:8443/x"))
    assert neutralise_scenario(scenario).replaced == 3
    assert _content(scenario)["targets"] == (f"{EXAMPLE_HOST}, {EXAMPLE_IPV4}\nhttps://{EXAMPLE_HOST}:8443/x")


@pytest.mark.parametrize(
    "target",
    [
        "host.example.com",
        "scanme.example.org",
        "lab.test",
        "localhost:8080",
        "127.0.0.1",
        "192.0.2.44",
        "198.51.100.7:22",
        "https://203.0.113.9/login",
        "[2001:db8::5]:443",
        "::1",
        "192.0.2.0/24",
    ],
)
def test_an_allowed_target_is_left_as_is(target):
    scenario = _scenario(_nuclei(target))
    assert neutralise_scenario(scenario).replaced == 0
    assert _content(scenario)["targets"] == target


def test_ipv6_targets_become_the_documentation_address():
    scenario = _scenario(_nuclei("2a00:1450:4007::71 http://[2a00:1450::1]:8080/p"))
    assert neutralise_scenario(scenario).replaced == 2
    assert _content(scenario)["targets"] == f"{EXAMPLE_IPV6} http://[{EXAMPLE_IPV6}]:8080/p"


def test_a_real_network_becomes_one_example_address():
    scenario = _scenario(_nuclei("10.0.0.0/8"))
    neutralise_scenario(scenario)
    assert _content(scenario)["targets"] == EXAMPLE_IPV4


@pytest.mark.parametrize(
    "selector",
    ["manual", ["manual"], "assets", "asset-groups", ["asset-groups"], "", [], None],
)
def test_targets_are_neutralised_whatever_the_selector_says(selector):
    # A list left over under another selector is published with the scenario all the same.
    inject = _nuclei("honey.scanme.sh")
    inject["inject_content"]["target_selector"] = selector
    scenario = _scenario(inject)
    assert neutralise_scenario(scenario).replaced == 1
    assert _content(scenario)["targets"] == EXAMPLE_HOST
    assert _content(scenario)["target_selector"] == selector


def test_targets_without_a_selector_are_neutralised():
    scenario = _scenario({"inject_content": {"targets": "honey.scanme.sh"}})
    assert neutralise_scenario(scenario).replaced == 1
    assert _content(scenario) == {"targets": EXAMPLE_HOST}


@pytest.mark.parametrize("selector", ["manual", ["manual"]])
def test_a_list_of_targets_stays_a_list(selector):
    inject = _nuclei("")
    inject["inject_content"].update(target_selector=selector, targets=["a.real.com, lab.test", "10.1.2.3:22", 7])
    scenario = _scenario(inject)
    assert neutralise_scenario(scenario).replaced == 2
    assert _content(scenario)["targets"] == [f"{EXAMPLE_HOST}, lab.test", f"{EXAMPLE_IPV4}:22", 7]


def test_a_list_of_uris_stays_a_list():
    scenario = _scenario({"inject_content": {"uri": ["https://lab.real.net/x?a=1,2", "http://lab.test/"]}})
    assert neutralise_scenario(scenario).replaced == 1
    assert _content(scenario)["uri"] == [f"https://{EXAMPLE_HOST}/x?a=1,2", "http://lab.test/"]


@pytest.mark.parametrize("field", TARGET_FIELDS)
def test_every_target_field_is_neutralised_as_text_and_as_list(field):
    scenario = _scenario(
        {"inject_content": {field: "one.real.net,10.1.2.3"}},
        {"inject_content": {field: ["two.real.net"]}},
        {"inject_content": {field: "#{target},lab.example.org,192.0.2.7"}},
    )
    assert neutralise_scenario(scenario).replaced == 3
    assert _content(scenario, 0)[field] == f"{EXAMPLE_HOST},{EXAMPLE_IPV4}"
    assert _content(scenario, 1)[field] == [EXAMPLE_HOST]
    assert _content(scenario, 2)[field] == "#{target},lab.example.org,192.0.2.7"


@pytest.mark.parametrize("field", URL_FIELDS)
def test_every_url_field_is_neutralised(field):
    scenario = _scenario({"inject_content": {field: "https://lab.real.net/v1"}})
    assert neutralise_scenario(scenario).replaced == 1
    assert _content(scenario)[field] == f"https://{EXAMPLE_HOST}/v1"


@pytest.mark.parametrize(
    ("target", "expected"),
    [
        ("*.real.net", EXAMPLE_HOST),
        ("//lab.real.net/x", f"//{EXAMPLE_HOST}/x"),
        ("lab.real.net:80-90", f"{EXAMPLE_HOST}:80-90"),
        ("lab.real.net:http", EXAMPLE_HOST),
        ("[2a00:1450::1", EXAMPLE_IPV6),
        ("[2a00:1450::1]lab.real.net", EXAMPLE_IPV6),
        # A variable that is not the whole host does not hide the real name beside it.
        ("#{name}.corp.real.net", EXAMPLE_HOST),
        ("https://${env}.real.net:#{port}/a", f"https://{EXAMPLE_HOST}:#{{port}}/a"),
        ("#{name}.lab.example.com", "#{name}.lab.example.com"),
        ("{{a}}.{{b}}:443", "{{a}}.{{b}}:443"),
        ("${host:-x}/a?b", "${host:-x}/a?b"),
    ],
)
def test_a_target_that_is_hard_to_read_never_keeps_a_real_host(target, expected):
    scenario = _scenario(_nuclei(target))
    neutralise_scenario(scenario)
    assert _content(scenario)["targets"] == expected


def test_a_content_loses_the_same_host_elsewhere_but_no_other_host():
    scenario = _scenario(
        {
            "inject_content": {
                "uri": "https://lab.real.net/login?next=https://lab.real.net/x",
                "method": "GET",
                "headers": [{"key": "Host", "value": "lab.real.net"}],
                "template_url": "https://templates.real.org/x.yaml",
                "mirror": "https://lab.real.net/x.yaml",
            }
        },
        {"inject_content": {"hostname": "GET"}},
    )
    assert neutralise_scenario(scenario).replaced == 2
    assert _content(scenario) == {
        "uri": f"https://{EXAMPLE_HOST}/login?next=https://{EXAMPLE_HOST}/x",
        "method": "GET",  # a one-word host never rewrites a choice of a content
        "headers": [{"key": "Host", "value": EXAMPLE_HOST}],
        "template_url": "https://templates.real.org/x.yaml",
        "mirror": f"https://{EXAMPLE_HOST}/x.yaml",
    }


# ── Chained scenarios ──────────────────────────────────────────────────────


def _chained(*steps: dict, rules: tuple = (), description: str = "", **workflow) -> dict:
    scenario = _scenario(description=description)
    scenario["scenario_workflow"] = {"workflow_steps": list(steps), "workflow_scope_rules": list(rules), **workflow}
    return scenario


def _rule(value: str | None, kind: str, source: str = "MANUAL") -> dict:
    return {
        "workflow_scope_rule_source": source,
        "workflow_scope_rule_value": value,
        "workflow_scope_rule_value_type": kind,
        "workflow_scope_rule_value_label": None,
    }


@pytest.mark.parametrize("stored", [lambda data: data, json.dumps], ids=["object", "text"])
def test_a_chained_step_is_neutralised_in_the_shape_it_has(stored):
    data = _nuclei("honey.scanme.sh", title="Scan honey.scanme.sh", description="é honey.scanme.sh")
    scenario = _chained({"step_data": stored(data)}, description="Reaches honey.scanme.sh.")
    read = neutralise_scenario(scenario)
    assert (read.replaced, read.injects, read.steps, read.scope_rules) == (1, 0, 1, 0)
    step_data = scenario["scenario_workflow"]["workflow_steps"][0]["step_data"]
    assert isinstance(step_data, type(stored(data)))
    step = json.loads(step_data) if isinstance(step_data, str) else step_data
    assert step["inject_content"]["targets"] == EXAMPLE_HOST
    assert step["inject_title"] == f"Scan {EXAMPLE_HOST}"
    assert step["inject_description"] == f"é {EXAMPLE_HOST}"
    # Named only in the step, gone from the scenario's own description too.
    assert scenario["scenario_information"]["scenario_description"] == f"Reaches {EXAMPLE_HOST}."


def test_a_content_stored_as_text_inside_a_step_stored_as_text():
    data = json.dumps({"inject_content": json.dumps({"domains": "corp.real.net"})})
    scenario = _chained({"step_data": data})
    assert neutralise_scenario(scenario).replaced == 1
    step = json.loads(scenario["scenario_workflow"]["workflow_steps"][0]["step_data"])
    assert json.loads(step["inject_content"]) == {"domains": EXAMPLE_HOST}


def test_a_step_without_a_target_keeps_its_exact_text():
    text = '{ "inject_title": "Wait",  "inject_content": {} }'
    scenario = _chained({"step_data": text}, {"step_data": None}, {}, rules=(_rule("real.net", "DOMAIN"),))
    neutralise_scenario(scenario)
    assert scenario["scenario_workflow"]["workflow_steps"] == [{"step_data": text}, {"step_data": None}, {}]


@pytest.mark.parametrize(
    "broken",
    [
        {"scenario_workflow": {"workflow_steps": [{"step_data": "{not json"}]}},
        {"scenario_workflow": {"workflow_steps": [{"step_data": "[1]"}]}},
        {"scenario_workflow": {"workflow_steps": [{"step_data": [1]}]}},
        {"scenario_workflow": {"workflow_steps": ["x"]}},
        {"scenario_workflow": {"workflow_steps": {}}},
        {"scenario_workflow": [1]},
        {"scenario_workflow": {"workflow_scope_rules": [{"workflow_scope_rule_value": ["real.net"]}]}},
        {"scenario_injects": [{"inject_content": "{not json"}]},
        {"scenario_injects": {"a": 1}},
    ],
)
def test_a_part_that_cannot_be_read_refuses_the_export(broken):
    with pytest.raises(ExportArchiveError):
        neutralise_export(_archive(broken))


@pytest.mark.parametrize("source", ["MANUAL", "CSV"])
@pytest.mark.parametrize(
    ("value", "kind", "expected"),
    [
        ("lab.real.net", "DOMAIN", EXAMPLE_HOST),
        ("*.real.net", "DOMAIN", EXAMPLE_HOST),
        ("https://lab.real.net:8443/x", "DOMAIN", EXAMPLE_HOST),
        ("10.1.2.3", "DOMAIN", EXAMPLE_HOST),
        ("10.1.2.3", "IP", EXAMPLE_IPV4),
        ("2a00:1450::1", "IP", EXAMPLE_IPV6),
        ("not-an-ip.real.net", "IP", EXAMPLE_IPV4),
        ("10.0.0.0/8", "IP_SUBNET", "192.0.2.0/24"),
        ("10.1.2.0/26", "IP_SUBNET", "192.0.2.0/26"),
        ("10.1.2.9/24", "IP_SUBNET", "192.0.2.0/24"),
        ("2a00:1450::/20", "IP_SUBNET", "2001:db8::/32"),
        ("real.net", "IP_SUBNET", "192.0.2.0/24"),
        ("lab.example.com", "DOMAIN", "lab.example.com"),
        ("#{domain}", "DOMAIN", "#{domain}"),
        ("192.0.2.7", "IP", "192.0.2.7"),
        ("198.51.100.0/25", "IP_SUBNET", "198.51.100.0/25"),
        ("#{subnet}", "IP_SUBNET", "#{subnet}"),
        (None, "DOMAIN", None),
    ],
)
def test_a_typed_scope_rule_keeps_a_value_valid_for_its_type(source, value, kind, expected):
    scenario = _chained(rules=(_rule(value, kind, source),))
    read = neutralise_scenario(scenario)
    rule = scenario["scenario_workflow"]["workflow_scope_rules"][0]
    assert rule == _rule(expected, kind, source)
    assert (read.replaced > 0, read.scope_rules) == (value != expected, 1)
    if kind == "IP_SUBNET" and value != expected:
        assert any(ipaddress.ip_network(expected).subnet_of(net) for net in _DOCUMENTATION[":" in expected])


_DOCUMENTATION = {
    False: [ipaddress.ip_network("192.0.2.0/24")],
    True: [ipaddress.ip_network("2001:db8::/32")],
}


@pytest.mark.parametrize(("source", "kind"), [("TEAM", "TEAM_ID"), ("PLAYER", "PLAYER_ID"), ("TEAM", None)])
def test_a_scope_rule_that_holds_an_identifier_is_never_touched(source, kind):
    rule = _rule("9c1142f6-d1e1-434a-9099-1c63e3286156", kind, source)
    scenario = _chained(rules=(dict(rule),))
    read = neutralise_scenario(scenario)
    assert (read.replaced, read.scope_rules) == (0, 0)
    assert scenario["scenario_workflow"]["workflow_scope_rules"] == [rule]


def test_conditions_names_and_descriptions_lose_the_recorded_hosts():
    scenario = _chained(
        {
            "step_data": _nuclei("lab.real.net"),
            "step_conditions": [
                {"condition_type": "IN", "condition_name": "on lab.real.net", "condition_value": "10.0.0.0/8,x"},
                {"condition_type": "DEPEND_ON", "condition_value": "9c1142f6-d1e1-434a-9099-1c63e3286156"},
            ],
        },
        rules=(_rule("10.0.0.0/8", "IP_SUBNET"), _rule("*.corp.real.org", "DOMAIN")),
        workflow_standalone_conditions=[{"condition_description": "any *.corp.real.org under corp.real.org"}],
    )
    scenario["scenario_information"]["scenario_name"] = "Probe lab.real.net"
    assert neutralise_scenario(scenario).replaced == 3
    workflow = scenario["scenario_workflow"]
    assert workflow["workflow_steps"][0]["step_conditions"] == [
        {"condition_type": "IN", "condition_name": f"on {EXAMPLE_HOST}", "condition_value": "192.0.2.0/24,x"},
        {"condition_type": "DEPEND_ON", "condition_value": "9c1142f6-d1e1-434a-9099-1c63e3286156"},
    ]
    assert workflow["workflow_standalone_conditions"][0]["condition_description"] == (
        f"any {EXAMPLE_HOST} under {EXAMPLE_HOST}"
    )
    assert scenario["scenario_information"]["scenario_name"] == f"Probe {EXAMPLE_HOST}"


def test_http_uri_keeps_everything_but_its_host():
    scenario = _scenario(_http("https://user@intranet.corp.real:8443/api/v1?q=1&r=a.b#frag"))
    assert neutralise_scenario(scenario).replaced == 1
    assert _content(scenario)["uri"] == f"https://user@{EXAMPLE_HOST}:8443/api/v1?q=1&r=a.b#frag"


def test_a_url_inside_the_query_does_not_hide_the_host():
    scenario = _scenario(_nuclei("real.com/?next=https://example.com/"))
    assert neutralise_scenario(scenario).replaced == 1
    assert _content(scenario)["targets"] == f"{EXAMPLE_HOST}/?next=https://example.com/"


def test_http_uri_on_an_example_host_is_left_as_is():
    scenario = _scenario(_http("http://www.example.com/path"))
    assert neutralise_scenario(scenario).replaced == 0
    assert _content(scenario)["uri"] == "http://www.example.com/path"


def test_mail_from_outside_the_example_domains_is_replaced():
    scenario = _scenario(mail_from="red-team@corp.real.com")
    assert neutralise_scenario(scenario).replaced == 1
    assert scenario["scenario_information"]["scenario_mail_from"] == EXAMPLE_SENDER


def test_mail_from_on_an_example_domain_is_kept():
    scenario = _scenario(mail_from="noreply@lab.example.org")
    assert neutralise_scenario(scenario).replaced == 0
    assert scenario["scenario_information"]["scenario_mail_from"] == "noreply@lab.example.org"


def test_mail_from_at_the_top_level_is_read_too():
    scenario = {"scenario_mail_from": "x@real.io", "scenario_injects": []}
    assert neutralise_scenario(scenario).replaced == 1
    assert scenario["scenario_mail_from"] == EXAMPLE_SENDER


def test_descriptions_and_titles_lose_only_the_neutralised_hosts():
    scenario = _scenario(
        _nuclei(
            "honey.scanme.sh 10.1.2.3",
            title="Scan honey.scanme.sh",
            description="Hits honey.scanme.sh and 10.1.2.3, not 110.1.2.34 nor other.real.net",
        ),
        description="Validates HONEY.scanme.sh exposure; see docs.example.com and sub.honey.scanme.shx.",
    )
    neutralise_scenario(scenario)
    inject = scenario["scenario_injects"][0]
    assert inject["inject_title"] == f"Scan {EXAMPLE_HOST}"
    assert inject["inject_description"] == (
        f"Hits {EXAMPLE_HOST} and {EXAMPLE_IPV4}, not 110.1.2.34 nor other.real.net"
    )
    assert scenario["scenario_information"]["scenario_description"] == (
        f"Validates {EXAMPLE_HOST} exposure; see docs.example.com and sub.honey.scanme.shx."
    )


def test_variables_are_never_touched():
    scenario = _scenario(
        _nuclei("#{target}, ${host}:8080 https://{{lab}}/x real.com:#{port}"),
        _http("https://#{target}/login"),
        mail_from="#{sender}",
        description="Targets #{target} then real.com",
    )
    assert neutralise_scenario(scenario).replaced == 1
    assert _content(scenario)["targets"] == (
        f"#{{target}}, ${{host}}:8080 https://{{{{lab}}}}/x {EXAMPLE_HOST}:#{{port}}"
    )
    assert _content(scenario, 1)["uri"] == "https://#{target}/login"
    assert scenario["scenario_information"]["scenario_mail_from"] == "#{sender}"
    assert scenario["scenario_information"]["scenario_description"] == (f"Targets #{{target}} then {EXAMPLE_HOST}")


@pytest.mark.parametrize(
    ("host", "allowed"),
    [
        ("example", True),
        ("a.b.example.net", True),
        ("x.invalid", True),
        ("notexample.com", False),
        ("example.com.evil.io", False),
        ("127.8.9.10", True),
        ("::ffff:192.0.2.1", True),
        ("10.0.0.1", False),
        ("2001:db9::1", False),
        ("exämple.com", False),
    ],
)
def test_host_is_allowed(host, allowed):
    assert host_is_allowed(host) is allowed


# ── Archive rewriting ──────────────────────────────────────────────────────


def _archive(scenario: dict, *, comment: bytes = b"Scenario", name: str = "Lab.json") -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.comment = b"OpenAEV export"
        info = zipfile.ZipInfo(name, date_time=(2026, 11, 2, 10, 30, 0))
        info.comment = comment
        info.compress_type = zipfile.ZIP_DEFLATED
        archive.writestr(info, json.dumps(scenario))
        doc = zipfile.ZipInfo("documents/report.pdf", date_time=(2025, 1, 1, 0, 0, 0))
        doc.comment = b"Document"
        archive.writestr(doc, b"%PDF-1.7 honey.scanme.sh stays in a document")
        archive.writestr("notes.txt", "plain member", compress_type=zipfile.ZIP_STORED)
    return out.getvalue()


def _members(data: bytes) -> dict[str, tuple[zipfile.ZipInfo, bytes]]:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        return {info.filename: (info, archive.read(info)) for info in archive.infolist()}


def test_archive_scenario_member_is_rewritten_and_the_rest_kept():
    original = _archive(_scenario(_nuclei("honey.scanme.sh")))
    result = neutralise_export(original)
    assert result.replaced == 1
    before, after = _members(original), _members(result.data)
    assert list(before) == list(after)
    scenario = json.loads(after["Lab.json"][1])
    assert _content(scenario)["targets"] == EXAMPLE_HOST
    assert after["Lab.json"][0].comment == b"Scenario"
    for name in ("documents/report.pdf", "notes.txt"):
        assert after[name][1] == before[name][1]
    for name in before:
        old, new = before[name][0], after[name][0]
        assert (new.comment, new.date_time, new.compress_type, new.external_attr) == (
            old.comment,
            old.date_time,
            old.compress_type,
            old.external_attr,
        )
    with zipfile.ZipFile(io.BytesIO(result.data)) as archive:
        assert archive.comment == b"OpenAEV export"
        assert archive.testzip() is None


def test_archive_falls_back_to_the_single_json_member():
    original = _archive(_scenario(_http("http://lab.real.net/")), comment=b"")
    result = neutralise_export(original)
    assert result.replaced == 1
    assert (
        json.loads(_members(result.data)["Lab.json"][1])["scenario_injects"][0]["inject_content"]["uri"]
        == f"http://{EXAMPLE_HOST}/"
    )


def test_archive_with_nothing_to_neutralise_is_returned_as_is():
    chained = _chained(
        {"step_data": json.dumps(_nuclei("host.example.com"))},
        rules=(_rule("lab.example.com", "DOMAIN"), _rule("9c1142f6-d1e1-434a-9099-1c63e3286156", "TEAM_ID", "TEAM")),
    )
    for scenario in (_scenario(_nuclei("host.example.com")), chained):
        original = _archive(scenario)
        result = neutralise_export(original)
        assert result.replaced == 0
        assert result.data == original
    assert (result.injects, result.steps, result.scope_rules) == (0, 1, 1)


@pytest.mark.parametrize(
    "data",
    [b"PK\x03\x04-not-a-zip", b"{}"],
)
def test_unreadable_export_is_refused(data):
    with pytest.raises(ExportArchiveError):
        neutralise_export(data)


def test_archive_without_a_scenario_member_is_refused():
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        archive.writestr("a.json", "{}")
        archive.writestr("b.json", "{}")
    with pytest.raises(ExportArchiveError):
        neutralise_export(out.getvalue())
