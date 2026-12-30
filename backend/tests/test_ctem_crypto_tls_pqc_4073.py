# SPDX-License-Identifier: Apache-2.0
"""OpenAEV tls-pqc measures feed the crypto inventory (#4073)."""

from __future__ import annotations

import json
from typing import Any

import pytest

from app.integrations.providers.openaev import crypto as openaev_crypto
from app.integrations.providers.openaev.crypto import from_tls_pqc
from app.services.ctem.signals.signal_sources import CRYPTO_READERS
from app.services.ctem.surface import crypto_inventory as inv

#: The filigran.io:443 measure: TLS 1.3, hybrid group, RSA 2048 leaf, Let's Encrypt chain.
REPORT: dict[str, Any] = {
    "endpoints": [
        {
            "host": "Filigran.io.",
            "port": 443,
            "asset_id": "asset-1",
            "reachable": True,
            "negotiated_version": "TLSv1.3",
            "negotiated_cipher": "TLS_AES_256_GCM_SHA384",
            "negotiated_group": "X25519MLKEM768",
            "hybrid_pqc": True,
            "accepted_versions": ["TLSv1.2", "TLSv1.3"],
            "certificates": [
                {
                    "position": 0,
                    "subject": "CN=filigran.io",
                    "issuer": "CN=R11,O=Let's Encrypt,C=US",
                    "is_ca": False,
                    "signature_algorithm": "sha256WithRSAEncryption",
                    "public_key_algorithm": "RSA",
                    "public_key_size": 2048,
                    "curve": None,
                    "post_quantum": False,
                },
                {
                    "position": 1,
                    "subject": "CN=R11,O=Let's Encrypt,C=US",
                    "issuer": "CN=ISRG Root X1",
                    "is_ca": True,
                    "signature_algorithm": "sha256WithRSAEncryption",
                    "public_key_algorithm": "RSA",
                    "public_key_size": 2048,
                    "curve": None,
                    "post_quantum": False,
                },
            ],
        },
        {"host": "down.filigran.io", "port": 443, "reachable": False, "certificates": []},
    ],
    "not_checked": [],
    "by_asset": {},
}


def _by_kind(components: list[inv.CryptoComponent]) -> dict[str, list[inv.CryptoComponent]]:
    out: dict[str, list[inv.CryptoComponent]] = {}
    for c in components:
        out.setdefault(c.kind, []).append(c)
    return out


def test_a_tls_pqc_report_gives_protocols_group_and_chain_on_the_host() -> None:
    components = from_tls_pqc(json.dumps(REPORT))
    assert {c.asset_ref for c in components} == {"filigran.io"}
    assert {c.location for c in components} == {"443/tcp"}
    kinds = _by_kind(components)
    assert sorted(c.name for c in kinds[inv.PROTOCOL]) == ["TLS 1.2", "TLS 1.3"]
    verdicts = {c.name: c.quantum_vulnerable for c in kinds[inv.PROTOCOL]}
    assert verdicts["TLS 1.2"] == inv.QV_YES
    (group,) = kinds[inv.ALGORITHM]
    assert group.name == "X25519MLKEM768" and group.quantum_vulnerable == inv.QV_NO
    assert group.protocol == "TLS 1.3"
    certs = kinds[inv.CERTIFICATE]
    assert {c.certificate for c in certs} == {"CN=filigran.io", "CN=R11,O=Let's Encrypt,C=US"}
    assert all(c.name == "RSA" and c.key_size == 2048 and c.quantum_vulnerable == inv.QV_YES for c in certs)


def test_a_classical_group_is_quantum_vulnerable_and_a_pq_certificate_is_not() -> None:
    report = {
        "endpoints": [
            {
                "host": "legacy.example.com",
                "port": 8443,
                "reachable": True,
                "negotiated_version": "TLSv1.3",
                "negotiated_group": "X25519",
                "accepted_versions": ["TLSv1.3"],
                "certificates": [
                    {"subject": "CN=legacy", "public_key_algorithm": "EC", "curve": "secp384r1", "public_key_size": 384,
                     "signature_algorithm": "ecdsa-with-SHA384"},
                    {"subject": "CN=pq", "public_key_algorithm": "ML-DSA-65", "signature_algorithm": "ML-DSA-65",
                     "post_quantum": True},
                ],
            }
        ]
    }  # fmt: skip
    kinds = _by_kind(from_tls_pqc(report))
    (group,) = kinds[inv.ALGORITHM]
    assert group.name == "X25519" and group.quantum_vulnerable == inv.QV_YES
    verdicts = {c.certificate: (c.name, c.quantum_vulnerable) for c in kinds[inv.CERTIFICATE]}
    assert verdicts["CN=legacy"] == ("EC secp384r1", inv.QV_YES)
    assert verdicts["CN=pq"][1] == inv.QV_NO
    assert all(c.location == "8443/tcp" for c in kinds[inv.CERTIFICATE])


