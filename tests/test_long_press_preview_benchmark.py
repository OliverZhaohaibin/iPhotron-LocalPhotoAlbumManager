import json

from tools.long_press_preview_benchmark import compare, summarize, validate, _manifest


def _events(path, *, stale=False):
    sequence = [
        ("sample_started", 0, {"category": "video-hot"}),
        ("press", 0, {}),
        ("trigger", 130, {}),
        ("gui_prepare", 133, {"duration_ms": 3, "io_counts": {}}),
        ("popup_visible", 133, {}),
        ("source_set", 134, {}),
        ("decoded_frame", 150, {}),
        ("gpu_presented", 160, {}),
        ("frame_presented", 160, {"serial": 1}),
        ("frame_presented", 193, {"serial": 2}),
        ("frame_presented", 226, {"serial": 3}),
        ("release", 300, {}),
        ("closed", 450, {}),
    ]
    if stale:
        sequence.append(("gpu_presented", 460, {}))
    path.write_text(
        "\n".join(
            json.dumps(
                dict(
                    stage="preview_benchmark_" + stage,
                    generation=1,
                    monotonic_ms=t,
                    details=details,
                )
            )
            for stage, t, details in sequence
        )
    )


def test_preview_metrics_exclude_hold_threshold_and_separate_stale(tmp_path):
    path = tmp_path / "events.jsonl"
    _events(path)
    summary = summarize([path])
    assert summary["metrics"]["trigger_to_gpu_presented"]["p95_ms"] == 30
    assert summary["metrics"]["press_to_trigger"]["p95_ms"] == 130
    assert summary["diagnostics"]["fps"]["p50"] > 30
    assert validate(summary, minimum_samples=1)["passed"]
    assert not validate(summary, {"performance_evidence": False}, minimum_samples=1)["passed"]
    _events(path, stale=True)
    assert summarize([path])["diagnostics"]["stale_presented"] == 1


def test_comparison_retains_category_and_percentiles(tmp_path):
    path = tmp_path / "events.jsonl"
    _events(path)
    summary = summarize([path])
    result = compare(summary, summary)
    assert (
        result["categories"]["video-hot"]["trigger_to_gpu_presented"]["p95_ms"][
            "improvement_percent"
        ]
        == 0
    )


def test_manifest_rejects_source_escape(tmp_path):
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps({"samples": [{"path": "../production.mov"}]}))
    import pytest

    with pytest.raises(ValueError):
        _manifest(path)
