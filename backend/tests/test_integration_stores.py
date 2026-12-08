"""The offline integration stores of the sandbox: ``.xtm-one/stores.py``,
the ``backend-integration`` check and the ``python-dev`` image that bakes them.

Static: the stores themselves start in the image smoke test of
``sandbox-images.yml`` (``--network none``); here the wiring is checked.
"""

from __future__ import annotations

import importlib.util
import io
import json
import re
import sys
import zipfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from app.services.sandbox_workspace import checks

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module")
def stores():
    spec = importlib.util.spec_from_file_location("xtm_stores", ROOT / ".xtm-one" / "stores.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules["xtm_stores"] = module
    spec.loader.exec_module(module)
    return module


def test_every_store_is_pinned_by_sha256(stores):
    assert set(stores.ARTEFACTS) == {"postgres", "postgres-contrib", "redis", "s3"}
    for url, algorithm, digest in stores.ARTEFACTS.values():
        assert url.startswith("https://")
        assert algorithm == "sha256" and re.fullmatch(r"[0-9a-f]{64}", digest), url


def test_installed_reads_the_manifest_of_exactly_the_pins(stores, tmp_path):
    assert not stores.installed(tmp_path)
    (tmp_path / stores.MANIFEST).write_text(json.dumps(stores.pins()), encoding="utf-8")
    assert stores.installed(tmp_path)
    stale = stores.pins()
    stale["redis"]["sha256"] = "0" * 64
    (tmp_path / stores.MANIFEST).write_text(json.dumps(stale), encoding="utf-8")
    assert not stores.installed(tmp_path)


def test_an_image_baked_before_the_contrib_pin_still_serves_the_check(stores, tmp_path):
    """The check needs postgres, redis and s3 at their pins; the labs' contrib archive is optional."""
    assert set(stores.CHECK_ARTEFACTS) == set(stores.ARTEFACTS) - {"postgres-contrib"}
    older = {name: pin for name, pin in stores.pins().items() if name != "postgres-contrib"}
    (tmp_path / stores.MANIFEST).write_text(json.dumps(older), encoding="utf-8")
    assert stores.installed(tmp_path, stores.CHECK_ARTEFACTS)
    assert not stores.installed(tmp_path)
    older["postgres"] = {**older["postgres"], "sha256": "0" * 64}
    (tmp_path / stores.MANIFEST).write_text(json.dumps(older), encoding="utf-8")
    assert not stores.installed(tmp_path, stores.CHECK_ARTEFACTS)
    (tmp_path / stores.MANIFEST).write_text("[]", encoding="utf-8")
    assert not stores.installed(tmp_path, stores.CHECK_ARTEFACTS)


def test_the_check_starts_on_an_image_without_contrib_and_the_smoke_test_refuses_it(stores, tmp_path, monkeypatch):
    older = {name: pin for name, pin in stores.pins().items() if name != "postgres-contrib"}
    (tmp_path / stores.MANIFEST).write_text(json.dumps(older), encoding="utf-8")
    monkeypatch.setattr(stores, "STORES_DIR", tmp_path)
    started = []

    def fake_start_all(dest, run_dir, spawn):
        started.append(dest)
        raise SystemExit("stop here")

    monkeypatch.setattr(stores, "start_all", fake_start_all)
    with pytest.raises(SystemExit, match="stop here"):
        stores.main(["tests/test_x.py"])
    assert started == [tmp_path]
    with pytest.raises(SystemExit, match="python-dev image"):
        stores.main(["--smoke"])


def test_the_contrib_extensions_land_in_the_pgserver_tree(stores):
    prefix = "postgresql-16.14.0-x86_64-unknown-linux-gnu/"
    names = [prefix, f"{prefix}lib/libpq.so", f"{prefix}lib/pgcrypto.so", f"{prefix}share/tsearch_data/english.stop"]
    for extension in stores.CONTRIB_EXTENSIONS:
        names += [
            f"{prefix}lib/{extension}.so",
            f"{prefix}share/extension/{extension}.control",
            f"{prefix}share/extension/{extension}--1.0.sql",
            f"{prefix}share/extension/{extension}--1.0--1.1.sql",
        ]
    names.append(f"{prefix}share/tsearch_data/unaccent.rules")
    members = stores.contrib_members(names)
    assert members[f"{prefix}lib/unaccent.so"] == "lib/postgresql/unaccent.so"
    assert (
        members[f"{prefix}share/extension/unaccent--1.0--1.1.sql"]
        == "share/postgresql/extension/unaccent--1.0--1.1.sql"
    )
    assert members[f"{prefix}share/tsearch_data/unaccent.rules"] == "share/postgresql/tsearch_data/unaccent.rules"
    # Only the listed extensions: pgcrypto needs libcrypto, which the image may not carry.
    assert not any("pgcrypto" in name or "libpq" in name or "english.stop" in name for name in members)


def test_a_contrib_archive_without_an_extension_stops_the_install(stores):
    with pytest.raises(SystemExit, match=r"unaccent\.so"):
        stores.contrib_members(["pg/share/extension/unaccent.control"])


class _Body:
    def __init__(self, data: bytes):
        self.data = data

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self) -> bytes:
        return self.data


