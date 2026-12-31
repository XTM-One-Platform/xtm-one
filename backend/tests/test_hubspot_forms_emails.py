# SPDX-License-Identifier: Apache-2.0

"""HubSpot forms and marketing emails: read, create, copy, edit, publish, delete."""

from __future__ import annotations

import copy
import json
from typing import Any

import httpx
import pytest

from app.integrations.providers import hubspot
from app.integrations.providers.hubspot_activity import TOOL_SCOPES
from app.integrations.providers.hubspot_definition import DefinitionChangeError
from app.integrations.providers.hubspot_email_model import apply_operations as edit_email
from app.integrations.providers.hubspot_email_model import differences as email_differences
from app.integrations.providers.hubspot_email_model import pending_changes
from app.integrations.providers.hubspot_emails import email_id_of
from app.integrations.providers.hubspot_form_model import apply_operations as edit_form
from app.integrations.providers.hubspot_form_model import differences as form_differences
from app.integrations.providers.hubspot_forms import form_id_of
from app.tools.base import CallableToolExecutor, ToolDefinition, ToolResult
from app.tools.effects import Effects
from tests.integration_file_fakes import RecordingPersist, call, fake_api, file_context_with

FORM = "11111111-1111-4111-8111-111111111111"
NEW_EDITOR = "22222222-2222-4222-8222-222222222222"
CREATED = "33333333-3333-4333-8333-333333333333"
EMAIL = "202000000001"
COPY = "202000000099"

_READS = {"get_hubspot_form", "get_hubspot_marketing_email"}
_WRITES = {
    "create_hubspot_form": Effects.ADDS,
    "update_hubspot_form": Effects.CHANGES,
    "delete_hubspot_form": Effects.DELETES,
    "copy_hubspot_marketing_email": Effects.ADDS,
    "update_hubspot_marketing_email": Effects.CHANGES,
    "publish_hubspot_marketing_email": Effects.SENDS,
}


def _field(name: str, label: str, kind: str = "single_line_text", **more: Any) -> dict[str, Any]:
    base = {"objectTypeId": "0-1", "name": name, "label": label, "fieldType": kind, "required": False, "hidden": False}
    return base | {"dependentFields": []} | more


def _form(form_id: str = FORM, embed: str = "V3") -> dict[str, Any]:
    state = {
        "dependentCondition": {"operator": "set_any", "values": ["US"], "value": "", "rangeStart": "", "rangeEnd": ""},
        "dependentField": _field("state", "State"),
    }
    options = [{"value": "US", "label": "United States", "displayOrder": 0}]
    row = {"groupType": "default_group", "richTextType": "text"}
    return {
        "id": form_id,
        "name": "Trial request",
        "formType": "hubspot",
        "archived": False,
        "createdAt": "2026-01-01T00:00:00Z",
        "updatedAt": "2026-02-01T00:00:00Z",
        "fieldGroups": [
            {**row, "richText": "<p>Tell us about you</p>", "fields": []},
            {**row, "fields": [_field("firstname", "First name"), _field("lastname", "Last name")]},
            {**row, "fields": [_field("email", "Email", "email", required=True, placeholder="you@example.com")]},
            {**row, "fields": [_field("country", "Country", "dropdown", options=options, dependentFields=[state])]},
            {**row, "fields": [_field("source", "Source", hidden=True, defaultValue="web")]},
        ],
        "configuration": {
            "language": "en",
            "embedType": embed,
            "postSubmitAction": {"type": "thank_you", "value": "<p>Thank you</p>"},
            "notifyRecipients": ["42"],
            "notifyContactOwner": False,
        },
        "displayOptions": {"submitButtonText": "Send", "theme": "default_style"},
        "legalConsentOptions": {
            "type": "implicit_consent_to_process",
            "privacyText": "Read our policy",
            "communicationsCheckboxes": [{"label": "News", "required": False, "subscriptionTypeId": 7}],
        },
    }


_BODY = "<p>Hi {{ contact.firstname }},</p><p>Your key: {{ contact.trial_key }}.&nbsp;Bye</p>"


def _email(email_id: str = EMAIL, **changes: Any) -> dict[str, Any]:
    css = {"padding-top": "10px"}
    return {
        "id": email_id,
        "name": "Trial key",
        "subject": "Your trial key",
        "type": "AUTOMATED_EMAIL",
        "state": "AUTOMATED",
        "isPublished": True,
        "createdAt": "2026-01-01T00:00:00Z",
        "updatedAt": "2026-02-01T00:00:00Z",
        "from": {"fromName": "Team", "replyTo": "team@example.com"},
        "content": {
            "templatePath": "@hubspot/email/dnd/welcome.html",
            "flexAreas": {"main": {"sections": [{"id": "section-1"}]}},
            "widgets": {
                "module-1-0-0": {
                    "body": {"html": _BODY, "hs_wrapper_css": css, "path": "@hubspot/rich_text"},
                    "order": 2,
                },
                "module-0-0-0": {"body": {"html": "<h1>Welcome</h1>"}, "order": 1},
                "gone": {"body": {"html": "<p>Your key: old</p>"}, "deleted_at": 1},
                "preview_text": {"body": {"value": "Open to start"}, "name": "preview_text"},
            },
        },
    } | changes


