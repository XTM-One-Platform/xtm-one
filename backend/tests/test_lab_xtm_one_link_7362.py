"""The PR-head labs connected to a real XTM One: [service.lab-<product>-xtmone] and ``xtm_one.py`` (#7362).

One switch, ``LAB_XTM_ONE=live``, shared by the three PR-head scripts: the product registers with the XTM One the
``lab`` service runs in the same pod. These pin the declarations, the settings each product gets with the switch on
and off, the stores started once, the ports of each pod, and a start that ends when the chat route never answers.
"""

from __future__ import annotations

import http.server
import importlib.util
import json
import re
import threading
import urllib.error
import urllib.request

import pytest

from app.services.sandbox_workspace import checks
from tests.test_lab_seed_declarations import CHECKS, LAB, _services

SCRIPTS = {
    "opencti": LAB.parent / "opencti_pr_head.py",
    "openaev": LAB.parent / "openaev_pr_head.py",
    "opencrq": LAB.parent / "opencrq_pr_head.py",
}
#: The service each connected one copies, and the ports its script opens beside the declared one.
TWINS = {"opencti": "lab-opencti-pr-head", "openaev": "lab-openaev", "opencrq": "lab-opencrq"}
SCRIPT_PORTS = {
    "opencti": ("VITE_PORT", "BACKEND_PORT", "XTM_STUB_PORT"),
    "openaev": ("VITE_PORT", "BACKEND_PORT", "OPENCTI_STUB_PORT"),
    "opencrq": ("VITE_PORT", "BACKEND_PORT", "HEALTH_PORT"),
}
#: Ports the dependencies open beside their declared one: the lab's API, stub model and stores, the S3 console.
LAB_PORTS = ("PG_PORT", "REDIS_PORT", "S3_PORT", "LLM_PORT", "API_PORT", "LAB_OPENAPI_PORT")
S3_CONSOLE_PORT = 9003

pytestmark = pytest.mark.skipif(
    not CHECKS.is_file() or not all(script.is_file() for script in SCRIPTS.values()),
    reason="no .xtm-one next to the backend",
)


def _script(product: str):
    spec = importlib.util.spec_from_file_location(f"lab_{product}_pr_head_link", SCRIPTS[product])
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def live(monkeypatch):
    monkeypatch.setenv("LAB_XTM_ONE", "live")


@pytest.fixture
def off(monkeypatch):
    monkeypatch.delenv("LAB_XTM_ONE", raising=False)


@pytest.mark.parametrize("product", sorted(SCRIPTS))
def test_each_connected_service_is_its_pr_head_lab_beside_the_xtm_one_lab(product):
    services = _services()
    twin, connected = services[TWINS[product]], services[f"lab-{product}-xtmone"]
    for key in ("argv", "port", "image", "ready_path", "ready_log", "session_log", "timeout", "lifetime"):
        assert connected[key] == twin[key], key
    assert connected["depends_on"] == ["lab", *twin.get("depends_on", [])]
    assert connected["env"] == {**twin.get("env", {}), "LAB_XTM_ONE": "live"}
    # Only the connected services turn the switch on: every other lab is as it was.
    on = {name for name, spec in services.items() if "LAB_XTM_ONE" in spec.get("env", {})}
    assert on == {f"lab-{name}-xtmone" for name in SCRIPTS}


@pytest.mark.parametrize("product", sorted(SCRIPTS))
def test_no_two_processes_of_the_pod_open_the_same_port(product):
    specs = checks.load_services(CHECKS.read_text(encoding="utf-8"))
    images = frozenset(spec.image for spec in specs.values())
    chain = checks.service_chain(specs, f"lab-{product}-xtmone", own_images=images)
    module = _script(product)
    ports = [spec.port for spec in chain]
    ports += [getattr(module, name) for name in SCRIPT_PORTS[product]]
    ports += [getattr(module.lab, name) for name in LAB_PORTS]
    ports.append(S3_CONSOLE_PORT)
    assert len(ports) == len(set(ports)), sorted(ports)