def _opener(answers):
    calls = []

    def urlopen(url, timeout):
        calls.append(url)
        answer = answers[len(calls) - 1]
        if isinstance(answer, Exception):
            raise answer
        return _Body(answer)

    return urlopen, calls


def _http_error(stores, code):
    return stores.urllib.error.HTTPError("https://example.test/a.tar.gz", code, "error", None, None)


def test_fetch_retries_a_transient_server_error_with_backoff(stores, monkeypatch):
    data = b"artefact"
    spec = ("https://example.test/a.tar.gz", "sha256", stores.sha256(data).hexdigest())
    urlopen, calls = _opener([_http_error(stores, 504), stores.urllib.error.URLError("reset"), data])
    monkeypatch.setattr(stores.urllib.request, "urlopen", urlopen)
    slept = []
    assert stores.fetch(spec, sleep=slept.append) == data
    assert len(calls) == 3
    assert slept == [stores.FETCH_BACKOFF_SECONDS, stores.FETCH_BACKOFF_SECONDS * 2]


def test_fetch_gives_up_after_the_last_attempt(stores, monkeypatch):
    spec = ("https://example.test/a.tar.gz", "sha256", "0" * 64)
    urlopen, calls = _opener([_http_error(stores, 503)] * stores.FETCH_ATTEMPTS)
    monkeypatch.setattr(stores.urllib.request, "urlopen", urlopen)
    with pytest.raises(stores.urllib.error.HTTPError):
        stores.fetch(spec, sleep=lambda _delay: None)
    assert len(calls) == stores.FETCH_ATTEMPTS


def test_fetch_does_not_retry_a_client_error(stores, monkeypatch):
    spec = ("https://example.test/a.tar.gz", "sha256", "0" * 64)
    urlopen, calls = _opener([_http_error(stores, 404)])
    monkeypatch.setattr(stores.urllib.request, "urlopen", urlopen)
    with pytest.raises(stores.urllib.error.HTTPError):
        stores.fetch(spec, sleep=lambda _delay: None)
    assert len(calls) == 1


def test_without_the_stores_the_check_says_the_image_is_too_old(stores, tmp_path, monkeypatch):
    monkeypatch.setattr(stores, "STORES_DIR", tmp_path)
    with pytest.raises(SystemExit) as exc:
        stores.main(["tests/test_x.py"])
    assert "python-dev image" in str(exc.value)


def test_without_a_manifest_the_check_says_so(stores, tmp_path, monkeypatch):
    monkeypatch.setattr(stores, "STORES_DIR", tmp_path)
    with pytest.raises(SystemExit) as exc:
        stores.main(["tests/test_x.py"])
    assert f"no readable MANIFEST.json under {tmp_path}" in str(exc.value)


def _image_without_contrib_and_on_silo(stores, tmp_path) -> None:
    """An image baked before the contrib pin and with Silo as its S3 store."""
    image = {name: pin for name, pin in stores.pins().items() if name != "postgres-contrib"}
    image["s3"]["url"] = "https://example.invalid/silo_20261026000000.0.0_linux_amd64.tar.gz"
    (tmp_path / stores.MANIFEST).write_text(json.dumps(image), encoding="utf-8")


