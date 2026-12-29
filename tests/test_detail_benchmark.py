from __future__ import annotations

import json

from tools.detail_benchmark import (
    compare,
    summarize,
    validate_comparison,
    validate_summary,
)


def test_detail_benchmark_summarizes_completed_and_cancelled(tmp_path) -> None:
    trace = tmp_path / "events.jsonl"
    events = [
        {"stage": "click_received", "generation": 1, "monotonic_ms": 100.0},
        {"stage": "route_visible", "generation": 1, "monotonic_ms": 105.0},
        {"stage": "image_presented", "generation": 1, "monotonic_ms": 180.0},
        {"stage": "face_presented", "generation": 1, "monotonic_ms": 200.0},
        {"stage": "click_received", "generation": 2, "monotonic_ms": 300.0},
        {"stage": "cancelled", "generation": 2, "monotonic_ms": 310.0},
    ]
    trace.write_text("".join(json.dumps(value) + "\n" for value in events))

    result = summarize([trace])

    assert result["cancelled"] == 1
    assert result["metrics"]["click_to_image"]["p95_ms"] == 80.0
    assert result["metrics"]["image_to_face"]["p50_ms"] == 20.0


def test_gallery_click_times_include_release_and_original_preloaded_source(tmp_path):
    trace = tmp_path / "events.jsonl"
    events = [
        ("click_received", 105, {}),
        ("benchmark_sample_started", 106, {"category": "raw", "press_at_ms": 30, "release_at_ms": 100}),
        ("video_preload_adopted", 108, {"source_at_ms": 10, "loaded_at_ms": 90}),
        ("media_loaded", 109, {}),
        ("first_valid_frame_decoded", 185, {}),
        ("video_first_frame_presented", 200, {}),
        ("desktop_video_visible", 250, {"clock": "dxgi_last_present", "present_ms": 214}),
        ("benchmark_video_cost", 201, {"process_cpu_ms": 202, "process_read_bytes": 100}),
    ]
    trace.write_text("\n".join(
        json.dumps(dict(stage=stage, generation=1, monotonic_ms=t, details=details))
        for stage, t, details in events
    ))
    result = summarize([trace])
    counters = result["diagnostics"]["video_open"]
    assert counters["process_cpu_ms"]["p50"] == 202
    assert counters["process_read_bytes"]["p95"] == 100
    assert counters["events"] == {"video_preload_adopted": 1}
    metrics = result["categories"]["raw"]
    assert metrics["release_to_click"]["p50_ms"] == 5
    assert metrics["release_to_presented"]["p50_ms"] == 100
    assert metrics["release_to_desktop_video_visible"]["p50_ms"] == 114
    assert metrics["press_to_presented"]["p50_ms"] == 170
    assert metrics["source_to_loaded"]["p50_ms"] == 80
    assert metrics["loaded_to_decoded"]["p50_ms"] == 95


def test_detail_benchmark_compares_percent_improvement() -> None:
    baseline = {"metrics": {"click_to_image": {"p50_ms": 100, "p95_ms": 200}}}
    candidate = {"metrics": {"click_to_image": {"p50_ms": 50, "p95_ms": 150}}}

    result = compare(baseline, candidate)

    metric = result["comparisons"]["click_to_image"]
    assert metric["p50_improvement_percent"] == 50.0
    assert metric["p95_improvement_percent"] == 25.0


def test_detail_benchmark_validates_category_relative_improvement() -> None:
    baseline = {
        "categories": {
            "jpeg-cold": {
                "click_to_image": {"p50_ms": 100, "p95_ms": 200},
            }
        }
    }
    candidate = {
        "categories": {
            "jpeg-cold": {
                "click_to_image": {"p50_ms": 60, "p95_ms": 150},
            }
        }
    }

    validation = validate_comparison(compare(baseline, candidate))

    assert validation["passed"] is True
    assert len(validation["checks"]) == 2


