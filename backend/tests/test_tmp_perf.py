from __future__ import annotations

import time

from app.services import ctem_case_versions as v


def test_perf() -> None:
    words = ("visual", "studio", "code", "server", "agent", "driver", "runtime", "tools", "viewer", "manager")
    stored = tuple(f"{words[i % 10]}_{words[(i // 10) % 10]} {i} (x64 fr) 1.{i % 90}" for i in range(20000))
    stored += ("nodejs", "node.js")
    out = {}
    for run in ("cold", "warm"):
        t = time.perf_counter()
        keys = v.covered_keys(stored, v.product_keys("Node.js"))
        out[run] = round((time.perf_counter() - t) * 1000, 1)
    t = time.perf_counter()
    for label in ("Google Chrome", "Visual Studio Code", "Python 3.12", "Mozilla Thunderbird", "7-Zip"):
        v.covered_keys(stored, v.product_keys(label))
    out["five_other_labels"] = round((time.perf_counter() - t) * 1000, 1)
    v._respelled_keys = lambda *_a: set()  # type: ignore[assignment]
    t = time.perf_counter()
    v.covered_keys(stored, v.product_keys("Node.js"))
    out["before"] = round((time.perf_counter() - t) * 1000, 1)
    raise AssertionError(f"{out} {keys}")