def test_with_other_pins_the_check_names_both_sides(stores, tmp_path, monkeypatch):
    """An image older or newer than the checkout: the message says which artefact differs, and both ways out.

    Only the artefacts the check needs: the contrib archive the image lacks is not named.
    """
    _image_without_contrib_and_on_silo(stores, tmp_path)
    monkeypatch.setattr(stores, "STORES_DIR", tmp_path)
    with pytest.raises(SystemExit) as exc:
        stores.main(["tests/test_x.py"])
    message = str(exc.value)
    assert "s3: silo_20261026000000.0.0_linux_amd64.tar.gz there, rustfs-linux-x86_64-musl-v1.0.7.zip here" in message
    assert "postgres-contrib:" not in message
    assert "redis:" not in message and "postgres:" not in message
    assert "A checkout older than the image: rebase it" in message
    assert "An image older than the checkout" in message and "published-images.json" in message
    assert "once the deployment runs the python-dev image" in message and "Pools" in message


def test_the_smoke_test_names_every_artefact_that_differs(stores, tmp_path, monkeypatch):
    """The smoke test needs every artefact: the contrib archive the image lacks is named beside s3."""
    _image_without_contrib_and_on_silo(stores, tmp_path)
    monkeypatch.setattr(stores, "STORES_DIR", tmp_path)
    with pytest.raises(SystemExit) as exc:
        stores.main(["--smoke"])
    contrib = stores.PG_CONTRIB[0].rsplit("/", 1)[-1]
    assert f"(postgres-contrib: none there, {contrib} here; s3: silo_" in str(exc.value)


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        (lambda image: image["s3"].update(sha256="0" * 64), "s3: rustfs-linux-x86_64-musl-v1.0.7.zip, another sha256"),
        (
            lambda image: image.update(queue={"url": "https://example.invalid/queue.tar.gz"}),
            "queue: queue.tar.gz there, none here",
        ),
        (lambda image: image.pop("redis"), "redis: none there, dragonfly-x86_64.tar.gz here"),
    ],
)
def test_the_pin_differences_name_every_side(stores, tmp_path, change, expected):
    image = stores.pins()
    change(image)
    (tmp_path / stores.MANIFEST).write_text(json.dumps(image), encoding="utf-8")
    assert stores._pin_differences(tmp_path) == expected


def test_the_pin_differences_of_a_manifest_that_is_no_object(stores, tmp_path):
    (tmp_path / stores.MANIFEST).write_text("[]", encoding="utf-8")
    assert stores._pin_differences(tmp_path) == f"an unreadable MANIFEST.json under {tmp_path}"


def test_the_zip_helper_unpacks_the_named_binary_or_stops(stores, tmp_path):
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as zipped:
        zipped.writestr("rustfs", b"binary")
        zipped.writestr("README.md", b"readme")
    stores._binary_from_zip(archive.getvalue(), "rustfs", tmp_path / "rustfs")
    assert (tmp_path / "rustfs").read_bytes() == b"binary"
    assert (tmp_path / "rustfs").stat().st_mode & 0o777 == 0o755
    with pytest.raises(SystemExit, match="no minio binary"):
        stores._binary_from_zip(archive.getvalue(), "minio", tmp_path / "minio")
    assert not (tmp_path / "minio").exists()


