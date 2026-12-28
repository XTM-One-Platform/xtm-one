"""The bundled object storage runs RustFS as the ``rustfs`` service.

``docker-compose.yml`` keeps the ``minio-data`` volume and the ``S3_*``
settings, and gives the service the network alias ``minio``, so an existing
deployment, even one whose ``.env`` sets ``S3_ENDPOINT=minio:9000``, upgrades
without touching its ``.env``. RustFS has no ``mc``: its healthcheck
calls ``/health/ready``. The dev override moves the host ports with
``DEV_S3_PORT`` / ``DEV_S3_CONSOLE_PORT`` and reads the former
``DEV_SILO_*`` names when the new ones are not set.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]


class _TaggedLoader(yaml.SafeLoader):
    """Reads the ``!reset`` / ``!override`` tags of the dev override as plain values."""


def _untagged(loader, suffix, node):
    if isinstance(node, yaml.ScalarNode):
        return loader.construct_scalar(node)
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node, deep=True)
    return loader.construct_mapping(node, deep=True)


_TaggedLoader.add_multi_constructor("!", _untagged)


def _compose(name: str) -> dict:
    return yaml.load((REPO_ROOT / name).read_text(encoding="utf-8"), Loader=_TaggedLoader)  # noqa: S506 - SafeLoader subclass


def test_the_shipped_storage_keeps_its_volume_and_answers_its_former_name():
    compose = _compose("docker-compose.yml")
    rustfs = compose["services"]["rustfs"]

    assert "minio" not in compose["services"]
    assert rustfs["image"].startswith("docker.io/rustfs/rustfs:")
    assert rustfs["container_name"] == "rustfs"
    assert rustfs["volumes"] == ["minio-data:/data"]
    assert "minio-data" in compose["volumes"]
    assert rustfs["networks"]["default"]["aliases"] == ["minio"]
    assert compose["x-app-environment"]["S3_ENDPOINT"] == "${S3_ENDPOINT:-rustfs:9000}"


def test_the_shipped_storage_takes_its_credentials_from_the_s3_settings():
    environment = _compose("docker-compose.yml")["services"]["rustfs"]["environment"]

    assert environment["RUSTFS_ACCESS_KEY"] == "${S3_ACCESS_KEY:-copilot}"
    assert environment["RUSTFS_SECRET_KEY"] == "${S3_SECRET_KEY:-copilot_dev_secret}"


def test_the_shipped_storage_runs_in_the_region_of_the_s3_settings():
    # RustFS refuses a bucket created in another region than its own
    environment = _compose("docker-compose.yml")["services"]["rustfs"]["environment"]

    assert environment["RUSTFS_REGION"] == "${S3_REGION:-us-east-1}"


def test_the_shipped_storage_logs_to_stdout_and_calls_no_update_server():
    environment = _compose("docker-compose.yml")["services"]["rustfs"]["environment"]

    assert environment["RUSTFS_OBS_LOG_DIRECTORY"] == ""
    assert environment["RUSTFS_CHECK_UPDATE"] == "false"


def test_the_shipped_storage_healthcheck_needs_no_mc():
    test = _compose("docker-compose.yml")["services"]["rustfs"]["healthcheck"]["test"]

    assert test == ["CMD", "curl", "-fsS", "http://localhost:9000/health/ready"]


def test_the_platform_and_the_workers_wait_for_a_healthy_storage():
    services = _compose("docker-compose.yml")["services"]

    for name in ("platform", "worker", "worker-preview"):
        assert services[name]["depends_on"]["rustfs"]["condition"] == "service_healthy"


def test_the_ci_jobs_run_the_shipped_storage_image():
    image = _compose("docker-compose.yml")["services"]["rustfs"]["image"].removeprefix("docker.io/")

    for workflow in ("ci.yml", "deploy.yml"):
        text = (REPO_ROOT / ".github" / "workflows" / workflow).read_text(encoding="utf-8")
        # The jobs pull the same upstream image through Google's Docker Hub cache
        # (#5993): anonymous Docker Hub pulls fail on its rate limit.
        assert f"            mirror.gcr.io/{image}\n" in text, workflow
        assert "            -e RUSTFS_OBS_LOG_DIRECTORY= \\\n" in text, workflow
        assert "            -e RUSTFS_CHECK_UPDATE=false \\\n" in text, workflow
        assert "pgsty/silo" not in text, workflow


_E2E_REGISTRY = "${E2E_IMAGE_REGISTRY:-docker.io}/"


@pytest.mark.parametrize("service", ["rustfs", "postgres", "redis"])
def test_the_e2e_stack_runs_the_shipped_service_images(service):
    shipped = _compose("docker-compose.yml")["services"][service]["image"]
    e2e = _compose("docker-compose.e2e.yml")["services"][service]["image"]

    assert shipped.startswith("docker.io/")
    assert e2e == _E2E_REGISTRY + shipped.removeprefix("docker.io/")


def test_the_e2e_scripted_model_is_pinned_by_digest():
    image = _compose("docker-compose.e2e.yml")["services"]["scripted-llm"]["image"]

    assert re.fullmatch(re.escape(_E2E_REGISTRY) + r"xtmone/scripted-llm:[\d.]+@sha256:[0-9a-f]{64}", image)


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash is not installed")
@pytest.mark.parametrize(
    ("failures", "pulled_from", "kept"),
    [
        (0, ["mirror.gcr.io"], "mirror.gcr.io"),
        (1, ["mirror.gcr.io"] * 2, "mirror.gcr.io"),
        (2, ["mirror.gcr.io"] * 2 + ["docker.io"], "docker.io"),
        (3, ["mirror.gcr.io"] * 2 + ["docker.io"], None),
    ],
)
def test_the_e2e_job_keeps_the_registry_that_answered(tmp_path, failures, pulled_from, kept):
    """``up`` reads the registry from ``GITHUB_ENV``: another name there would pull again."""
    steps = _compose(".github/workflows/e2e.yml")["jobs"]["shard"]["steps"]
    script = next(step["run"] for step in steps if step.get("name") == "Pull service images")
    pulls, github_env = tmp_path / "pulls", tmp_path / "github_env"
    pulls.touch()
    github_env.touch()
    stubs = tmp_path / "bin"
    stubs.mkdir()
    # Records each pull's registry and fails the first FAILURES of them
    (stubs / "docker").write_text(
        "#!/usr/bin/env bash\n"
        '[ "$2" = pull ] || exit 0\n'
        'echo "$E2E_IMAGE_REGISTRY" >> "$PULLS"\n'
        '[ "$(wc -l < "$PULLS")" -gt "$FAILURES" ]\n',
        encoding="utf-8",
    )
    (stubs / "sleep").write_text("#!/usr/bin/env bash\n", encoding="utf-8")
    for stub in stubs.iterdir():
        stub.chmod(0o755)

    done = subprocess.run(  # noqa: S603
        [shutil.which("bash"), "-e", "-c", script],
        env={
            "PATH": f"{stubs}{os.pathsep}{os.environ['PATH']}",
            "PULLS": str(pulls),
            "FAILURES": str(failures),
            "GITHUB_ENV": str(github_env),
        },
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert done.returncode == (0 if kept else 1), done.stderr
    assert pulls.read_text(encoding="utf-8").split() == pulled_from
    assert github_env.read_text(encoding="utf-8") == (f"E2E_IMAGE_REGISTRY={kept}\n" if kept else "")


def test_the_dev_storage_ports_read_the_former_silo_settings():
    ports = _compose("docker-compose.dev.yml")["services"]["rustfs"]["ports"]

    assert ports == [
        "${DEV_BIND_ADDRESS:-127.0.0.1}:${DEV_S3_PORT:-${DEV_SILO_PORT:-9002}}:9000",
        "${DEV_BIND_ADDRESS:-127.0.0.1}:${DEV_S3_CONSOLE_PORT:-${DEV_SILO_CONSOLE_PORT:-9003}}:9001",
    ]


def test_the_dev_storage_does_not_reuse_the_silo_volume():
    compose = _compose("docker-compose.dev.yml")

    assert compose["services"]["rustfs"]["volumes"] == ["rustfs-dev:/data"]
    assert "rustfs-dev" in compose["volumes"]
    assert "minio-dev" not in compose["volumes"]


# Commands that name compose services, and the compose files each source runs them against
_SERVICE_SOURCES = {
    ".github/workflows/e2e.yml": ("docker-compose.yml", "docker-compose.e2e.yml"),
    "apps/relay/e2e/run.sh": ("docker-compose.yml", "docker-compose.relay-e2e.yml"),
    "scripts/ci-local.sh": ("docker-compose.yml", "docker-compose.dev.yml"),
    "frontend/tests_e2e": ("docker-compose.yml", "docker-compose.e2e.yml"),
}
_SERVICE_COMMAND = re.compile(
    r"(?:\bcompose\b[^\n]*?\b(?:up -d|pull|logs)|\bcompose_up [\w.:-]+)((?:[ \t]+[^\s;|&'`\"]+)*)"
)
_SERVICE_LOOP = re.compile(r"for svc in ([\w -]+); do")
_SERVICE_NAME = re.compile(r"[a-z][a-z0-9-]*")


def _services(*files: str) -> set[str]:
    return {name for file in files for name in _compose(file)["services"]}


def _named_services(text: str) -> set[str]:
    # Join shell line continuations and concatenated string literals, drop echoed
    # messages, then keep the plain words after each command: options, their
    # numbers and variables are not names
    text = re.sub(r"\\\n\s*", " ", text)
    text = re.sub(r"['`]\s*\+\s*['`]", "", text)
    text = "\n".join(line for line in text.splitlines() if "echo " not in line)
    names = set()
    for match in _SERVICE_COMMAND.finditer(text):
        words = match.group(1).split()
        skip = False
        for word in words:
            if skip:
                skip = False
                continue
            if word in ("--tail", "--since", "--until"):
                skip = True
                continue
            if _SERVICE_NAME.fullmatch(word):
                names.add(word)
    for match in _SERVICE_LOOP.finditer(text):
        names.update(match.group(1).split())
    return names


def test_every_service_a_command_or_hint_names_exists_in_its_compose_files():
    for source, files in _SERVICE_SOURCES.items():
        path = REPO_ROOT / source
        paths = sorted(path.rglob("*.ts")) if path.is_dir() else [path]
        named = set().union(*(_named_services(p.read_text(encoding="utf-8")) for p in paths))
        assert named, source
        assert named <= _services(*files), (source, sorted(named - _services(*files)))
