import json
from pathlib import Path

import pytest

from tools import long_press_preview_benchmark as benchmark
from tools.long_press_preview_benchmark import compare, summarize, validate, _manifest
from tools.run_detail_packaged_benchmark import _copy_benchmark_library, _load_manifest


def _events(path, *, stale=False, cache_group="hot", platform="win32"):
    sequence = [
        ("sample_started", 0, {"category": "video-hot", "cache_group": cache_group, "platform": platform}),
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


def test_preload_timing_uses_real_source_and_load_even_if_adopted_after_trigger(tmp_path):
    path = tmp_path / "events.jsonl"
    _events(path)
    with path.open("a") as stream:
        for stage, stamp, details in (
            ("video_preload_adopted", 135, {"source_at_ms": -50, "loaded_at_ms": 110}),
            ("media_loaded", 136, {}),
        ):
            stream.write("\n" + json.dumps(dict(stage="preview_benchmark_" + stage,
                                                   generation=1, monotonic_ms=stamp, details=details)))
    metrics = summarize([path])["metrics"]
    assert metrics["media_load"]["p50_ms"] == 160
    assert metrics["pretrigger_media_preparation"]["p50_ms"] == 180


def test_desktop_latency_uses_verified_present_timestamp_instead_of_writer_time(tmp_path):
    path = tmp_path / "events.jsonl"
    _events(path)
    with path.open("a") as stream:
        for stage, stamp, details in (
            ("animation_end", 250, {}),
            ("video_visible", 260, {}),
            ("desktop_video_visible", 350, {"present_ms": 272, "clock": "dxgi_last_present"}),
        ):
            stream.write("\n" + json.dumps({
                "stage": "preview_benchmark_" + stage, "generation": 1, "monotonic_ms": stamp, "details": details,
            }))
    summary = summarize([path])
    assert summary["metrics"]["app_extra_wait"]["p95_ms"] == 10
    assert summary["metrics"]["extra_wait"]["p95_ms"] == 22
    assert summary["groups"][0]["desktop_samples"] == 1
    assert summary["groups"][0]["metrics"]["press_to_desktop_video_visible"]["p95_ms"] == 272
    assert summary["groups"][0]["metrics"]["trigger_to_desktop_video_visible"]["p95_ms"] == 142


def test_preview_breakdown_keeps_first_frame_and_playback_measurements_separate(tmp_path):
    path = tmp_path / "events.jsonl"
    _events(path)
    with path.open("a") as stream:
        for stage, stamp, details in (
            ("video_frame_map_end", 154, {"content_serial": 1, "duration_ms": 4}),
            ("video_frame_map_end", 191, {"content_serial": 2, "duration_ms": 1}),
            ("video_qbytearray_copy_end", 192, {"content_serial": 2, "duration_ms": 1, "bytes_copied": 4096}),
            ("warm_popup_retired", 451, {"reason": "size_changed"}),
        ):
            stream.write("\n" + json.dumps({
                "stage": "preview_benchmark_" + stage,
                "generation": 1,
                "monotonic_ms": stamp,
                "details": details,
            }))

    summary = summarize([path])
    metrics = summary["groups"][0]["metrics"]
    assert metrics["first_frame_video_frame_map"]["p95_ms"] == 4
    assert metrics["playback_video_frame_map"]["p95_ms"] == 1
    assert summary["diagnostics"]["resource_peaks"]["video_qbytearray_copy_bytes_copied"] == 4096
    assert summary["diagnostics"]["warm_popup"] == {"retired_size_changed": 1}


def test_dispatch_delay_starts_at_the_first_accepted_frame(tmp_path):
    path = tmp_path / "events.jsonl"
    _events(path)
    with path.open("a") as stream:
        for stage, generation, stamp, details in (
            ("preview_benchmark_request_bound", 1, 0, {"request_generation": 7}),
            ("preview_first_valid_frame_decoded", 7, 152, {"pts_us": 5000}),
            ("preview_first_frame_staged", 7, 155, {"content_serial": 1}),
        ):
            stream.write("\n" + json.dumps({
                "stage": stage, "generation": generation, "monotonic_ms": stamp, "details": details,
            }))

    metrics = summarize([path])["metrics"]
    assert metrics["trigger_to_decoded_frame"]["p50_ms"] == 20
    assert metrics["valid_frame_to_staged"]["p95_ms"] == 3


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


def test_cancelled_gestures_cannot_satisfy_the_presentation_minimum(tmp_path):
    path = tmp_path / "events.jsonl"
    _events(path)
    with path.open("a") as stream:
        for generation in range(2, 31):
            stream.write("\n" + json.dumps(dict(
                stage="preview_benchmark_sample_started",
                generation=generation,
                monotonic_ms=generation * 1000,
                details={"category": "video-hot", "cache_group": "hot", "platform": "win32",
                         "scenario": "cancel"},
            )))

    summary = summarize([path])
    assert summary["samples"] == 30
    assert [group["count"] for group in summary["presentation_samples"]] == [1]
    assert not validate(summary)["checks"]["minimum_samples"]


def test_presentation_minimum_is_per_cache_group_and_platform(tmp_path):
    paths = [tmp_path / f"events-{number}.jsonl" for number in range(3)]
    _events(paths[0])
    _events(paths[1], cache_group="cold")
    _events(paths[2], platform="linux")

    summary = summarize(paths)
    assert summary["samples"] == 3
    assert len(summary["presentation_samples"]) == 3
    assert validate(summary, minimum_samples=1)["passed"]
    assert not validate(summary, minimum_samples=2)["checks"]["minimum_samples"]


def test_packaged_validation_treats_absent_planned_group_as_zero_presentations(tmp_path):
    hot = tmp_path / "hot.jsonl"
    cold = tmp_path / "cold.jsonl"
    _events(hot)
    _events(cold, cache_group="cold")
    runtime = {
        "platform": "win32",
        "performance_evidence": True,
        "samples": [
            {"category": "video-hot", "cache_group": "hot"},
            {"category": "video-hot", "cache_group": "cold"},
            {"category": "cancel-only", "scenario": "cancel"},
        ],
    }

    result = validate(summarize([hot]), runtime, minimum_samples=1)

    assert not result["passed"]
    assert result["insufficient_presentation_groups"] == [
        {"category": "video-hot", "cache_group": "cold", "platform": "win32", "count": 0},
    ]
    assert validate(summarize([hot, cold]), runtime, minimum_samples=1)["passed"]


def test_collect_preserves_cancel_scenarios_from_the_manifest(tmp_path, monkeypatch):
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    (corpus / "clip.mov").touch()
    (corpus / "clip.ipo").write_bytes(b"original")
    (corpus / "override.ipo").write_bytes(b"benchmark")
    app = tmp_path / "iPhotron"
    app.touch()
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"samples": [
        {"path": "clip.mov", "category": "video-hot", "sidecar": "override.ipo"},
        {"path": "clip.mov", "category": "cancel-only", "scenario": "cancel", "sidecar": "override.ipo"},
    ]}))
    output = tmp_path / "run"

    def run(command, *, env, **_kwargs):
        plan = json.loads(Path(env["IPHOTO_PREVIEW_BENCHMARK_PLAN"]).read_text())
        assert (Path(plan["library_root"]) / "clip.ipo").read_bytes() == b"benchmark"
        assert (corpus / "clip.ipo").read_bytes() == b"original"
        _events(Path(env["IPHOTO_DETAIL_PROFILE_PATH"]))
        Path(env["IPHOTO_PREVIEW_BENCHMARK_METADATA"]).write_text(json.dumps({
            "result": "complete", "platform": "win32", "performance_evidence": True,
            "samples": [{"category": "video-hot"}, {"category": "cancel-only"}],
        }))
        return benchmark.subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(benchmark.subprocess, "run", run)
    result = benchmark.main([
        "collect", "--app", str(app), "--library", str(corpus),
        "--manifest", str(manifest), "--output-dir", str(output), "--repetitions", "1",
    ])

    assert result == 0
    runtime = json.loads((output / "runtime.json").read_text())
    assert runtime["samples"][1]["scenario"] == "cancel"
    assert json.loads((output / "validation.json").read_text())["passed"]


