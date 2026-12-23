# SPDX-License-Identifier: Apache-2.0

"""No notification source is dropped by the bell (#6552).

* a sign-in request reaches the bell of the person asked, opening the integration;
* every ``notification_source`` written under ``backend/app`` has a kind of its
  own, is declared in ``NOTICE_SOURCES``, or is listed in ``HIDDEN_SOURCES``;
* a ``notice`` opens its own page, never an address outside the app nor a page
  that no longer exists, and only the declared ones ring a phone.
"""

from __future__ import annotations

import ast
import re
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

import app.services.audit as audit
import app.services.notify as notify
from app.services import mobile_push, work_item_notify
from app.services import notification_feed as feed

APP = Path(feed.__file__).resolve().parents[1]
APP_TSX = Path(__file__).resolve().parents[2] / "frontend" / "src" / "App.tsx"
TYPES_TS = APP_TSX.parent / "types" / "index.ts"
UID = "22222222-2222-4222-8222-222222222222"


def _row(title="Title", summary="Summary", agent_name=None, **metadata):
    return SimpleNamespace(
        id="11111111-1111-4111-8111-111111111111",
        user_id=uuid.UUID(UID),
        activity_type="notification",
        agent_name=agent_name,
        title=title,
        summary=summary,
        extra_data=metadata,
        created_at="2026-12-23T08:00:00+00:00",
    )


@pytest.fixture
def written(monkeypatch) -> list:
    """The rows ``notify_web_user`` is asked to write, as the bell reads them."""
    rows: list = []

    async def _notify(_db, user_id, *, title, summary=None, source_label=None, extra_data=None, **_kw):
        rows.append((str(user_id), _row(title, summary, source_label, **(extra_data or {}))))

    async def _audit(_db, **_kw):
        return None

    monkeypatch.setattr(notify, "notify_web_user", _notify)
    monkeypatch.setattr(audit, "log_audit", _audit)
    return rows


# --- the sign-in request ------------------------------------------------------


class _Db:
    def __init__(self, row=None):
        self.row = row

    async def execute(self, _statement):
        return SimpleNamespace(scalar_one_or_none=lambda: self.row)

    def add(self, obj):
        self.row = obj

    async def flush(self):
        return None


def _person(name):
    return SimpleNamespace(id=uuid.uuid4(), full_name=name, email=f"{name}@example.com", role="user", is_active=True)


async def test_a_sign_in_request_is_in_the_bell_and_opens_the_integration(written):
    from app.services import integration_sign_in_handoff as handoff

    owner, signer = _person("owner"), _person("signer")
    integration = SimpleNamespace(id=uuid.uuid4(), name="Signature service", auth_type="oauth", user_id=owner.id)
    db = _Db()
    await handoff.request_handoff(db, integration=integration, actor=owner, signer=signer)
    ((to, row),) = written
    item = feed.present_activity(row, flows_enabled=False)
    assert to == str(signer.id)
    assert item is not None
    assert (item.kind, item.route) == ("integration_sign_in", f"/integrations/{integration.id}")
    assert item.title == "Sign in to 'Signature service'"
    assert feed.is_unread(item, read_at=None, dismissed=set())
    assert feed.rings_phone(row, item)

    # Withdrawn, the signer cannot open the integration any more: the list.
    written.clear()
    await handoff.cancel_handoff(db, integration=integration, actor=owner)
    ((to, row),) = written
    assert to == str(signer.id)
    assert feed.present_activity(row, flows_enabled=False).route == "/integrations"


async def test_a_teams_message_not_sent_is_in_the_bell(written):
    item_id = uuid.uuid4()
    item = SimpleNamespace(id=item_id, user_id=UID, title="Weekly brief")
    await work_item_notify._give_up_on_web(None, item, {"user": "a@example.com"}, "Graph 403")
    ((_, row),) = written
    entry = feed.present_activity(row, flows_enabled=False)
    assert (entry.kind, entry.route) == ("notice", f"/tasks/work-items/{item_id}")


# --- every source written in the backend ---------------------------------------