def _settings(product: str, module) -> dict[str, str]:
    """The settings *product* reads XTM One from, empty when it is not connected."""
    if product == "opencti":
        return {k: v for k, v in module.backend_env("k" * 44).items() if "XTM_ONE" in k}
    if product == "openaev":
        return {k: v for k, v in module.backend_env().items() if "XTM_ONE" in k}
    return module.local_config()["xtm_one"]


def test_the_switch_on_points_each_product_at_the_xtm_one_of_the_pod(live):
    for product in SCRIPTS:
        module = _script(product)
        values = set(_settings(product, module).values())
        assert {f"http://127.0.0.1:{module.lab.API_PORT}", module.lab.LAB_REGISTRATION_TOKEN} <= values, product
    # The address each product registers and signs its tokens with is its preview, where its keys are served.
    opencti, openaev, opencrq = (_script(name) for name in ("opencti", "openaev", "opencrq"))
    assert opencti.backend_env("k" * 44)["APP__BASE_URL"] == f"http://localhost:{opencti.PORT}"
    assert openaev.backend_env()["OPENAEV_BASE_URL"] == f"http://localhost:{openaev.PORT}"
    assert opencrq.local_config()["xtm_one"]["platform_url"] == f"http://localhost:{opencrq.PORT}"
    # The counterpart stubs stay connected beside the real XTM One.
    assert "XTM__OPENAEV_URL" in opencti.backend_env("k" * 44)
    assert "SPRING_APPLICATION_JSON" in openaev.backend_env()


def test_the_switch_off_leaves_each_product_unconnected(off):
    assert _settings("opencti", _script("opencti")) == {}
    assert _settings("openaev", _script("openaev")) == {}
    module = _script("opencrq")
    assert _settings("opencrq", module) == {
        "url": "http://127.0.0.1:9",
        "token": "lab",
        "platform_url": f"http://localhost:{module.PORT}",
    }


def test_opencti_keeps_the_credentials_of_the_browser_only_when_connected(monkeypatch):
    module = _script("opencti")
    sent = [("Host", "preview"), ("Authorization", "Bearer someone"), ("Cookie", "opencti_session=s")]
    monkeypatch.setenv("LAB_XTM_ONE", "live")
    connected = module.forwarded_headers(sent)
    assert connected["Authorization"] == "Bearer someone" and connected["Cookie"] == "opencti_session=s"
    assert "Authorization" not in module.forwarded_headers([("Host", "preview")])
    monkeypatch.delenv("LAB_XTM_ONE")
    assert module.forwarded_headers(sent)["Authorization"] == f"Bearer {module.ADMIN_TOKEN}"


@pytest.mark.parametrize(("state", "starts"), [("live", 0), ("off", 1)])
@pytest.mark.parametrize("in_image", [True, False])
def test_the_stores_are_started_once_per_pod(monkeypatch, tmp_path, state, starts, in_image):
    link = _script("opencrq").xtm_one
    monkeypatch.setenv("LAB_XTM_ONE", state)
    calls = {"start": 0, "install": []}
    baked, cached = tmp_path / "baked", tmp_path / "cache" / "stores"
    held = {baked} if in_image else set()

    def install(dest):
        calls["install"].append(dest)
        held.add(dest)

    def start_stores():
        calls["start"] += 1
        if not in_image:
            install(cached)

    monkeypatch.setattr(link.lab, "start_stores", start_stores)
    monkeypatch.setattr(link.lab, "CACHE", tmp_path / "cache")
    monkeypatch.setattr(link.lab.stores, "STORES_DIR", baked)
    monkeypatch.setattr(link.lab.stores, "installed", lambda dest: dest in held)
    monkeypatch.setattr(link.lab.stores, "install", install)
    # The client tools come from the image, else they are unpacked here once: /tmp is each container's own.
    assert link.stores_dir() == (baked if in_image else cached)
    assert calls == {"start": starts, "install": [] if in_image else [cached]}


@pytest.mark.parametrize("product", sorted(SCRIPTS))
def test_the_product_boots_after_the_seed_and_is_up_after_its_chat_answers(product):
    main = SCRIPTS[product].read_text(encoding="utf-8").split("def main() -> None:", 1)[1]
    assert "lab.start_stores()" not in main
    backend = re.search(rf'lab\.spawn\("{product}-back(end)?"', main)
    assert backend and main.index("xtm_one.wait_seeded()") < backend.start()
    assert main.index("serve_forever") < main.index("xtm_one.wait_chat(") < main.index("lab up: ")