def test_the_smoke_test_finds_the_listeners_off_loopback(stores, tmp_path):
    header = "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"
    (tmp_path / "tcp").write_text(
        header
        + "   0: 0100007F:2328 00000000:0000 0A 00000000:00000000 00:00000000 00000000  1000        0 1\n"  # 127.0.0.1:9000
        + "   1: 00000000:2329 00000000:0000 0A 00000000:00000000 00:00000000 00000000  1000        0 2\n"  # 0.0.0.0:9001
        + "   2: 0200000A:A1B2 0300000A:01BB 01 00000000:00000000 00:00000000 00000000  1000        0 3\n",  # connected
        encoding="ascii",
    )
    (tmp_path / "tcp6").write_text(
        header
        + "   0: 00000000000000000000000001000000:1538 00000000000000000000000000000000:0000 0A 0 0 0 1000 0 4\n"  # [::1]:5432
        + "   1: 0000000000000000FFFF00000100007F:18EB 00000000000000000000000000000000:0000 0A 0 0 0 1000 0 5\n"  # mapped
        + "   2: 00000000000000000000000000000000:2329 00000000000000000000000000000000:0000 0A 0 0 0 1000 0 6\n",  # [::]:9001
        encoding="ascii",
    )
    listening = stores._listening(tmp_path)
    assert [(str(ip), port) for ip, port in listening] == [
        ("127.0.0.1", 9000),
        ("0.0.0.0", 9001),  # noqa: S104 - a parsed row, nothing binds
        ("::1", 5432),
        ("::ffff:127.0.0.1", 6379),
        ("::", 9001),
    ]
    assert stores._off_loopback(listening) == ["0.0.0.0:9001", ":::9001"]


def test_the_smoke_test_stops_without_the_socket_table(stores, tmp_path):
    with pytest.raises(SystemExit, match="cannot be checked"):
        stores._listening(tmp_path)


class _Process:
    returncode = None

    def __init__(self, exits: bool = False):
        if exits:
            self.returncode = 1

    def poll(self):
        return self.returncode


class _Response:
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_the_s3_store_starts_rustfs_on_loopback_with_the_stores_credentials(stores, tmp_path, monkeypatch):
    """Its data directory first, loopback, our credentials, no console, logs to the output, no update check."""
    started, polled = [], []

    def spawn(name, argv, env):
        started.append((name, argv, env, (tmp_path / "run" / "s3").is_dir()))
        return _Process()

    monkeypatch.setattr(stores.urllib.request, "urlopen", lambda url, timeout: polled.append(url) or _Response())
    stores.start_s3(tmp_path / "opt", tmp_path / "run", spawn)
    assert started == [
        (
            "s3",
            [
                str(tmp_path / "opt" / "bin" / "rustfs"),
                "server",
                str(tmp_path / "run" / "s3"),
                "--address",
                "127.0.0.1:9000",
            ],
            {
                "RUSTFS_ACCESS_KEY": "copilot",
                "RUSTFS_SECRET_KEY": "copilot_dev_secret",
                "RUSTFS_CONSOLE_ENABLE": "false",
                "RUSTFS_OBS_LOG_DIRECTORY": "",
                "RUSTFS_CHECK_UPDATE": "false",
            },
            True,
        )
    ]
    assert polled == ["http://127.0.0.1:9000/health/ready"]


def test_the_s3_store_stops_when_rustfs_exits_while_starting(stores, tmp_path, monkeypatch):
    monkeypatch.setattr(stores.urllib.request, "urlopen", lambda url, timeout: pytest.fail("polled a dead store"))
    with pytest.raises(SystemExit, match="s3 exited with 1 while starting"):
        stores.start_s3(tmp_path, tmp_path / "run", lambda name, argv, env: _Process(exits=True))


class _Minio:
    """The backend's S3 client as the smoke test uses it, over one in-memory bucket."""

    def __init__(self, endpoint, *, access_key, secret_key, secure, answer=None):
        self.opened = (endpoint, access_key, secret_key, secure)
        self.objects: dict[tuple[str, str], bytes] = {}
        self.answer = answer

    def make_bucket(self, bucket):
        self.bucket = bucket

    def put_object(self, bucket, name, data, length):
        self.objects[(bucket, name)] = data.read(length)

    def get_object(self, bucket, name):
        client = self

        class Response:
            def read(self):
                return client.answer if client.answer is not None else client.objects[(bucket, name)]

            def close(self):
                pass

            def release_conn(self):
                pass

        return Response()