def test_raster_samples_do_not_pass_packaged_gpu_validation(tmp_path):
    gpu = tmp_path / "gpu.jsonl"
    raster = tmp_path / "raster.jsonl"
    _events(gpu)
    raster.write_text(gpu.read_text().replace("gpu_presented", "raster_presented"))

    runtime = {"performance_evidence": True}
    assert validate(summarize([gpu]), runtime, minimum_samples=1)["passed"]
    assert not validate(summarize([raster]), runtime, minimum_samples=1)["passed"]
    assert not validate(summarize([gpu, raster]), runtime, minimum_samples=1)["passed"]


def test_preview_closed_while_held_fails_even_after_the_first_frame(tmp_path):
    path = tmp_path / "events.jsonl"
    _events(path)
    records = [json.loads(line) for line in path.read_text().splitlines()]
    records.extend([
        dict(stage="preview_benchmark_request_bound", generation=1, monotonic_ms=1,
             details={"request_generation": 7}),
        dict(stage="preview_closed", generation=7, monotonic_ms=250, details={}),
    ])
    path.write_text("\n".join(json.dumps(record) for record in records))

    summary = summarize([path])
    assert summary["diagnostics"]["failed"] == 1
    assert not validate(summary, minimum_samples=1)["passed"]


@pytest.mark.parametrize("relative", [
    "../production.mov", r"\album\clip.mov", r"D:clip.mov", r"C:\album\clip.mov",
    r"\\server\share\clip.mov", r"album\..\clip.mov",
])
@pytest.mark.parametrize("field", ["path", "switch_paths", "extra_paths", "sidecar"])
def test_manifest_rejects_source_escape(tmp_path, relative, field):
    path = tmp_path / "manifest.json"
    sample = {"path": "clip.mov"}
    if field == "sidecar":
        relative = relative.replace(".mov", ".ipo")
    sample[field] = [relative] if field.endswith("_paths") else relative
    path.write_text(json.dumps({"samples": [sample]}))
    with pytest.raises(ValueError, match="within the library"):
        _manifest(path)
    if field in {"path", "switch_paths"}:
        with pytest.raises(ValueError, match="within the library"):
            _load_manifest(path)