class _Answers(http.server.BaseHTTPRequestHandler):
    status = 401

    def log_message(self, *args) -> None:
        return

    def do_GET(self) -> None:
        body = json.dumps({"path": self.path, "detail": "Invalid token"}).encode()
        self.send_response(type(self).status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def _serve(handler) -> tuple[http.server.ThreadingHTTPServer, int]:
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, server.server_address[1]


def test_a_chat_that_never_answers_ends_the_start_with_the_last_answer(live, monkeypatch):
    link = _script("opencrq").xtm_one
    monkeypatch.setattr(link.lab, "CHILDREN", [])
    server, port = _serve(type("Refused", (_Answers,), {"status": 401}))
    try:
        with pytest.raises(SystemExit) as ended:
            link.wait_chat("opencrq", f"http://127.0.0.1:{port}/agents", {}, timeout=0, sleep=lambda _s: None)
    finally:
        server.shutdown()
        server.server_close()
    assert "last answer: 401" in str(ended.value) and "Invalid token" in str(ended.value)
    # Nothing listens there any more: the reason is the connection error, never an endless wait.
    with pytest.raises(SystemExit, match="last answer: no answer"):
        link.wait_chat("opencrq", f"http://127.0.0.1:{port}/agents", {}, timeout=0, sleep=lambda _s: None)


def test_the_wait_ends_on_the_first_200_and_does_nothing_with_the_switch_off(monkeypatch):
    link = _script("opencrq").xtm_one
    monkeypatch.setattr(link.lab, "CHILDREN", [])
    handler = type("Later", (_Answers,), {"status": 401})
    server, port = _serve(handler)
    waits = []

    def sleep(seconds: float) -> None:
        waits.append(seconds)
        handler.status = 200

    monkeypatch.setenv("LAB_XTM_ONE", "live")
    try:
        link.wait_chat("opencrq", f"http://127.0.0.1:{port}/agents", {}, sleep=sleep)
    finally:
        server.shutdown()
        server.server_close()
    assert waits == [link.CHAT_POLL_SECONDS]
    monkeypatch.delenv("LAB_XTM_ONE")
    link.wait_chat("opencrq", f"http://127.0.0.1:{port}/agents", {}, timeout=0)
    link.wait_seeded()


def test_the_preview_serves_the_public_keys_only_when_connected(monkeypatch):
    link = _script("opencrq").xtm_one
    backend, backend_port = _serve(type("Keys", (_Answers,), {"status": 200}))

    class Front(_Answers):
        status = 404

        def do_GET(self) -> None:
            if not link.serve_keys(self, backend_port):
                super().do_GET()

    front, port = _serve(Front)
    try:
        monkeypatch.setenv("LAB_XTM_ONE", "live")
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/xtm/auth/jwks", timeout=10) as response:
            assert json.loads(response.read())["path"] == "/xtm/auth/jwks"
        with pytest.raises(urllib.error.HTTPError):
            urllib.request.urlopen(f"http://127.0.0.1:{port}/xtm/auth/other", timeout=10)
        monkeypatch.delenv("LAB_XTM_ONE")
        with pytest.raises(urllib.error.HTTPError):
            urllib.request.urlopen(f"http://127.0.0.1:{port}/xtm/auth/jwks", timeout=10)
    finally:
        for server in (front, backend):
            server.shutdown()
            server.server_close()


def test_the_lab_says_when_it_is_seeded(monkeypatch):
    lab = _script("opencrq").lab
    monkeypatch.setattr(lab, "LAB_UP", threading.Event())
    server, port = _serve(lab.StubModel)
    url = f"http://127.0.0.1:{port}{lab.LAB_UP_PATH}"
    try:
        with pytest.raises(urllib.error.HTTPError) as starting:
            urllib.request.urlopen(url, timeout=10)
        assert starting.value.code == 503
        lab.LAB_UP.set()
        with urllib.request.urlopen(url, timeout=10) as response:
            assert json.loads(response.read()) == {"up": True}
    finally:
        server.shutdown()
        server.server_close()