@pytest.fixture
def smoke(stores, monkeypatch):
    """``_smoke`` against stores that pass every check; each test breaks one."""
    import ipaddress
    import types

    state: dict[str, Any] = {
        "pgvector": "0.8.5\n",
        "extensions": "\n".join(stores.CONTRIB_EXTENSIONS),
        "redis": b"+PONG\r\n",
        "answer": None,
        "listening": [(ipaddress.ip_address("127.0.0.1"), 9000), (ipaddress.ip_address("::1"), 5432)],
        "clients": [],
    }

    def run(argv):
        query = argv[-1]
        if "pg_extension" in query:
            return state["pgvector"]
        if "pg_available_extensions" in query:
            return state["extensions"]
        return ""

    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def sendall(self, data):
            assert data == b"*1\r\n$4\r\nPING\r\n"

        def recv(self, size):
            return state["redis"]

    def client(*args, **kwargs):
        made = _Minio(*args, answer=state["answer"], **kwargs)
        state["clients"].append(made)
        return made

    monkeypatch.setattr(stores, "_run", run)
    monkeypatch.setattr(stores.socket, "create_connection", lambda address, timeout: Connection())
    monkeypatch.setitem(sys.modules, "minio", types.SimpleNamespace(Minio=client))
    monkeypatch.setattr(stores, "_listening", lambda: state["listening"])
    return state


def test_the_smoke_test_passes_on_stores_that_answer_with_our_credentials(stores, smoke, capsys):
    stores._smoke()
    assert "s3 round trip, loopback only, offline" in capsys.readouterr().out
    [client] = smoke["clients"]
    assert client.opened == ("127.0.0.1:9000", "copilot", "copilot_dev_secret", False)
    assert client.objects == {("smoke", "object"): b"smoke"}


@pytest.mark.parametrize(
    ("change", "refusal"),
    [
        (lambda state: state.update(pgvector=""), "pgvector is not installed"),
        (lambda state: state.update(extensions="unaccent"), "contrib extensions not available: pg_trgm"),
        (lambda state: state.update(redis=b"-ERR"), "redis answered b'-ERR' to PING"),
        (lambda state: state.update(answer=b"other"), "s3 read back another object"),
        (lambda state: state["listening"].pop(0), "s3 not seen listening on 127.0.0.1:9000"),
        (
            lambda state: state["listening"].append((__import__("ipaddress").ip_address("0.0.0.0"), 9001)),  # noqa: S104
            "listening off loopback: 0.0.0.0:9001",
        ),
    ],
)
def test_the_smoke_test_refuses_each_broken_store(stores, smoke, change, refusal):
    change(smoke)
    with pytest.raises(SystemExit, match=re.escape(refusal)):
        stores._smoke()


def test_the_lab_drops_the_readiness_polls_of_the_s3_store_only(tmp_path):
    """The lab's output drops RustFS' readiness polls and the backend's access lines of its own polls, nothing else."""
    import ast
    import types

    tree = ast.parse((ROOT / ".xtm-one" / "lab" / "lab.py").read_text(encoding="utf-8"))
    [pump] = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "pump"]
    out = io.StringIO()
    namespace: dict[str, Any] = {"sys": types.SimpleNamespace(stdout=out)}
    exec(compile(ast.Module(body=[pump], type_ignores=[]), "lab.py", "exec"), namespace)  # noqa: S102
    lines = b"GET /health/ready 503\nstarted\n"
    namespace["pump"]("s3", io.BytesIO(lines))
    namespace["pump"]("backend", io.BytesIO(b"GET /api/health/ready 200\nGET /api/v1/health 200\n"))
    namespace["pump"]("frontend", io.BytesIO(b"proxy error on /health/ready\n"))
    assert out.getvalue() == "[s3] started\n[backend] GET /api/v1/health 200\n[frontend] proxy error on /health/ready\n"


def test_a_failed_start_shows_the_store_logs_without_rustfs_readiness_polls_only(stores, tmp_path):
    """The tail of s3.log drops RustFS' readiness polls; the other stores' logs keep every line, those polls too."""
    (tmp_path / "s3.log").write_text('{"uri":"/health/ready","status_code":503}\nVolume not found\n', encoding="utf-8")
    (tmp_path / "postgres.log").write_text("probe /health/ready\nFATAL: lock file exists\n", encoding="utf-8")
    assert stores.store_log_tail(tmp_path / "s3.log") == "Volume not found\n"
    assert stores.store_log_tail(tmp_path / "postgres.log") == "probe /health/ready\nFATAL: lock file exists\n"
    assert stores.store_log_tail(tmp_path / "postgres.log", size=8) == " exists\n"