@pytest.mark.parametrize("bad", ["", "not json", None, {"endpoints": "x"}, {"endpoints": [{"port": 443}]}])
def test_a_malformed_report_states_nothing(bad: Any) -> None:
    assert from_tls_pqc(bad) == []


def test_only_finished_tls_pqc_injects_are_read() -> None:
    contract = openaev_crypto.TLS_PQC_CONTRACT
    done = {"inject_injector_contract": {"injector_contract_id": contract},
            "inject_status": {"status_name": "SUCCESS", "tracking_end_date": "2026-12-06T10:00:00Z"}}  # fmt: skip
    assert openaev_crypto.tls_pqc_inject(done)
    assert not openaev_crypto.tls_pqc_inject({**done, "inject_injector_contract": {"injector_contract_id": "other"}})
    assert not openaev_crypto.tls_pqc_inject({**done, "inject_status": {"status_name": "EXECUTING"}})
    assert not openaev_crypto.tls_pqc_inject({**done, "inject_status": None})
    assert openaev_crypto.tls_pqc_inject({**done, "inject_injector_contract": contract})


def test_the_report_is_the_newest_trace_carrying_one_and_an_old_openaev_is_flagged() -> None:
    old = {"execution_time": "2026-12-05T10:00:00Z", "execution_structured_output": {"action_output": "old"}}
    new = {"execution_time": "2026-12-06T10:00:00Z", "execution_structured_output": {"action_output": "new"}}
    bare = {"execution_time": "2026-12-07T10:00:00Z", "execution_structured_output": None}
    assert openaev_crypto.tls_pqc_report({"status_main_traces": [old, new, bare]}) == ("new", True)
    assert openaev_crypto.tls_pqc_report({"status_main_traces": [bare]}) == (None, True)
    # OpenAEV before #10341: no trace carries the key at all.
    assert openaev_crypto.tls_pqc_report({"status_main_traces": [{"execution_time": "x"}]}) == (None, False)


def test_a_host_measured_twice_keeps_its_newest_measure() -> None:
    older = json.loads(json.dumps(REPORT))
    older["endpoints"][0]["negotiated_group"] = "X25519"
    components = openaev_crypto.tls_pqc_components([json.dumps(REPORT), json.dumps(older)])
    groups = [c.name for c in components if c.kind == inv.ALGORITHM]
    assert groups == ["X25519MLKEM768"]


def test_openaev_is_a_crypto_reader() -> None:
    assert CRYPTO_READERS["openaev"] == openaev_crypto.__name__


class _Resp:
    def __init__(self, body: Any) -> None:
        self._body = body

    def json(self) -> Any:
        return self._body