def _flow(flow_id: str, enabled: bool) -> dict[str, Any]:
    return {
        "id": flow_id,
        "name": f"Flow {flow_id}",
        "isEnabled": enabled,
        "objectTypeId": "0-1",
        "revisionId": "1",
        "startActionId": "1",
        "enrollmentCriteria": {"type": "MANUAL", "formId": FORM},
        "actions": [
            {"actionId": "1", "type": "SINGLE_CONNECTION", "actionTypeId": "0-4", "fields": {"content_id": EMAIL}}
        ],
    }


class _Portal:
    """A HubSpot account that stores forms and emails as the API does."""

    def __init__(self) -> None:
        self.forms = {FORM: _form(), NEW_EDITOR: _form(NEW_EDITOR, "V4")}
        self.live = {EMAIL: _email()}
        self.drafts: dict[str, dict[str, Any]] = {}
        self.flows = [_flow("7", False), _flow("8", True)]
        self.writes: list[tuple[str, str, Any]] = []
        self.override: dict[tuple[str, str], httpx.Response] = {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path, method = request.url.path, request.method
        body = json.loads(request.content) if request.content else None
        if method != "GET" and not path.endswith("/batch/read"):
            self.writes.append((method, path, body))
        if (method, path) in self.override:
            return self.override[method, path]
        if path.startswith("/marketing/v3/forms"):
            return self._forms(method, path.removeprefix("/marketing/v3/forms").strip("/"), body)
        if path.startswith("/marketing/v3/emails"):
            return self._emails(method, path.removeprefix("/marketing/v3/emails").strip("/"), body)
        if path.startswith("/automation/v4/flows"):
            return httpx.Response(200, json={"results": self.flows})
        return httpx.Response(404, json={"message": f"no route {method} {path}"})

    def _forms(self, method: str, form_id: str, body: Any) -> httpx.Response:
        if not form_id and method == "GET":
            return httpx.Response(200, json={"results": list(self.forms.values())})
        if method == "POST":
            self.forms[CREATED] = {**body, "id": CREATED}
            self.forms[CREATED]["configuration"] = {**body["configuration"], "embedType": "V3"}
            return httpx.Response(201, json=self.forms[CREATED])
        stored = self.forms.get(form_id)
        if stored is None:
            return httpx.Response(404, json={"message": "Form not found"})
        if method == "DELETE":
            del self.forms[form_id]
            return httpx.Response(204)
        if method == "PATCH":
            stored.update(copy.deepcopy(body) | {"updatedAt": "2026-03-01T00:00:00Z"})
        return httpx.Response(200, json=stored)

    def _emails(self, method: str, path: str, body: Any) -> httpx.Response:
        if path == "clone":
            self.live[COPY] = copy.deepcopy(self.live[body["id"]]) | {
                "id": COPY,
                "name": body["cloneName"],
                "isPublished": False,
                "state": "AUTOMATED_DRAFT",
            }
            return httpx.Response(200, json=self.live[COPY])
        email_id, _, tail = path.partition("/")
        if email_id not in self.live:
            return httpx.Response(404, json={"message": "Email not found"})
        if tail == "publish":
            self.live[email_id] = self.drafts.pop(email_id, self.live[email_id])
            return httpx.Response(204)
        if tail != "draft":
            return httpx.Response(200, json=self.live[email_id])
        draft = self.drafts.get(email_id) or copy.deepcopy(self.live[email_id])
        if method == "PATCH":
            draft.update(copy.deepcopy(body) | {"updatedAt": "2026-03-01T00:00:00Z"})
            self.drafts[email_id] = draft
        return httpx.Response(200, json=draft)


def _tools(**options: Any) -> tuple[dict[str, ToolDefinition], CallableToolExecutor]:
    executor = CallableToolExecutor()
    definitions = hubspot.build_tools(f"token-{id(executor)}", executor, **options)
    return {d.name: d for d in definitions}, executor


async def _run(portal: _Portal, tool: str, options: dict[str, Any] | None = None, /, **arguments: Any) -> ToolResult:
    _, executor = _tools(**(options or {}))
    with fake_api(portal):
        result: ToolResult = await call(executor, tool, **arguments)
    return result


def _changes(text: str) -> list[str]:
    """The lines of an answer that state a difference."""
    return [line for line in text.splitlines() if " -> " in line or line.endswith(" removed")]


# ── Tools offered ───────────────────────────────────────────────────────────


def test_the_tools_declare_what_they_do_and_the_scopes_they_use() -> None:
    definitions, _ = _tools()
    assert {name: definitions[name].effects for name in _WRITES} == _WRITES
    assert all(definitions[name].effects == Effects.READ for name in _READS)
    assert all("forms" in TOOL_SCOPES[n] or "content" in TOOL_SCOPES[n] for n in (*_WRITES, *_READS))


def test_under_an_object_type_selection_forms_go_with_contacts_and_emails_are_withdrawn() -> None:
    names = _READS | set(_WRITES)
    contacts, _ = _tools(object_type_scope=frozenset({"contact"}))
    deals, _ = _tools(object_type_scope=frozenset({"deal"}))
    assert names & set(contacts) == {n for n in names if n.endswith("_form")}
    assert not names & set(deals)


async def test_under_an_object_type_selection_no_workflow_is_named() -> None:
    options = {"object_type_scope": frozenset({"contact"})}
    result = await _run(
        _Portal(),
        "update_hubspot_form",
        options,
        form_id=FORM,
        preview=True,
        operations=[{"op": "rename", "name": "Other"}],
    )
    assert not result.is_error
    assert "Flow 8" not in result.content


def test_ids_are_read_from_links() -> None:
    assert form_id_of(f"https://app.hubspot.com/forms/1/editor/{FORM}/edit/form") == FORM
    assert form_id_of("Trial request") == ""
    assert email_id_of(f"https://app.hubspot.com/email/1234567/edit/{EMAIL}/content") == EMAIL
    assert email_id_of(EMAIL) == EMAIL
    assert email_id_of("https://app.hubspot.com/email/1234567/manage") == ""


# ── Forms: read ─────────────────────────────────────────────────────────────


async def test_a_form_is_read_in_full_with_every_field_in_order() -> None:
    result = await _run(_Portal(), "get_hubspot_form", form_ids=FORM)
    text = result.content
    places = [
        text.index(f" {name} (contacts)") for name in ("firstname", "lastname", "email", "country", "state", "source")
    ]
    assert places == sorted(places)
    assert "email (contacts) 'Email' | email | required | visible | placeholder: you@example.com" in text
    assert "source (contacts) 'Source' | single_line_text | optional | HIDDEN | default: web" in text
    assert "shown when country set any US: state" in text
    for shown in (
        "US (United States)",
        "Tell us about you",
        "checkbox 'News'",
        "Submit button: Send",
        "Thank you",
        "42",
    ):
        assert shown in text
    assert "legacy editor" in text
    assert text.index("Flow 8' (ON)") < text.index("Flow 7' (off)")
    assert '"fieldGroups"' not in text


async def test_several_forms_are_read_and_one_unknown_does_not_hide_the_others() -> None:
    unknown = CREATED
    result = await _run(_Portal(), "get_hubspot_form", form_ids=f"{FORM}, {unknown}, {NEW_EDITOR}", definition=True)
    assert not result.is_error
    assert f"HubSpot has no form {unknown}" in result.content
    assert "new editor (v4)" in result.content
    assert '"embedType": "V4"' in result.content


async def test_a_form_is_still_read_when_the_workflows_are_not() -> None:
    portal = _Portal()
    portal.override["GET", "/automation/v4/flows"] = httpx.Response(403, json={"message": "missing scope"})
    result = await _run(portal, "get_hubspot_form", form_ids=FORM)
    assert not result.is_error
    assert "firstname" in result.content
    assert "not all workflows were read" in result.content


# ── Forms: write ────────────────────────────────────────────────────────────

_EDIT = [
    {"op": "rename", "name": "Trial licence"},
    {"op": "change_field", "field": "email", "set": {"label": "Work email"}},
    {"op": "remove_field", "field": "lastname"},
]


async def test_a_copy_renamed_with_one_label_and_one_field_less_keeps_every_other_field_identical() -> None:
    portal = _Portal()
    result = await _run(portal, "create_hubspot_form", copy_from=FORM, operations=_EDIT)
    assert not result.is_error, result.content
    expected = _form()["fieldGroups"]
    del expected[1]["fields"][1]
    expected[2]["fields"][0]["label"] = "Work email"
    assert portal.forms[CREATED]["fieldGroups"] == expected
    assert portal.forms[CREATED]["name"] == "Trial licence"
    assert portal.forms[CREATED]["legalConsentOptions"] == _form()["legalConsentOptions"]
    assert portal.forms[FORM] == _form()
    assert "stored this differently" not in result.content


async def test_a_preview_writes_nothing_and_shows_the_difference_of_the_write() -> None:
    portal, persist = _Portal(), RecordingPersist()
    options = {"persist_file_fn": persist}
    preview = await _run(portal, "update_hubspot_form", options, form_id=FORM, operations=_EDIT, preview=True)
    assert portal.writes == []
    assert persist.calls == []
    assert "Flow 8' (ON)" in preview.content
    done = await _run(portal, "update_hubspot_form", options, form_id=FORM, operations=_EDIT)
    assert _changes(preview.content) == _changes(done.content)
    assert "- field email/label: 'Email' -> 'Work email'" in done.content
    assert "field lastname 'Last name' removed" in done.content
    assert [(m, set(b)) for m, _, b in portal.writes] == [("PATCH", {"name", "fieldGroups"})]
    assert json.loads(persist.calls[0][1]) == _form()


async def test_lists_hubspot_returns_in_another_order_are_no_change() -> None:
    portal = _Portal()
    domains = [f"d{n}.example.com" for n in range(40)]
    email = portal.forms[FORM]["fieldGroups"][2]["fields"][0]
    email["validation"] = {"blockedEmailDomains": domains, "useDefaultBlockList": False}
    portal.forms[FORM]["configuration"]["notifyRecipients"] = ["42", "43"]
    answer = portal._forms

    def reordered(method: str, form_id: str, body: Any) -> httpx.Response:
        stored = answer(method, form_id, body).json()
        if method == "GET" and portal.writes:
            stored["configuration"]["notifyRecipients"].reverse()
            stored["fieldGroups"][2]["fields"][0]["validation"]["blockedEmailDomains"].reverse()
        return httpx.Response(200, json=stored)

    portal._forms = reordered  # type: ignore[method-assign]
    operations = [
        {"op": "rename", "name": "Trial licence"},
        {"op": "change_settings", "set": {"configuration/notifyRecipients": ["42", "43", "44"]}},
    ]
    result = await _run(portal, "update_hubspot_form", form_id=FORM, operations=operations)
    assert "stored this differently" not in result.content
    assert 'configuration/notifyRecipients: ["44"] added' in result.content
    assert "example.com" not in result.content


async def test_a_new_editor_form_is_refused_before_the_write_and_a_copy_is_offered() -> None:
    portal = _Portal()
    result = await _run(portal, "update_hubspot_form", form_id=NEW_EDITOR, operations=_EDIT)
    assert result.is_error
    assert portal.writes == []
    assert "new form editor" in result.content
    assert f"create_hubspot_form(copy_from='{NEW_EDITOR}')" in result.content
    copied = await _run(portal, "create_hubspot_form", copy_from=NEW_EDITOR)
    assert not copied.is_error
    assert "embedType" not in portal.writes[0][2]["configuration"]
    assert "Compare the two" in copied.content


async def test_a_form_changed_since_it_was_read_is_not_written() -> None:
    portal = _Portal()
    result = await _run(
        portal, "update_hubspot_form", form_id=FORM, operations=_EDIT, updated_at="2026-01-15T00:00:00Z"
    )
    assert result.is_error
    assert "changed in HubSpot" in result.content
    assert portal.writes == []


async def test_a_refused_write_keeps_the_definition_and_repeats_hubspots_words() -> None:
    portal = _Portal()
    message = {"message": "Invalid input", "errors": [{"message": "Unknown property", "in": "fieldGroups"}]}
    portal.override["PATCH", f"/marketing/v3/forms/{FORM}"] = httpx.Response(400, json=message)
    result = await _run(
        portal, "update_hubspot_form", {"persist_file_fn": RecordingPersist()}, form_id=FORM, operations=_EDIT
    )
    assert result.is_error
    assert "Unknown property (fieldGroups)" in result.content
    assert "Nothing was changed" in result.content
    assert len(result.files or []) == 1


async def test_a_missing_scope_is_named() -> None:
    portal = _Portal()
    portal.override["GET", f"/marketing/v3/forms/{FORM}"] = httpx.Response(403, json={"message": "no"})
    result = await _run(portal, "update_hubspot_form", form_id=FORM, operations=_EDIT)
    assert "private app scope is forms" in result.content


async def test_a_form_is_created_from_nothing_and_listed_at_once() -> None:
    portal = _Portal()
    _, executor = _tools()
    fields = [
        {"op": "add_field", "definition": {"name": "email", "fieldType": "email", "label": "Email"}},
        {"op": "add_field", "definition": {"name": "size", "fieldType": "radio", "options": ["small", "large"]}},
    ]
    with fake_api(portal):
        await call(executor, "list_hubspot_forms")
        result = await call(executor, "create_hubspot_form", name="New one", operations=fields)
        listed = await call(executor, "list_hubspot_forms")
    assert not result.is_error, result.content
    stored = portal.forms[CREATED]
    assert [f["name"] for g in stored["fieldGroups"] for f in g["fields"]] == ["email", "size"]
    assert stored["fieldGroups"][1]["fields"][0]["options"][1] == {
        "label": "large",
        "displayOrder": 1,
        "value": "large",
    }
    assert "New one" in str(getattr(listed, "content", listed))


async def test_a_form_is_created_from_a_kept_file() -> None:
    portal = _Portal()
    context, file_id = file_context_with(json.dumps(_form()).encode(), "form.json", "application/json")
    _, executor = _tools()
    executor.file_context = context
    with fake_api(portal):
        result = await call(executor, "create_hubspot_form", definition_file_id=file_id)
    assert not result.is_error, result.content
    assert portal.forms[CREATED]["fieldGroups"] == _form()["fieldGroups"]


@pytest.mark.parametrize(
    ("arguments", "why"),
    [
        ({}, "pass name"),
        ({"name": "Empty"}, "a form needs a field"),
        ({"copy_from": FORM, "definition": {"name": "x"}}, "pass only one of"),
        ({"copy_from": "nothing"}, "pass form_id"),
        ({"name": "x", "definition": "{"}, "not valid JSON"),
    ],
)
async def test_a_form_that_cannot_be_created_is_refused(arguments: dict[str, Any], why: str) -> None:
    portal = _Portal()
    result = await _run(portal, "create_hubspot_form", **arguments)
    assert result.is_error
    assert why in result.content
    assert portal.writes == []


async def test_deleting_a_form_names_its_workflows_and_keeps_its_definition() -> None:
    portal, persist = _Portal(), RecordingPersist()
    options = {"persist_file_fn": persist}
    preview = await _run(portal, "delete_hubspot_form", options, form_id=FORM, preview=True)
    assert "Flow 8' (ON)" in preview.content
    assert FORM in portal.forms
    done = await _run(portal, "delete_hubspot_form", options, form_id=FORM)
    assert not done.is_error
    assert FORM not in portal.forms
    assert json.loads(persist.calls[0][1]) == _form()


def _names(form: dict[str, Any]) -> list[list[str]]:
    return [[f["name"] for f in g["fields"]] for g in form["fieldGroups"]]


def test_fields_are_added_moved_and_removed_where_asked() -> None:
    form = edit_form(
        _form(),
        [
            {
                "op": "add_field",
                "definition": {"name": "phone", "fieldType": "phone"},
                "after": "email",
                "same_row": True,
            },
            {"op": "move_field", "field": "source", "after": "start"},
            {"op": "remove_field", "field": "state"},
            {"op": "set_text", "row": 2, "html": ""},
        ],
    )
    assert _names(form) == [["source"], ["firstname", "lastname"], ["email", "phone"], ["country"]]
    assert form["fieldGroups"][3]["fields"][0]["dependentFields"] == []


def test_a_moved_field_is_said_as_an_order() -> None:
    moved = edit_form(_form(), [{"op": "move_field", "field": "email", "after": "start"}])
    assert form_differences(_form(), moved) == [
        "- order of the fields: firstname, lastname, email, country, source -> email, firstname, lastname, country, source"
    ]


def test_texts_and_settings_are_changed() -> None:
    form = edit_form(
        _form(),
        [
            {"op": "set_text", "row": 1, "html": "<p>Hello</p>"},
            {"op": "set_text", "html": "<p>Last</p>"},
            {"op": "change_settings", "set": {"displayOptions/submitButtonText": "Go"}},
        ],
    )
    assert [g.get("richText") for g in form["fieldGroups"]][:: len(form["fieldGroups"]) - 1] == [
        "<p>Hello</p>",
        "<p>Last</p>",
    ]
    lines = form_differences(_form(), form)
    assert "- displayOptions/submitButtonText: 'Send' -> 'Go'" in lines
    assert any(line.startswith("- text between the fields") for line in lines)


@pytest.mark.parametrize(
    ("operation", "why"),
    [
        ({"op": "remove_field", "field": "nope"}, "has no field 'nope'"),
        ({"op": "remove_field"}, "pass field"),
        ({"op": "move_field", "field": "state"}, "conditional field"),
        ({"op": "move_field", "field": "email", "after": "email"}, "after itself"),
        ({"op": "add_field", "definition": {"name": "email", "fieldType": "email"}}, "already has a field"),
        ({"op": "add_field", "definition": {"name": "x", "fieldType": "magic"}}, "fieldType, one of"),
        ({"op": "add_field", "definition": {"name": "x", "fieldType": "radio"}}, "needs options"),
        ({"op": "set_text", "row": 9, "html": "x"}, "from 1 to 5"),
        ({"op": "set_text", "row": 0, "html": "x"}, "from 1 to 5"),
        ({"op": "set_text"}, "pass html"),
        ({"op": "rename"}, "pass name"),
        ({"op": "change_settings", "set": {"id": "x"}}, "HubSpot sets it"),
        ({"op": "change_settings", "set": {"colour": "x"}}, "settings start with"),
        ({"op": "explode"}, "op must be one of"),
    ],
)
def test_a_form_change_that_cannot_be_applied_says_why(operation: dict[str, Any], why: str) -> None:
    with pytest.raises(DefinitionChangeError, match=why):
        edit_form(_form(), [operation])


def test_a_property_there_for_two_objects_is_named_with_its_object() -> None:
    form = _form()
    form["fieldGroups"].append(
        {"groupType": "default_group", "fields": [_field("email", "Company", objectTypeId="0-2")]}
    )
    with pytest.raises(DefinitionChangeError, match="0-1/email, 0-2/email"):
        edit_form(form, [{"op": "remove_field", "field": "email"}])
    assert _names(edit_form(form, [{"op": "remove_field", "field": "0-2/email"}])) == _names(_form())


# ── Marketing emails ────────────────────────────────────────────────────────


async def test_an_email_is_read_with_its_tokens_and_its_workflows() -> None:
    result = await _run(_Portal(), "get_hubspot_marketing_email", email_id=EMAIL)
    text = result.content
    for shown in ("Subject: Your trial key", "Preview text: Open to start", "Team <team@example.com>", "Flow 8' (ON)"):
        assert shown in text
    assert "- {{ contact.firstname }} (in body)" in text
    assert "- {{ contact.trial_key }} (in body)" in text
    assert text.index("Welcome") < text.index("Your key: {{")
    assert "Your key: old" not in text
    assert "Its draft differs" not in text


async def test_replacing_one_token_leaves_the_rest_of_the_body_byte_identical() -> None:
    portal, persist = _Portal(), RecordingPersist()
    asked = [{"op": "replace", "find": "{{ contact.trial_key }}", "replace": "{{ contact.licence }}"}]
    arguments = {"email_id": EMAIL, "operations": asked}
    options = {"persist_file_fn": persist}
    preview = await _run(portal, "update_hubspot_marketing_email", options, preview=True, **arguments)
    assert portal.writes == []
    assert "Flow 8' (ON)" in preview.content
    done = await _run(portal, "update_hubspot_marketing_email", options, **arguments)
    assert not done.is_error, done.content
    assert _changes(preview.content) == _changes(done.content)
    expected = _email()["content"]
    expected["widgets"]["module-1-0-0"]["body"]["html"] = _BODY.replace("contact.trial_key", "contact.licence")
    assert portal.writes == [("PATCH", f"/marketing/v3/emails/{EMAIL}/draft", {"content": expected})]
    assert portal.live[EMAIL] == _email()
    assert json.loads(persist.calls[0][1]) == _email()
    read = await _run(portal, "get_hubspot_marketing_email", email_id=EMAIL)
    assert "Its draft differs from what is live" in read.content


@pytest.mark.parametrize(
    ("operation", "why"),
    [
        ({"op": "replace", "find": "absent", "replace": "x"}, "is not in the email"),
        ({"op": "replace", "find": "Your", "replace": "My"}, "is there 2 times"),
        ({"op": "replace", "find": "Open", "replace": "x", "in": "subject"}, "is not in the subject"),
        ({"op": "replace", "find": "10px", "replace": "20px"}, "is not in the email"),
        ({"op": "replace", "find": "", "replace": "x"}, "pass find"),
        ({"op": "replace", "find": "Open", "replace": "x", "in": "footer"}, "in is one of"),
        ({"op": "set_text", "in": "body", "value": "x"}, "changed with replace"),
        ({"op": "change_settings", "set": {"content/widgets": {}}}, "use replace"),
        ({"op": "change_settings", "set": {"state": "PUBLISHED"}}, "HubSpot sets it"),
    ],
)
async def test_an_email_change_that_cannot_be_applied_writes_nothing(operation: dict[str, Any], why: str) -> None:
    portal = _Portal()
    result = await _run(portal, "update_hubspot_marketing_email", email_id=EMAIL, operations=[operation])
    assert result.is_error
    assert why in result.content
    assert portal.writes == []


def test_subject_preview_text_and_sender_are_set() -> None:
    bare = _email()
    del bare["content"]["widgets"]["preview_text"]
    changed = edit_email(
        bare,
        [
            {"op": "set_text", "in": "subject", "value": "Hello"},
            {"op": "set_text", "in": "preview_text", "value": "Read me"},
            {"op": "change_settings", "set": {"from/fromName": "Sales"}},
            {"op": "replace", "find": "</p>", "replace": "</p>\n", "all": True},
        ],
    )
    assert (changed["subject"], changed["from"]["fromName"]) == ("Hello", "Sales")
    assert changed["content"]["widgets"]["preview_text"]["body"]["value"] == "Read me"
    assert changed["content"]["widgets"]["module-1-0-0"]["body"]["html"].count("</p>\n") == 2


async def test_the_plain_text_version_that_keeps_the_old_text_is_named() -> None:
    portal = _Portal()
    portal.live[EMAIL]["content"]["plainTextVersion"] = "Your key: {{ contact.trial_key }}"
    asked = [{"op": "replace", "find": "{{ contact.trial_key }}", "replace": "x"}]
    result = await _run(portal, "update_hubspot_marketing_email", email_id=EMAIL, operations=asked)
    assert "plain text version still holds" in result.content


async def test_an_email_is_copied_then_changed_and_the_original_is_left() -> None:
    portal = _Portal()
    asked = [{"op": "replace", "find": "Welcome", "replace": "Hello"}]
    preview = await _run(
        portal, "copy_hubspot_marketing_email", email_id=EMAIL, name="One", operations=asked, preview=True
    )
    assert "'<h1>Welcome</h1>' -> '<h1>Hello</h1>'" in preview.content
    assert portal.writes == []
    result = await _run(portal, "copy_hubspot_marketing_email", email_id=EMAIL, name="One", operations=asked)
    assert not result.is_error, result.content
    assert portal.drafts[COPY]["content"]["widgets"]["module-0-0-0"]["body"]["html"] == "<h1>Hello</h1>"
    assert portal.drafts[COPY]["name"] == "One"
    assert portal.live[EMAIL] == _email()


async def test_a_copy_whose_change_failed_is_still_named() -> None:
    portal = _Portal()
    portal.override["PATCH", f"/marketing/v3/emails/{COPY}/draft"] = httpx.Response(400, json={"message": "Bad"})
    asked = [{"op": "replace", "find": "Welcome", "replace": "Hello"}]
    result = await _run(portal, "copy_hubspot_marketing_email", email_id=EMAIL, operations=asked)
    assert result.is_error
    assert f"Created marketing email {COPY}" in result.content


async def test_publishing_previews_what_goes_live_and_says_what_it_does() -> None:
    portal = _Portal()
    portal.drafts[EMAIL] = _email(subject="New subject")
    preview = await _run(portal, "publish_hubspot_marketing_email", email_id=EMAIL, preview=True)
    assert "'Your trial key' -> 'New subject'" in preview.content
    assert "puts this version live" in preview.content
    assert portal.writes == []
    done = await _run(portal, "publish_hubspot_marketing_email", email_id=EMAIL)
    assert not done.is_error
    assert portal.live[EMAIL]["subject"] == "New subject"


_NO_CHANGE = "The draft holds no change from what is live."


def _with(style: Any = None, to: Any = None, sections: int = 1, **changes: Any) -> dict[str, Any]:
    """An email whose sections hold *style*; None leaves ``style`` or ``to`` out."""
    email = _email(**changes)
    held = {} if style is None else {"style": style}
    email["content"]["flexAreas"]["main"]["sections"] = [{"id": f"section-{n}"} | held for n in range(sections)]
    return email if to is None else email | {"to": to}


_NULLS = {"backgroundImage": None, "backgroundImageType": None}
_STYLE = "content/flexAreas/main/sections/0/style"


@pytest.mark.parametrize(
    ("live", "draft"),
    [
        (_with({"color": "red", **_NULLS}, sections=2), _with({"color": "red"}, sections=2)),
        (_with({"color": "red"}), _with({"color": "red", **_NULLS})),
        (_with(_NULLS), _with()),
        (_with(_NULLS), _with({})),
        (_with({"image": _NULLS}), _with()),
        (_with(language=None), _with()),
        (_with(to={"contactIds": {}, "limitSendFrequency": False}), _with(to={"contactIds": {}})),
        (_with(to={"limitSendFrequency": False}), _with(to={"limitSendFrequency": None})),
        (_with(to={"limitSendFrequency": False}), _with()),
    ],
)
async def test_a_draft_that_leaves_out_empty_fields_holds_no_change(
    live: dict[str, Any], draft: dict[str, Any]
) -> None:
    portal = _Portal()
    portal.live[EMAIL], portal.drafts[EMAIL] = live, draft
    read = await _run(portal, "get_hubspot_marketing_email", email_id=EMAIL)
    assert not read.is_error, read.content
    assert "Its draft differs" not in read.content
    assert _NO_CHANGE not in read.content
    preview = await _run(portal, "publish_hubspot_marketing_email", email_id=EMAIL, preview=True)
    assert "Changes that go live" not in preview.content
    assert _NO_CHANGE in preview.content
    assert "To publish it, call again" in preview.content
    assert portal.writes == []


@pytest.mark.parametrize(
    ("live", "draft", "line"),
    [
        (_with(_NULLS), _with(subject="Hello"), "- subject: 'Your trial key' -> 'Hello'"),
        (_with(_NULLS), _with() | {"from": {"fromName": "Sales", "replyTo": "team@example.com"}}, "- from/fromName: "),
        (_with(to={"contactIds": {"include": ["1"]}}), _with(to={"contactIds": {"include": ["2"]}}), "- to/contactIds"),
        (_with({"color": "red", **_NULLS}), _with(_NULLS), f"- {_STYLE}/color: "),
        (_with({"color": "red"}), _with({"color": None}), f"- {_STYLE}/color: "),
        (_with({"color": None}), _with({"color": "red"}), f"- {_STYLE}/color: "),
        (_with({}), _with(), f"- {_STYLE}: "),
        (_with({"images": []}), _with({}), f"- {_STYLE}/images: "),
        (_with({"images": [None]}), _with({"images": []}), f"- {_STYLE}/images: "),
        (_with({"bold": False}), _with({}), f"- {_STYLE}/bold: "),
        (_with(to={"limitSendFrequency": True}), _with(to={}), "- to/limitSendFrequency: "),
        (_with(to={"limitSendFrequency": False}), _with(to={"limitSendFrequency": True}), "- to/limitSendFrequency: "),
        (_with(_NULLS), _with(sections=2), "- content/flexAreas/main/sections: "),
    ],
)
async def test_a_change_waiting_in_the_draft_is_the_only_one_listed(
    live: dict[str, Any], draft: dict[str, Any], line: str
) -> None:
    portal = _Portal()
    portal.live[EMAIL], portal.drafts[EMAIL] = live, draft
    pending = pending_changes(live, draft)
    assert len(pending) == 1, pending
    assert pending[0].startswith(line)
    read = await _run(portal, "get_hubspot_marketing_email", email_id=EMAIL)
    assert f"Its draft differs from what is live (live -> draft):\n{pending[0]}" in read.content
    preview = await _run(portal, "publish_hubspot_marketing_email", email_id=EMAIL, preview=True)
    assert f"Changes that go live (live -> draft):\n{pending[0]}" in preview.content
    assert _NO_CHANGE not in preview.content


async def test_a_changed_body_text_is_listed_without_the_empty_fields() -> None:
    live, draft = _with(_NULLS), _with()
    draft["content"]["widgets"]["module-0-0-0"]["body"]["html"] = "<h1>Hello</h1>"
    assert pending_changes(live, draft) == [
        "- content/widgets/module-0-0-0/body/html: '<h1>Welcome</h1>' -> '<h1>Hello</h1>'"
    ]


def test_comparing_a_draft_leaves_both_emails_as_they_are() -> None:
    live, draft = _with(_NULLS, to={"limitSendFrequency": False}), _with()
    kept = copy.deepcopy((live, draft))
    assert pending_changes(live, draft) == []
    assert (live, draft) == kept


async def test_an_empty_value_written_by_an_edit_is_still_shown() -> None:
    assert email_differences(_with(_NULLS), _with({})) == [
        f"- {_STYLE}/backgroundImage: null removed",
        f"- {_STYLE}/backgroundImageType: null removed",
    ]
    asked = [{"op": "change_settings", "set": {"to/limitSendFrequency": False}}]
    portal = _Portal()
    portal.live[EMAIL] = _with(to={"contactIds": {}})
    preview = await _run(portal, "update_hubspot_marketing_email", email_id=EMAIL, operations=asked, preview=True)
    assert "- to/limitSendFrequency: false added" in preview.content


async def test_publishing_a_regular_email_says_it_is_sent() -> None:
    portal = _Portal()
    portal.live[EMAIL] = _email(type="BATCH_EMAIL", to={"contactIlsLists": {"include": ["55"]}})
    preview = await _run(portal, "publish_hubspot_marketing_email", email_id=EMAIL, preview=True)
    assert "Publishing SENDS this email" in preview.content
    assert "lists 55" in preview.content


async def test_a_refused_publication_keeps_the_draft_and_says_what_it_needs() -> None:
    portal = _Portal()
    portal.override["POST", f"/marketing/v3/emails/{EMAIL}/publish"] = httpx.Response(403, json={"message": "no"})
    result = await _run(portal, "publish_hubspot_marketing_email", email_id=EMAIL)
    assert result.is_error
    assert "its draft is kept" in result.content
    assert "Marketing Hub Enterprise or the transactional email add-on" in result.content
    assert "publish it in HubSpot" in result.content


async def test_an_unanswered_publication_is_not_said_to_have_failed() -> None:
    portal = _Portal()
    portal.override["POST", f"/marketing/v3/emails/{EMAIL}/publish"] = httpx.Response(500, json={"message": "x"})
    result = await _run(portal, "publish_hubspot_marketing_email", email_id=EMAIL)
    assert result.is_error
    assert "is unknown" in result.content