@pytest.mark.parametrize("linked_root", ["source", "destination"])
def test_copy_refuses_sample_directory_symlinks_outside_library(tmp_path, linked_root):
    source, destination, outside = (tmp_path / name for name in ("source", "destination", "outside"))
    for folder in (source, destination, outside):
        folder.mkdir()
    (outside / "clip.mov").write_bytes(b"untouched")
    if linked_root == "destination":
        (source / "album").mkdir()
        (source / "album/clip.mov").write_bytes(b"sample")
    try:
        (tmp_path / linked_root / "album").symlink_to(outside, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"Directory symlinks unavailable: {exc}")

    with pytest.raises(ValueError, match="within the library"):
        _copy_benchmark_library(source, destination, [{"path": "album/clip.mov"}])
    assert (outside / "clip.mov").read_bytes() == b"untouched"


def test_pretrigger_production_events_are_bound_without_changing_visible_endpoint(tmp_path):
    path = tmp_path / "events.jsonl"
    _events(path)
    records = [json.loads(line) for line in path.read_text().splitlines()]
    records += [
        dict(stage="preview_benchmark_request_bound", generation=1, monotonic_ms=1,
             details={"request_generation": 7}),
        dict(stage="preview_video_source_set", generation=7, monotonic_ms=20, details={}),
        dict(stage="preview_gpu_initialize_end", generation=7, monotonic_ms=155,
             details={"duration_ms": 12}),
        dict(stage="preview_placeholder_visible", generation=7, monotonic_ms=131, details={}),
    ]
    path.write_text("\n".join(json.dumps(value) for value in records))
    result = summarize([path])
    assert result["metrics"]["trigger_to_source"]["p50_ms"] == -110
    assert result["metrics"]["trigger_to_gpu_presented"]["p50_ms"] == 30
    assert result["metrics"]["trigger_to_placeholder"]["p50_ms"] == 1
    assert result["metrics"]["gpu_initialize"]["p50_ms"] == 12