@pytest.mark.asyncio
async def test_read_openaev_reads_atomic_testings_and_simulations(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.integrations.providers.openaev import _common

    contract = openaev_crypto.TLS_PQC_CONTRACT
    row = {"inject_id": "inj-1", "inject_injector_contract": {"injector_contract_id": contract},
           "inject_status": {"status_name": "SUCCESS", "tracking_end_date": "2026-12-06T10:00:00Z"}}  # fmt: skip
    calls: list[str] = []

    async def _api(_base: str, _headers: Any, method: str, path: str, _action: str, **kwargs: Any) -> Any:
        calls.append(f"{method} {path}")
        if path == "/api/atomic-testings/search":
            return _Resp({"content": [row], "last": True}), None
        if path == "/api/exercises/search":
            return _Resp({"content": [{"exercise_id": "ex-1"}], "last": True}), None
        if path == "/api/exercises/ex-1/injects/search":
            return _Resp({"content": [], "last": True}), None
        assert path == "/api/injects/status-all-traces" and kwargs["params"] == {"injectId": "inj-1"}
        trace = {"execution_time": "t", "execution_structured_output": {"action_output": json.dumps(REPORT)}}
        return _Resp({"status_main_traces": [trace]}), None

    monkeypatch.setattr(_common, "_api", _api)
    read = await openaev_crypto.read_crypto("https://aev.example||token")
    assert read.error == ""
    assert {c.asset_ref for c in read.components} == {"filigran.io"}
    assert "get /api/injects/status-all-traces" in calls


@pytest.mark.asyncio
async def test_read_openaev_before_structured_outputs_stops_the_read(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.integrations.providers.openaev import _common

    row = {"inject_id": "inj-1", "inject_injector_contract": openaev_crypto.TLS_PQC_CONTRACT,
           "inject_status": {"status_name": "SUCCESS", "tracking_end_date": "2026-12-06T10:00:00Z"}}  # fmt: skip

    async def _api(_base: str, _headers: Any, _method: str, path: str, _action: str, **_kwargs: Any) -> Any:
        if path.endswith("/search"):
            return _Resp({"content": [row] if "atomic" in path else [], "last": True}), None
        return _Resp({"status_main_traces": [{"execution_time": "t", "execution_message": "done"}]}), None

    monkeypatch.setattr(_common, "_api", _api)
    read = await openaev_crypto.read_crypto("https://aev.example||token")
    # The page says it in its own words, from the reason; no issue number travels in the text (#7332).
    assert read.reason == "outdated" and read.components == []
    assert read.error and "#" not in read.error


def _tls_row(n: int) -> dict[str, Any]:
    return {"inject_id": f"inj-{n}", "inject_injector_contract": openaev_crypto.TLS_PQC_CONTRACT,
            "inject_status": {"status_name": "SUCCESS", "tracking_end_date": f"2026-12-06T10:{n % 60:02d}:00Z"}}  # fmt: skip


@pytest.mark.asyncio
async def test_read_openaev_under_its_caps_is_complete(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.integrations.providers.openaev import _common

    async def _api(_base: str, _headers: Any, _method: str, path: str, _action: str, **_kwargs: Any) -> Any:
        if path.endswith("/search"):
            return _Resp({"content": [_tls_row(1)] if "atomic" in path else [], "last": True}), None
        trace = {"execution_time": "t", "execution_structured_output": {"action_output": json.dumps(REPORT)}}
        return _Resp({"status_main_traces": [trace]}), None

    monkeypatch.setattr(_common, "_api", _api)
    read = await openaev_crypto.read_crypto("https://aev.example||token")
    assert read.error == "" and read.partial is False


@pytest.mark.asyncio
async def test_read_openaev_past_the_inject_cap_is_partial(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.integrations.providers.openaev import _common

    cap = openaev_crypto._OAEV_MAX_INJECTS
    rows = [_tls_row(n) for n in range(cap + 1)]
    traced: list[str] = []

    async def _api(_base: str, _headers: Any, _method: str, path: str, _action: str, **kwargs: Any) -> Any:
        if path == "/api/atomic-testings/search":
            return _Resp({"content": rows, "last": True}), None
        if path.endswith("/search"):
            return _Resp({"content": [], "last": True}), None
        traced.append(kwargs["params"]["injectId"])
        trace = {"execution_time": "t", "execution_structured_output": {"action_output": json.dumps(REPORT)}}
        return _Resp({"status_main_traces": [trace]}), None

    monkeypatch.setattr(_common, "_api", _api)
    read = await openaev_crypto.read_crypto("https://aev.example||token")
    assert read.error == "" and read.partial is True
    assert len(traced) == cap and read.components


@pytest.mark.asyncio
async def test_read_openaev_with_pages_left_unread_is_partial(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.integrations.providers.openaev import _common

    async def _api(_base: str, _headers: Any, _method: str, path: str, _action: str, **_kwargs: Any) -> Any:
        if path == "/api/exercises/search":
            # Every page says more follow: the simulations past the page cap stay unread.
            return _Resp({"content": [], "last": False}), None
        if path.endswith("/search"):
            return _Resp({"content": [], "last": True}), None
        raise AssertionError("no tls-pqc inject to trace")

    monkeypatch.setattr(_common, "_api", _api)
    read = await openaev_crypto.read_crypto("https://aev.example||token")
    assert read.error == "" and read.partial is True and read.components == []


@pytest.mark.asyncio
async def test_read_openaev_without_credentials_reports_it() -> None:
    read = await openaev_crypto.read_crypto("")
    assert read.error and read.components == []