def test_the_check_exports_what_ci_exports_to_the_integration_tests(stores):
    """Every store variable of ci.yml's integration job, same names, loopback."""
    ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    job = ci.split("- name: Run integration tests", 1)[1].split("run:", 1)[0]
    ci_env = dict(re.findall(r'^\s+([A-Z0-9_]+): "([^"]*)"', job, re.M))
    env = {**stores.CHECK_ENV, **stores.environment()}
    for name in (
        "DATABASE_URL",
        "REDIS_URL",
        "S3_ENDPOINT",
        "S3_ACCESS_KEY",
        "S3_SECRET_KEY",
        "S3_USE_SSL",
        "SECRET_KEY",
        "ADMIN_EMAIL",
        "ADMIN_PASSWORD",
    ):
        assert name in env, name
        assert env[name] == ci_env[name].replace("localhost", "127.0.0.1"), name


def test_the_backend_integration_check_runs_the_stores_then_the_integration_tests():
    specs = checks.load_checks((ROOT / checks.CHECKS_FILE).read_text(encoding="utf-8"))
    spec = specs["backend-integration"]
    assert spec.image == "python-dev" and spec.cwd == "backend" and spec.report == "junit"
    assert list(spec.argv[:4]) == ["python", "../.xtm-one/stores.py", "-m", "integration"]
    assert (ROOT / spec.cwd / spec.argv[1]).resolve() == ROOT / ".xtm-one" / "stores.py"


def test_python_dev_bakes_the_stores_from_a_digest_pinned_fetch_stage():
    text = (ROOT / "backend" / "sandbox" / "Dockerfile.sandbox.dev").read_text(encoding="utf-8")
    fetch = text.split(" AS stores-fetch", 1)
    assert len(fetch) == 2 and "@sha256:" in fetch[0].rsplit("FROM ", 1)[1]
    assert "COPY .xtm-one/stores.py /tmp/stores.py" in fetch[1]
    assert "python /tmp/stores.py install /opt/stores" in fetch[1]
    python_dev = text.split(" AS python-dev", 1)[1].split(" AS node-builder", 1)[0]
    assert "COPY --from=stores-fetch /opt/stores /opt/stores" in python_dev
    # Copied before the USER switch: root owns the stores, sandboxuser runs them.
    assert python_dev.index("COPY --from=stores-fetch") < python_dev.index("USER sandboxuser")


def test_the_image_smoke_test_starts_every_store_offline():
    workflow = (ROOT / ".github" / "workflows" / "sandbox-images.yml").read_text(encoding="utf-8")
    assert '".xtm-one/stores.py"' in workflow.split("jobs:", 1)[0]
    step = workflow.split("- name: Assert the integration stores start offline", 1)[1].split("- name:", 1)[0]
    assert "--network none" in step and "stores.py --smoke" in step


def test_the_hardening_doc_names_the_stores_exception():
    doc = (ROOT / "dev-docs" / "sandbox-image-hardening.md").read_text(encoding="utf-8")
    assert "/opt/stores" in doc


def test_the_lab_takes_its_stores_from_the_shared_module():
    lab = (ROOT / ".xtm-one" / "lab" / "lab.py").read_text(encoding="utf-8")
    assert "import stores" in lab and "stores.start_all(" in lab
    assert "PGSERVER" not in lab and "DRAGONFLY" not in lab and "SILO" not in lab and "RUSTFS" not in lab