def test_detail_benchmark_accepts_production_presented_and_reports_cache_tiers(tmp_path) -> None:
    trace = tmp_path / "events.jsonl"
    events = [
        {"stage": "click_received", "generation": 4, "monotonic_ms": 10.0},
        {
            "stage": "surface_cache_hit",
            "generation": 4,
            "monotonic_ms": 12.0,
            "details": {"tier": "disk"},
        },
        {"stage": "gpu_upload", "generation": 4, "monotonic_ms": 15.0},
        {
            "stage": "backend_selected",
            "generation": 4,
            "monotonic_ms": 16.0,
            "details": {"backend": "wic", "duration_ms": 12.5},
        },
        {
            "stage": "decode_fallback",
            "generation": 4,
            "monotonic_ms": 17.0,
            "details": {"fallback": "wic_to_qt"},
        },
        {"stage": "presented", "generation": 4, "monotonic_ms": 20.0},
    ]
    trace.write_text("".join(json.dumps(value) + "\n" for value in events))

    result = summarize([trace])

    assert result["schema"] == 2
    assert result["metrics"]["click_to_image"]["p50_ms"] == 10.0
    assert result["diagnostics"]["surface_cache_hits"] == {"disk": 1}
    assert result["diagnostics"]["gpu_upload_count"] == 1
    assert result["diagnostics"]["backend_distribution"] == {"wic": 1}
    assert result["diagnostics"]["backend_decode_ms"] == {
        "wic": {
            "count": 1,
            "p50_ms": 12.5,
            "p95_ms": 12.5,
            "max_ms": 12.5,
        }
    }
    assert result["diagnostics"]["fallback_distribution"] == {"wic_to_qt": 1}


def test_detail_benchmark_groups_categories_and_validates_strict_gates(tmp_path) -> None:
    trace = tmp_path / "events.jsonl"
    events = []
    for generation in range(1, 31):
        events.extend(
            [
                {"stage": "click_received", "generation": generation, "monotonic_ms": 100.0},
                {
                    "stage": "benchmark_sample_started",
                    "generation": generation,
                    "monotonic_ms": 101.0,
                    "details": {"category": "jpeg-hot"},
                },
                {"stage": "route_visible", "generation": generation, "monotonic_ms": 110.0},
                {
                    "stage": "gui_task",
                    "generation": generation,
                    "monotonic_ms": 115.0,
                    "details": {"duration_ms": 5.0},
                },
                {"stage": "presented", "generation": generation, "monotonic_ms": 150.0},
            ]
        )
    trace.write_text("".join(json.dumps(value) + "\n" for value in events))

    summary = summarize([trace])
    validation = validate_summary(summary)

    assert summary["categories"]["jpeg-hot"]["click_to_image"]["count"] == 30
    assert validation["passed"] is True


def test_source_runner_isolates_settings_and_uses_python_entrypoint(tmp_path, monkeypatch):
    import sys
    from pathlib import Path
    from unittest.mock import Mock
    from tools import run_detail_packaged_benchmark as runner
    from iPhoto.bootstrap.bootstrap_settings import bootstrap_settings_path
    from iPhoto.settings.manager import default_settings_path

    (tmp_path / "clip.mov").write_bytes(b"fixture")
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"samples": [{"path": "clip.mov"}]}))

    def launch(command, *, cwd, env, **kwargs):
        assert command == [sys.executable, str(tmp_path / "src/entrypoint.py")]
        assert cwd == tmp_path
        for key in ("IPHOTO_DETAIL_BENCHMARK_PLAN", "IPHOTO_SETTINGS_PATH"):
            monkeypatch.setenv(key, env[key])
        assert default_settings_path() == bootstrap_settings_path() == Path(env["IPHOTO_SETTINGS_PATH"])
        plan = json.loads(Path(env["IPHOTO_DETAIL_BENCHMARK_PLAN"]).read_text())
        copy = Path(plan["library_root"]) / "clip.mov"
        assert not copy.samefile(tmp_path / "clip.mov")
        assert copy.read_bytes() == b"fixture"
        return Mock(returncode=7)

    monkeypatch.setattr(runner.subprocess, "run", launch)
    assert runner.main([
        "--source-tree", str(tmp_path), "--manifest", str(manifest),
        "--library", str(tmp_path), "--output-dir", str(tmp_path / "result"),
    ]) == 7


def test_detail_benchmark_rejects_untrimmed_start_and_accepts_overlap(tmp_path):
    events = []
    for generation, pts in enumerate((0, 5689017), 1):
        events.extend([
            dict(stage="video_first_frame_staged", generation=generation, monotonic_ms=10,
                 details=dict(pts_us=pts, end_pts_us=pts + 16683, trim_in_ms=5700, trim_out_ms=20000)),
            dict(stage="video_first_frame_presented", generation=generation, monotonic_ms=15),
        ])
    trace = tmp_path / "events.jsonl"
    trace.write_text("".join(json.dumps(event) + "\n" for event in events))
    result = summarize([trace])
    assert result["diagnostics"]["invalid_video_starts"] == 1
    assert not next(item for item in validate_summary(result)["checks"] if item["name"] == "invalid_video_starts")["passed"]
