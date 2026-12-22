"""query_loki_logs output is bounded per line and in total (gap loki-query-result-uncapped)."""

from __future__ import annotations

from typing import Any

from app.integrations.providers.grafana import _LOKI_TOTAL_CHARS, _format_loki_logs


def _response(lines: list[str]) -> dict:
    values = [[str(1_763_500_000_000_000_000 + i), line] for i, line in enumerate(lines)]
    return {"status": "success", "data": {"result": [{"stream": {"job": "app"}, "values": values}]}}


def test_short_lines_are_kept_whole() -> None:
    out = _format_loki_logs(_response(["boot ok", "ready"]))
    assert "boot ok" in out and "ready" in out
    assert "cut" not in out
    assert out.endswith("Total: 2 log line(s) across 1 stream(s).")


def test_a_long_line_is_cut_and_counted() -> None:
    out = _format_loki_logs(_response(["x" * 5_000]), line_chars=2_000)
    assert "[... 3,000 chars cut]" in out
    assert "x" * 2_001 not in out
    assert "1 line(s) cut at 2,000 characters." in out


def test_total_budget_counts_the_lines_left_out() -> None:
    out = _format_loki_logs(_response(["y" * 1_500] * 7), line_chars=2_000, total_chars=3_000)
    assert len(out) <= 3_000
    assert "6 more log line(s) left out past 3,000 characters" in out
    assert "narrow the LogQL" in out


def test_seven_traceback_lines_stay_far_below_the_tool_cap() -> None:
    out = _format_loki_logs(_response(["Traceback " + "z" * 28_000] * 7))
    assert len(out) < 20_000
    assert out.count("chars cut]") == 7


def _streams(label_sets: list[dict[str, str]]) -> dict[str, Any]:
    result = [
        {"stream": labels, "values": [[str(1_763_500_000_000_000_000 + i), f"line {i}"]]}
        for i, labels in enumerate(label_sets)
    ]
    return {"status": "success", "data": {"resultType": "streams", "result": result}}


def test_shared_labels_are_printed_once_and_every_stream_stays_identifiable() -> None:
    shared = {f"label_{n}": f"{n}" * 170 for n in range(5)}
    out = _format_loki_logs(_streams([{**shared, "pod": f"api-{i:03d}"} for i in range(70)]))
    assert len(out) < _LOKI_TOTAL_CHARS
    assert out.startswith("Labels shared by all 70 streams: {label_0=")
    assert out.count("label_0=") == 1
    for i in range(70):
        assert f'Stream: {{pod="api-{i:03d}"}}' in out
        assert f"] line {i}\n" in out
    assert out.endswith("Total: 70 log line(s) across 70 stream(s).")


def test_headers_that_all_differ_count_in_the_total_and_the_rest_is_counted() -> None:
    label_sets = [{f"label_{n}": f"{i:03d}" + "v" * 170 for n in range(5)} for i in range(70)]
    out = _format_loki_logs(_streams(label_sets))
    assert len(out) <= _LOKI_TOTAL_CHARS
    shown = out.count("Stream: {")
    assert 0 < shown < 70
    assert out.count("] line ") == shown
    assert f"{70 - shown} more log line(s) left out past 40,000 characters" in out
    assert f"{70 - shown} stream(s) not shown at all" in out


def test_a_stream_partly_shown_is_not_counted_as_unseen() -> None:
    data = _streams([{"pod": "a"}, {"pod": "b"}])
    data["data"]["result"][0]["values"] = [["1763500000000000000", "y" * 1_500]] * 3
    out = _format_loki_logs(data, total_chars=3_000)
    assert "3 more log line(s) left out past 3,000 characters, 1 stream(s) not shown at all" in out


def test_a_label_missing_from_one_stream_is_not_shared() -> None:
    out = _format_loki_logs(_streams([{"app": "api", "level": "error"}, {"app": "api"}]))
    assert 'Labels shared by all 2 streams: {app="api"}' in out
    assert 'Stream: {level="error"}' in out
    assert "Stream: {}" in out


def test_a_long_stream_label_is_cut_and_the_cut_is_stated() -> None:
    out = _format_loki_logs(_streams([{"app": "api", "message": "m" * 5_000}]))
    assert 'app="api"' in out
    assert "m" * 200 + " [... 4,800 chars cut]" in out
    assert "m" * 201 not in out


def test_metric_series_keep_shared_labels_and_whole_values() -> None:
    route = "r" * 500
    result = [
        {"metric": {"route": route, "level": level}, "values": [[1_763_500_000, "1"]]} for level in ("error", "warn")
    ]
    out = _format_loki_logs({"status": "success", "data": {"resultType": "matrix", "result": result}})
    assert "shared by all" not in out
    assert f'Series: {{route="{route}", level="error"}}' in out
    assert f'Series: {{route="{route}", level="warn"}}' in out


def test_metric_matrix_series_carry_their_label_sets() -> None:
    data = {
        "status": "success",
        "data": {
            "resultType": "matrix",
            "result": [
                {"metric": {"level": "error"}, "values": [[1_763_500_000, "12"], [1_763_500_060, "3"]]},
                {"metric": {"level": "warn"}, "values": [[1_763_500_000, "7"]]},
            ],
        },
    }
    out = _format_loki_logs(data)
    assert 'Series: {level="error"}' in out
    assert 'Series: {level="warn"}' in out
    assert "Stream: {}" not in out
    assert "[2025-11-18 21:06:40 UTC] 12" in out
    assert out.endswith("Total: 3 sample(s) across 2 series.")


def test_metric_vector_sample_is_shown_with_its_labels() -> None:
    data = {
        "status": "success",
        "data": {"resultType": "vector", "result": [{"metric": {"app": "api"}, "value": [1_763_500_000, "42"]}]},
    }
    out = _format_loki_logs(data)
    assert 'Series: {app="api"}' in out
    assert "] 42" in out
    assert out.endswith("Total: 1 sample(s) across 1 series.")


def test_empty_result_message_unchanged() -> None:
    assert _format_loki_logs({"status": "success", "data": {"result": []}}) == (
        "No log results found (Loki status: success)."
    )