def test_a_lost_runs_stores_are_reset_before_the_next_run_and_a_labs_are_kept(stores, tmp_path):
    """A run cut by a restart left its stores alive: the next run ends them and removes its data; a lab's stay."""
    import subprocess

    dest = tmp_path / "opt" / "stores"
    (dest / "bin").mkdir(parents=True)
    # A store process keeps its own executable as argv[0] (postgres, dragonfly and rustfs do): a link to Python here.
    server = dest / "bin" / "store-server"
    server.symlink_to(sys.executable)
    sleeper = ["-c", "import time; time.sleep(60)"]
    tmp = tmp_path / "tmp"
    lost_dir = tmp / f"{stores.RUN_DIR_PREFIX}lost"
    lost_dir.mkdir(parents=True)
    lab_root = tmp_path / "lab"
    lab_root.mkdir()
    leftover = subprocess.Popen([str(server), *sleeper, str(lost_dir / "pgdata")])  # noqa: S603 - test-owned paths
    lab = subprocess.Popen([str(server), *sleeper, str(lab_root / "pgdata")])  # noqa: S603 - test-owned paths
    try:
        assert stores.leftovers(dest, tmp) == [leftover.pid]
        line = stores.reset_leftovers(dest, tmp)
        assert "1 store process(es) ended" in line and "1 data directory removed" in line, line
        assert leftover.wait(timeout=15) is not None
        assert lab.poll() is None
        assert not lost_dir.exists()
        assert stores.reset_leftovers(dest, tmp) == ""
    finally:
        for process in (leftover, lab):
            process.kill()
            process.wait()


def test_the_check_resets_leftovers_before_it_starts_the_stores(stores, tmp_path, monkeypatch):
    (tmp_path / stores.MANIFEST).write_text(json.dumps(stores.pins()), encoding="utf-8")
    monkeypatch.setattr(stores, "STORES_DIR", tmp_path)
    order = []
    monkeypatch.setattr(stores, "reset_leftovers", lambda dest: order.append(("reset", dest)) or "")

    def fake_start_all(dest, run_dir, spawn):
        order.append(("start", dest))
        raise SystemExit("stop here")

    monkeypatch.setattr(stores, "start_all", fake_start_all)
    with pytest.raises(SystemExit, match="stop here"):
        stores.main(["tests/test_x.py"])
    assert order == [("reset", tmp_path), ("start", tmp_path)]


def _recorder(calls: list[list[str]]) -> Callable[[list[str]], str]:
    def run(argv: list[str]) -> str:
        calls.append(argv)
        return ""

    return run


def test_a_cluster_left_by_a_previous_run_is_kept_without_initdb(
    stores: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # #12198: a service restarted in place met its own pgdata and died at initdb.
    calls: list[list[str]] = []
    monkeypatch.setattr(stores, "_run", _recorder(calls))
    data = tmp_path / "pgdata"
    data.mkdir()
    (data / "PG_VERSION").write_text("17\n")
    (data / "postmaster.pid").write_text("4242\n")
    assert stores.init_cluster(tmp_path / "bin", data) is False
    assert calls == [] and (data / "PG_VERSION").is_file() and not (data / "postmaster.pid").exists()


def test_an_empty_or_half_written_data_directory_is_initialised(
    stores: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(stores, "_run", _recorder(calls))
    data = tmp_path / "pgdata"
    data.mkdir()
    (data / "base").mkdir()  # no PG_VERSION: an init cut halfway
    assert stores.init_cluster(tmp_path / "bin", data) is True
    assert calls and calls[0][0].endswith("initdb") and not (data / "base").exists()


def test_a_database_is_created_only_when_missing(stores: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    created: list[list[str]] = []
    monkeypatch.setattr(stores, "_run", _recorder(created))
    answers = iter(["1\n", ""])
    monkeypatch.setattr(
        stores.subprocess,
        "run",
        lambda argv, **kwargs: stores.subprocess.CompletedProcess(argv, 0, stdout=next(answers), stderr=""),
    )
    assert stores.ensure_database(tmp_path, "openaev") is False and created == []
    assert stores.ensure_database(tmp_path, "openaev") is True
    assert created[0][0].endswith("createdb") and created[0][-1] == "openaev"


def test_the_pr_head_labs_create_their_database_idempotently() -> None:
    for script in ("openaev_pr_head.py", "opencrq_pr_head.py"):
        text = (ROOT / ".xtm-one" / "lab" / script).read_text(encoding="utf-8")
        assert "stores.ensure_database(" in text and "CREATE DATABASE" not in text
        assert 'lab.run("createdb"' not in text
