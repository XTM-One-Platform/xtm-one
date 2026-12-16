"""The python-dev final stage ships the libraries Playwright's driver loads."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
RUNTIME_APT = ROOT / "backend" / "sandbox" / "apt.sandbox.dev.runtime.txt"


def _packages(path: Path) -> set[str]:
    lines = (line.strip() for line in path.read_text(encoding="utf-8").splitlines())
    return {line for line in lines if line and not line.startswith("#")}


def test_python_dev_runtime_names_libatomic_for_the_playwright_driver() -> None:
    # The bundled node driver of Playwright 1.66 loads libatomic.so.1. The
    # builder stage gets it only as a compiler dependency, which the final
    # stage does not inherit, so the runtime list must name it.
    assert "libatomic1" in _packages(RUNTIME_APT)