def _written_sources() -> dict[str, set[str]]:
    """Each source written as ``{"notification_source": ...}``, with the files writing it."""
    found: dict[str, set[str]] = {}
    for path in sorted(APP.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        if "notification_source" not in text:
            continue
        tree = ast.parse(text)
        constants: dict[str, str] = {}
        for node in tree.body:
            targets = node.targets if isinstance(node, ast.Assign) else [getattr(node, "target", None)]
            value = getattr(node, "value", None)
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                constants.update({t.id: value.value for t in targets if isinstance(t, ast.Name)})
        for node in ast.walk(tree):
            if not isinstance(node, ast.Dict):
                continue
            for key, value in zip(node.keys, node.values, strict=True):
                if not (isinstance(key, ast.Constant) and key.value == "notification_source"):
                    continue
                source = value.value if isinstance(value, ast.Constant) else constants.get(getattr(value, "id", ""))
                where = f"{path.relative_to(APP)}:{value.lineno}"
                assert isinstance(source, str), f"{where}: write the source as a literal or a constant of the module"
                found.setdefault(source, set()).add(where)
    return found


def test_every_source_written_is_presented_or_explicitly_hidden():
    written = _written_sources()
    # The collection sees the writers (literals and module constants alike).
    assert {"agent", "integration_sign_in_handoff", "unpriced_models", "user_deactivation"} <= set(written)
    dropped, undeclared = {}, {}
    for source, where in written.items():
        if source in feed.HIDDEN_SOURCES:
            continue
        item = feed.present_activity(_row(notification_source=source, flow_run_id=UID), flows_enabled=True)
        if item is None:
            dropped[source] = where
        elif item.kind == "notice" and source not in feed.NOTICE_SOURCES:
            undeclared[source] = where
        else:
            assert item.kind in feed.NOTIFICATION_KINDS
    assert not dropped, f"the bell drops these sources: {dropped}"
    assert not undeclared, (
        f"declare these in notification_feed.NOTICE_SOURCES (route, phone) or HIDDEN_SOURCES: {undeclared}"
    )
    assert set(feed.NOTICE_SOURCES) <= set(written), "a declared source nobody writes any more"


def test_a_source_nobody_declared_is_shown_but_never_pushed():
    row = _row(notification_source="brand_new", path="/agents")
    item = feed.present_activity(row, flows_enabled=False)
    assert (item.kind, item.route) == ("notice", "/agents")
    assert not feed.rings_phone(row, item)


def test_a_hidden_source_and_a_flow_behind_its_flag_stay_out(monkeypatch):
    monkeypatch.setattr(feed, "HIDDEN_SOURCES", frozenset({"quiet"}))
    assert feed.present_activity(_row(notification_source="quiet"), flows_enabled=True) is None
    for source in ("flow", "flow_hitl"):
        assert feed.present_activity(_row(notification_source=source), flows_enabled=False) is None
    assert feed.present_activity(_row(run_id=UID), flows_enabled=True) is None  # a run's own row


# --- where a notice leads --------------------------------------------------------


@pytest.mark.parametrize(
    ("source", "path", "route"),
    [
        ("integration_invalid", f"/integrations/{UID}", f"/integrations/{UID}"),
        ("integration_invalid", "https://evil.example", "/integrations"),
        ("integration_invalid", "//evil.example", "/integrations"),
        ("integration_invalid", None, "/integrations"),
        # Rows written before #6552, whose pages have moved.
        ("user_deactivation", f"/users/{UID}", f"/users-and-groups/users/{UID}"),
        ("assignment_queue_starvation", "/assignments", "/operations/executions"),
    ],
)
def test_a_notice_opens_a_page_of_the_app(source, path, route):
    assert feed.present_activity(_row(notification_source=source, path=path), flows_enabled=False).route == route


def _written_paths() -> set[str]:
    """The literal ``path`` written beside a notice's source, its placeholders filled with an id."""
    paths: set[str] = set()
    for where in {w for s, files in _written_sources().items() if s in feed.NOTICE_SOURCES for w in files}:
        tree = ast.parse((APP / where.rsplit(":", 1)[0]).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Dict):
                continue
            entries = {k.value: v for k, v in zip(node.keys, node.values, strict=True) if isinstance(k, ast.Constant)}
            value = entries.get("path")
            if "notification_source" not in entries or value is None:
                continue
            if isinstance(value, ast.JoinedStr):
                paths.add("".join(p.value if isinstance(p, ast.Constant) else UID for p in value.values))
            elif isinstance(value, ast.Constant):
                paths.add(value.value)
    return paths


@pytest.mark.skipif(not APP_TSX.exists(), reason="frontend not in this checkout")
def test_every_notice_route_is_a_page_of_the_frontend():
    patterns = []
    for path in re.findall(r'<Route\s+path="(/[^"]*)"', APP_TSX.read_text(encoding="utf-8")):
        regex = re.sub(r":[A-Za-z]+", r"[^/?]+", re.sub(r"/:[A-Za-z]+\?", r"(?:/[^/?]+)?", path))
        patterns.append(re.compile(f"^{regex}$"))
    routes = {n.route for n in feed.NOTICE_SOURCES.values()} | {feed.UNDECLARED_NOTICE.route} | _written_paths()
    assert f"/users-and-groups/users/{UID}" in routes
    missing = sorted(r for r in routes if not any(p.match(r) for p in patterns))
    assert not missing, f"notices that open no page: {missing}"


@pytest.mark.skipif(not TYPES_TS.exists(), reason="frontend not in this checkout")
def test_the_frontend_knows_the_same_kinds():
    declaration = re.search(r"export type NotificationKind =([^;]+);", TYPES_TS.read_text(encoding="utf-8"))
    assert declaration is not None
    assert set(re.findall(r'"([a-z_]+)"', declaration.group(1))) == set(feed.NOTIFICATION_KINDS)


# --- the phone ----------------------------------------------------------------------


@pytest.mark.usefixtures("mobile_companion_enabled")
@pytest.mark.parametrize(
    ("source", "pushed"),
    [
        ("integration_sign_in_handoff", True),
        ("api_key", True),
        *[(source, notice.phone) for source, notice in feed.NOTICE_SOURCES.items()],
    ],
)
async def test_only_what_waits_on_the_person_rings_the_phone(monkeypatch, source, pushed):
    row = _row(notification_source=source)
    sent: list = []

    async def _has_phone(_db, _user_id):
        return True

    async def _push(_db, _owner, item, **_kw):
        sent.append(item.kind)
        return {"sent": 1}

    async def _get(_model, _key):
        return row

    monkeypatch.setattr(mobile_push, "_has_phone", _has_phone)
    monkeypatch.setattr(mobile_push, "push_item_to_user", _push)
    await mobile_push.deliver_queued_push(
        SimpleNamespace(get=_get), user_id=UID, ref_kind="activity", ref_id=str(row.id)
    )
    assert bool(sent) is pushed


def test_the_notices_that_ring_the_phone_are_chosen():
    assert {source for source, notice in feed.NOTICE_SOURCES.items() if notice.phone} == {
        "integration_invalid",
        "integration_a2a_credential",
        "agentic_quota_exhausted",
        "assignment_queue_starvation",
        "embedding_default_cleared",
        "work_item_decision_unreachable",
    }
