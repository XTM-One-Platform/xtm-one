"""The runnable frame of an HTML artifact (#5248).

A blob: or srcdoc frame inherits the app's policy (``script-src 'self'``), so an
artifact's inline scripts never ran. The panel frames a shell the backend serves
with its own policy: scripts run, nothing reaches the network, only the platform
frames it, and the ``sandbox`` directive keeps the origin opaque even when the
shell is opened on its own. The middleware never replaces a handler's policy.
"""

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.v1 import chat_artifacts
from app.core.csp import ContentSecurityPolicyMiddleware


def _directives(policy: str) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for part in policy.split(";"):
        name, *sources = part.split()
        out[name] = sources
    return out


def _client() -> TestClient:
    app = FastAPI()
    app.include_router(chat_artifacts.router, prefix="/api/v1/chat")
    return TestClient(ContentSecurityPolicyMiddleware(app))


def test_the_frame_is_served_without_auth_or_data_with_its_own_enforced_policy():
    response = _client().get("/api/v1/chat/artifacts/frame")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert response.headers["content-security-policy"] == chat_artifacts.ARTIFACT_FRAME_POLICY
    assert "content-security-policy-report-only" not in response.headers
    assert response.headers["referrer-policy"] == "no-referrer"
    assert "xtm-artifact-frame-ready" in response.text and "xtm-artifact-page" in response.text


def test_the_frame_policy_runs_scripts_and_reaches_no_network():
    policy = _directives(chat_artifacts.ARTIFACT_FRAME_POLICY)
    assert policy["default-src"] == ["'none'"]
    assert "'unsafe-inline'" in policy["script-src"]
    assert "connect-src" not in policy
    assert policy["form-action"] == ["'none'"]
    assert policy["frame-ancestors"] == ["'self'"]
    assert policy["sandbox"] == ["allow-scripts"]
    for name, sources in policy.items():
        if name == "frame-ancestors":
            continue
        for source in sources:
            assert not source.startswith(("http", "'self'", "*")), (name, source)


def test_the_shell_writes_only_what_its_parent_posts():
    page = chat_artifacts.ARTIFACT_FRAME_PAGE
    assert "e.source!==parent" in page
    assert 'd.type!=="xtm-artifact-page"' in page
    assert "fetch(" not in page and "XMLHttpRequest" not in page
