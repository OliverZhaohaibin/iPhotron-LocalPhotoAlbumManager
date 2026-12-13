#!/usr/bin/env python3
"""Collect, summarize and compare isolated native long-press preview traces."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import uuid
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tools.detail_benchmark import _percentile
from tools.run_detail_packaged_benchmark import _copy_benchmark_library, _resolve_executable

PREFIX = "preview_benchmark_"


def metric(values):
    return dict(
        count=len(values),
        p50_ms=_percentile(values, 0.5),
        p95_ms=_percentile(values, 0.95),
        p99_ms=_percentile(values, 0.99),
        max_ms=max(values) if values else None,
    )


def _presentation_group(sample, *, platform="unknown"):
    return (
        str(sample.get("category", "unknown")),
        str(sample.get("cache_group", "hot")),
        str(sample.get("platform", platform)),
    )


def summarize(paths):
    samples = defaultdict(list)
    for path in paths:
        records = []
        for line in Path(path).read_text().splitlines():
            try:
                value = json.loads(line)
                records.append(value)
                if str(value.get("stage", "")).startswith(PREFIX):
                    samples[(str(path), int(value["generation"]))].append(value)
            except (ValueError, TypeError, KeyError):
                continue
        bindings = {
            int(v["details"]["request_generation"]): int(v["generation"])
            for v in records if v.get("stage") == PREFIX + "request_bound"
        }
        aliases = {"preparation_started": "metadata_prepare_start",
                   "preparation_ready": "metadata_ready", "video_source_set": "source_set",
                   "first_valid_frame_decoded": "decoded_frame", "gui_prepare": "controller_trigger"}
        for value in records:
            stage = str(value.get("stage", ""))
            request = value.get("generation")
            if stage.startswith("preview_") and not stage.startswith(PREFIX) and request in bindings:
                stage = stage[len("preview_"):]
                sample = samples[(str(path), bindings[request])]
                if stage == "first_valid_frame_decoded":
                    sample.append({**value, "stage": PREFIX + stage})
                sample.append({
                    **value, "stage": PREFIX + aliases.get(stage, stage),
                })
    values = defaultdict(list)
    categories = defaultdict(lambda: defaultdict(list))
    groups = defaultdict(lambda: defaultdict(list))
    presentation_samples = defaultdict(int)
    desktop_samples = defaultdict(int)
    io = defaultdict(int)
    resources = defaultdict(list)
    warm_popup_events = defaultdict(int)
    closed_resources = defaultdict(list)
    probe_count = gui_probes = stale_presented = 0
    gpu_presentations = raster_presentations = 0
    fps = []
    playback_fps = defaultdict(list)
    failures = cancelled = decoded_before_trigger = invalid_trim = 0
    input_cancellations = 0
    desktop_statuses = defaultdict(int)
    desktop_early = 0
    for events in samples.values():
        stages = {}
        frames = []
        gui_delays = []
        category = "unknown"
        released = None
        is_presented = False
        sample_details = None
        trim_verified = True
        desktop_visible_ms = None
        interval_details = defaultdict(list)
        for value in sorted(events, key=lambda v: float(v["monotonic_ms"])):
            stage = value["stage"][len(PREFIX) :]
            stamp = float(value["monotonic_ms"])
            details = value.get("details", {})
            stages.setdefault(stage, stamp)
            if stage == "sample_started":
                category = str(details.get("category", "unknown"))
                sample_details = details
            if stage == "frame_presented":
                frames.append(stamp)
            if stage in ("gpu_presented", "raster_presented"):
                if released is not None:
                    stale_presented += 1
                is_presented = True
            if stage == "release":
                released = stamp
            if stage == "gui_prepare":
                duration = float(details["duration_ms"])
                values["gui_prepare"].append(duration)
                interval_details["gui_prepare"].append(duration)
                for name, count in details.get("io_counts", {}).items():
                    io[name] += int(count)
            if stage == "gui_task":
                values["gui_event_loop_task"].append(float(details["duration_ms"]))
            if stage == "gui_press":
                duration = float(details["duration_ms"])
                values["gui_press"].append(duration)
                interval_details["gui_press"].append(duration)
            if stage == "gui_delay":
                delay = float(details["duration_ms"])
                values["gui_event_loop_delay"].append(delay)
                gui_delays.append((stamp, delay))
            if stage == "source_clear" and "duration_ms" in details:
                duration = float(details["duration_ms"])
                values["source_clear"].append(duration)
                categories[category]["source_clear"].append(duration)
            if stage.endswith("_end") and isinstance(details.get("duration_ms"), (int, float)):
                name = stage[:-4]
                duration = float(details["duration_ms"])
                values[name].append(duration)
                interval_details[name].append(duration)
                if isinstance(details.get("content_serial"), int) and name.startswith(("video_", "threaded_video_")):
                    phase = "first_frame" if details["content_serial"] == 1 else "playback"
                    interval_details[f"{phase}_{name}"].append(duration)
                for field in ("bytes_copied", "upload_bytes"):
                    if details.get("success", True) and isinstance(details.get(field), int):
                        resources[f"{name}_{field}"].append(details[field])
            if stage == "warm_popup_retired":
                warm_popup_events["retired_" + str(details.get("reason", "unknown"))] += 1
            if stage in ("warm_popup_parked", "warm_popup_resized", "warm_popup_submit", "render_target"):
                warm_popup_events[stage] += 1
            if stage == "gpu_presented" and details.get("warm_popup"):
                warm_popup_events["presented_warm"] += 1
            if stage == "desktop_validation":
                desktop_statuses[str(details.get("status", "unknown"))] += 1
            if (stage == "desktop_video_visible" and details.get("clock") == "dxgi_last_present"
                    and isinstance(details.get("present_ms"), (int, float)) and desktop_visible_ms is None):
                desktop_visible_ms = float(details["present_ms"])
            if stage == "probe":
                probe_count += 1
                gui_probes += int(bool(details.get("gui")))
            if stage == "visible_content" and details.get("trim_verified") is False:
                invalid_trim += 1
                trim_verified = False
            if stage in ("resource", "resource_idle"):
                for name in ("rss_bytes", "private_bytes", "cpu_percent", "threads", "handles",
                             "gpu_dedicated_bytes", "gpu_shared_bytes", "gpu_engine_percent",
                             "gpu_video_decode_percent", "gpu_copy_percent"):
                    if isinstance(details.get(name), (int, float)):
                        key = name if stage == "resource" else "idle_" + name
                        resources[key].append(details[name])
            if stage == "closed":
                for name in ("media_sources", "sink_frames", "retained_frames", "media_texture_bytes",
                             "foreground_lease_held", "threaded_decoder_busy"):
                    if isinstance(details.get(name), int):
                        closed_resources[name].append(int(details[name]))
        for name, start, end in (
            ("press_to_trigger", "press", "trigger"),
            ("trigger_to_popup", "trigger", "popup_visible"),
            ("trigger_to_source", "trigger", "source_set"),
            ("trigger_to_decoded_frame", "trigger", "decoded_frame"),
            ("trigger_to_gpu_presented", "trigger", "gpu_presented"),
            ("trigger_to_raster_presented", "trigger", "raster_presented"),
            ("release_to_closed", "release", "closed"),
            ("press_to_decoded_frame", "press", "decoded_frame"),
            ("trigger_to_placeholder", "trigger", "placeholder_visible"),
            ("trigger_to_animation", "trigger", "animation_start"),
            ("animation_duration", "animation_start", "animation_end"),
            ("media_load", "source_set", "media_loaded"),
            ("metadata_prepare", "metadata_prepare_start", "metadata_ready"),
            ("trigger_to_video_visible", "trigger", "video_visible"),
            ("valid_frame_to_staged", "first_valid_frame_decoded", "first_frame_staged"),
            ("frame_staged_to_content_submitted", "first_frame_staged", "reveal_content_submitted"),
            ("content_submitted_to_armed", "reveal_content_submitted", "reveal_armed"),
            ("arm_to_composition", "reveal_armed", "reveal_composition_submitted"),
            ("app_extra_wait", "animation_end", "video_visible"),
            ("release_to_resources_released", "release", "resources_released"),
            ("release_to_media_resources_released", "release", "media_resources_released"),
        ):
            if start in stages and end in stages:
                elapsed = stages[end] - stages[start]
                values[name].append(elapsed)
                categories[category][name].append(elapsed)
                interval_details[name].append(elapsed)
        if (desktop_visible_ms is not None and stages.get("press", float("inf")) <= desktop_visible_ms
                <= stages.get("release", -float("inf")) and "animation_end" in stages and "trigger" in stages):
            elapsed = desktop_visible_ms - stages["animation_end"]
            desktop_early += int(elapsed < 0)
            if sample_details is not None:
                desktop_samples[_presentation_group(sample_details)] += 1
            for name, duration in (("extra_wait", max(0, elapsed)),
                                   ("press_to_desktop_video_visible", desktop_visible_ms - stages["press"]),
                                   ("trigger_to_desktop_video_visible", desktop_visible_ms - stages["trigger"])):
                values[name].append(duration)
                categories[category][name].append(duration)
                interval_details[name].append(duration)
        if "source_set" in stages and "trigger" in stages and "decoded_frame" in stages:
            overlap = max(0, min(stages["trigger"], stages["decoded_frame"]) - stages["source_set"])
            values["pretrigger_media_preparation"].append(overlap)
            decoded_before_trigger += int(stages["decoded_frame"] < stages["trigger"])
        if sample_details is not None:
            gpu_presentations += int("gpu_presented" in stages)
            raster_presentations += int("raster_presented" in stages)
            closed_before_release = (
                is_presented and "closed" in stages and "release" in stages
                and stages["closed"] < stages["release"]
            )
            if "unexpected_input_cancel" in stages:
                input_cancellations += 1
            elif closed_before_release or "ended_before_release" in stages or "sample_timeout" in stages:
                failures += 1
            elif not is_presented:
                if "trigger" in stages:
                    failures += 1
                else:
                    cancelled += 1
            if sample_details.get("scenario") != "cancel":
                group = _presentation_group(sample_details)
                for name, timings in interval_details.items():
                    groups[group][name].extend(timings)
                first_presentation = min(
                    stages.get("gpu_presented", float("inf")),
                    stages.get("raster_presented", float("inf")),
                )
                valid_sample = (
                    trim_verified and "ended_before_release" not in stages
                    and all(stage in stages for stage in ("trigger", "release", "closed"))
                    and stages["trigger"] <= first_presentation <= stages["release"] <= stages["closed"]
                )
                presentation_samples[group] += int(valid_sample)
        if len(frames) >= 3 and frames[-1] > frames[0]:
            fps.append((len(frames) - 1) * 1000 / (frames[-1] - frames[0]))
        if is_presented and released is not None:
            revealed = stages.get("gpu_presented", stages.get("raster_presented"))
            delays = [delay for stamp, delay in gui_delays if revealed <= stamp <= released]
            values["playback_gui_event_loop_delay"].extend(delays)
            categories[category]["playback_gui_event_loop_delay"].extend(delays)
            visible_frames = [stamp for stamp in frames if revealed <= stamp <= released]
            if len(visible_frames) >= 3 and visible_frames[-1] > visible_frames[0]:
                playback_fps[category].append(
                    (len(visible_frames) - 1) * 1000 / (visible_frames[-1] - visible_frames[0]),
                )
    return dict(
        schema=2,
        samples=sum(
            1 for e in samples.values() if any(v["stage"] == PREFIX + "sample_started" for v in e)
        ),
        metrics={k: metric(v) for k, v in values.items()},
        categories={
            k: {n: metric(v) for n, v in groups.items()} for k, groups in categories.items()
        },
        presentation_samples=[
            dict(category=category, cache_group=cache_group, platform=platform, count=count)
            for (category, cache_group, platform), count in sorted(presentation_samples.items())
        ],
        groups=[
            dict(category=category, cache_group=cache_group, platform=platform,
                 desktop_samples=desktop_samples[(category, cache_group, platform)],
                 metrics={name: metric(samples) for name, samples in sorted(timings.items())})
            for (category, cache_group, platform), timings in sorted(groups.items())
        ],
        diagnostics=dict(
            gui_io=dict(io),
            ffprobe_calls=probe_count,
            gui_ffprobe_calls=gui_probes,
            stale_presented=stale_presented,
            gpu_presentations=gpu_presentations,
            raster_presentations=raster_presentations,
            failed=failures,
            cancelled=cancelled,
            input_cancellations=input_cancellations,
            decoded_before_trigger=decoded_before_trigger,
            invalid_trim_presentations=invalid_trim,
            desktop_validation=dict(desktop_statuses),
            desktop_early_presentations=desktop_early,
            warm_popup=dict(warm_popup_events),
            fps=dict(count=len(fps), p50=_percentile(fps, 0.5), p95=_percentile(fps, 0.95)),
            playback_fps={
                k: dict(count=len(v), p50=_percentile(v, 0.5), p95=_percentile(v, 0.95))
                for k, v in playback_fps.items()
            },
            resource_peaks={k: max(v) for k, v in resources.items()},
            resource_stats={
                key: dict(count=len(series), p50=_percentile(series, 0.5), p95=_percentile(series, 0.95),
                          p99=_percentile(series, 0.99), max=max(series))
                for key, series in resources.items()
            },
            closed_resource_max={key: max(series) for key, series in closed_resources.items()},
        ),
    )


def validate(summary, runtime=None, minimum_samples=30):
    d = summary["diagnostics"]
    counts = {
        _presentation_group(group): group["count"]
        for group in summary.get("presentation_samples", [])
    }
    required_groups = set(counts)
    if runtime is not None:
        required_groups.update(
            _presentation_group(sample, platform=runtime.get("platform", "unknown"))
            for sample in runtime.get("samples", [])
            if sample.get("scenario") != "cancel"
        )
    insufficient_groups = [
        dict(category=group[0], cache_group=group[1], platform=group[2], count=counts.get(group, 0))
        for group in sorted(required_groups)
        if counts.get(group, 0) < minimum_samples
    ]
    checks = dict(
        minimum_samples=bool(required_groups) and not insufficient_groups,
        gui_ffprobe=d["gui_ffprobe_calls"] == 0,
        gui_video_read=d["gui_io"].get("read_bytes", 0) == 0,
        stale_presented=d["stale_presented"] == 0,
        failed=d["failed"] == 0,
        trim_verified=d.get("invalid_trim_presentations", 0) == 0,
        desktop_reveal_order=d.get("desktop_early_presentations", 0) == 0,
    )
    if runtime is not None:
        checks["native_packaged_evidence"] = bool(runtime.get("performance_evidence"))
        checks["gpu_presentations"] = (
            d.get("gpu_presentations", 0) > 0 and d.get("raster_presentations", 0) == 0
        )
    target = summary["metrics"].get("gui_prepare", {}).get("p95_ms")
    return dict(
        passed=all(checks.values()),
        checks=checks,
        insufficient_presentation_groups=insufficient_groups,
        targets=dict(
            gui_prepare_p95_ms=target,
            gui_prepare_target_met=isinstance(target, (int, float)) and target <= 5,
        ),
        pending=["hardware decode verification", "GPU utilization", "visual correctness sign-off"],
    )


def compare(baseline, candidate):
    result = {}
    for category, metrics in candidate["categories"].items():
        result[category] = {}
        for name, current in metrics.items():
            previous = baseline.get("categories", {}).get(category, {}).get(name, {})
            result[category][name] = {}
            for field in ("p50_ms", "p95_ms", "p99_ms", "max_ms"):
                before, after = previous.get(field), current.get(field)
                result[category][name][field] = dict(
                    baseline=before,
                    candidate=after,
                    improvement_percent=round((before - after) * 100 / before, 2)
                    if isinstance(before, (int, float))
                    and before > 0
                    and isinstance(after, (int, float))
                    else None,
                )
    return dict(schema=1, categories=result)


def _manifest(path):
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data.get("samples"), list) or not data["samples"]:
        raise ValueError("manifest requires samples")
    sidecars = {}
    for item in data["samples"]:
        sidecar = item.get("sidecar")
        media = Path(item["path"])
        if sidecars.setdefault(media, sidecar) != sidecar:
            raise ValueError("samples for the same asset must use the same sidecar")
        paths = [item["path"], *item.get("extra_paths", []), *item.get("switch_paths", [])]
        if sidecar is not None:
            if Path(sidecar).suffix.lower() != ".ipo":
                raise ValueError("sample sidecar must be an .ipo file")
            paths.append(sidecar)
        for value in paths:
            relative = Path(str(value))
            if relative.is_absolute() or ".." in relative.parts:
                raise ValueError("sample paths must remain inside the corpus")
        probe = item.get("desktop_probe")
        if probe is not None:
            region = probe.get("region") if isinstance(probe, dict) else None
            if (not isinstance(region, list) or len(region) != 3
                    or not all(type(value) is int for value in region) or not 5 <= region[2] <= 4096):
                raise ValueError("desktop_probe.region requires physical x, y, and scanline width")
            signature = probe.get("video_rgb")
            if signature is not None and (
                not isinstance(signature, list) or len(signature) != 15
                or not all(type(value) is int and 0 <= value <= 255 for value in signature)
            ):
                raise ValueError("desktop_probe.video_rgb requires five RGB pixel triples")
    return data


def collect(args):
    manifest = _manifest(args.manifest)
    output = args.output_dir.absolute()
    output.mkdir(parents=True, exist_ok=True)
    events = output / "events.jsonl"
    runtime_path = output / "runtime.json"
    if events.exists():
        raise ValueError("output directory already contains events.jsonl; choose a fresh directory")
    with tempfile.TemporaryDirectory(prefix="iphoto-preview-benchmark-") as temporary:
        scratch = Path(temporary)
        library = (scratch / "library").resolve()
        copy_items = []
        for item in manifest["samples"]:
            copy_items.append(
                {
                    "path": item["path"],
                    "switch_paths": [*item.get("extra_paths", []), *item.get("switch_paths", [])],
                }
            )
        _copy_benchmark_library(args.library.absolute(), library, copy_items)
        for item in manifest["samples"]:
            if item.get("sidecar") is not None:
                target = (library / item["path"]).with_suffix(".ipo")
                shutil.copyfile(args.library / item["sidecar"], target)
        plan_path = scratch / "plan.json"
        plan_path.write_text(
            json.dumps(
                {
                    **manifest,
                    "library_root": str(library),
                    "repetitions": args.repetitions,
                    "hold_ms": args.hold_ms,
                    "capture_frames": args.capture_frames,
                    "desktop_timestamp_exe": str(args.desktop_timestamp_exe.resolve(strict=True))
                    if getattr(args, "desktop_timestamp_exe", None) is not None else None,
                }
            )
        )
        env = os.environ.copy()
        env.setdefault("IPHOTO_LOG_DIR", str(output / "application-logs"))
        env.update(
            IPHOTO_DETAIL_PROFILE="1",
            IPHOTO_DETAIL_PROFILE_PATH=str(events),
            IPHOTO_PREVIEW_BENCHMARK_PLAN=str(plan_path),
            IPHOTO_PREVIEW_BENCHMARK_METADATA=str(runtime_path),
            IPHOTO_PREVIEW_BENCHMARK_COMMIT=args.commit,
            IPHOTO_PREVIEW_BENCHMARK_VARIANT=getattr(args, "variant", "final"),
            IPHOTO_PREVIEW_SHADER_CACHE_NAMESPACE=getattr(args, "shader_cache_namespace", None) or uuid.uuid4().hex,
            IPHOTO_SETTINGS_PATH=str(scratch / "settings.json"),
        )
        experiments = getattr(args, "experiment", ())
        if experiments:
            env["IPHOTO_PREVIEW_EXPERIMENTS"] = ",".join(experiments)
        if args.source_tree:
            command = [sys.executable, str(args.source_tree.absolute() / "src/entrypoint.py")]
        else:
            command = [str(_resolve_executable(args.app))]
        with (
            (output / "stdout.log").open("w") as stdout,
            (output / "stderr.log").open("w") as stderr,
        ):
            completed = subprocess.run(
                command,
                env=env,
                cwd=args.source_tree.absolute() if args.source_tree else None,
                stdout=stdout,
                stderr=stderr,
                timeout=args.timeout_seconds,
                check=False,
            )
    if not events.exists() or not runtime_path.exists():
        print(
            json.dumps(
                {
                    "result": "process_exited_before_completion",
                    "returncode": completed.returncode,
                    "performance_evidence": False,
                    "output_dir": str(output),
                }
            )
        )
        return completed.returncode or 2
    summary = summarize([events])
    runtime = json.loads(runtime_path.read_text())
    # Keep the plan available to standalone validation, including for older apps
    # whose runtime files omit the scenario for intentional cancellations.
    runtime["samples"] = [
        dict(
            category=str(item.get("category", "unknown")),
            cache_group=str(item.get("cache_group", "hot")),
            scenario=str(item.get("scenario", "open")),
        )
        for item in manifest["samples"]
    ]
    _write(runtime_path, runtime)
    validation = validate(summary, runtime, minimum_samples=args.repetitions)
    _write(output / "summary.json", summary)
    _write(output / "validation.json", validation)
    if args.baseline_summary:
        _write(
            output / "comparison.json",
            compare(json.loads(args.baseline_summary.read_text()), summary),
        )
    print(
        json.dumps(
            {
                "result": runtime.get("result"),
                "performance_evidence": runtime.get("performance_evidence"),
                "samples": summary["samples"],
                "output_dir": str(output),
            },
            ensure_ascii=False,
        )
    )
    return (
        (0 if runtime.get("result") == "complete" else 2)
        if args.source_tree
        else (0 if validation["passed"] and completed.returncode == 0 else 2)
    )


def _write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("collect")
    source = run.add_mutually_exclusive_group(required=True)
    source.add_argument("--app", type=Path)
    source.add_argument(
        "--source-tree", type=Path, help="diagnostic source run; never formal packaged evidence"
    )
    run.add_argument("--library", type=Path, required=True)
    run.add_argument("--manifest", type=Path, required=True)
    run.add_argument("--output-dir", type=Path, required=True)
    run.add_argument("--repetitions", type=int, default=30)
    run.add_argument("--hold-ms", type=int, default=2500)
    run.add_argument("--capture-frames", action="store_true", help="functional visual checks only; invalidates formal performance evidence")
    run.add_argument("--desktop-timestamp-exe", type=Path, help="optional DXGI helper for manifest desktop_probe samples")
    run.add_argument("--timeout-seconds", type=int, default=1800)
    run.add_argument("--commit", default="unknown")
    run.add_argument("--variant", choices=("baseline", "a", "b", "c", "final"), default="final")
    run.add_argument("--experiment", action="append", default=[],
                     help="enable a named experiment supported by the selected source tree")
    run.add_argument("--shader-cache-namespace", help="reuse only within an isolated miss/hit suite")
    run.add_argument("--baseline-summary", type=Path)
    summary = commands.add_parser("summarize")
    summary.add_argument("events", nargs="+", type=Path)
    summary.add_argument("--output", type=Path, required=True)
    check = commands.add_parser("validate")
    check.add_argument("summary", type=Path)
    check.add_argument("--runtime", type=Path)
    check.add_argument("--minimum-samples", type=int, default=30)
    check.add_argument("--output", type=Path, required=True)
    comparison = commands.add_parser("compare")
    comparison.add_argument("baseline", type=Path)
    comparison.add_argument("candidate", type=Path)
    comparison.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.command == "collect":
        return collect(args)
    if args.command == "summarize":
        value = summarize(args.events)
    elif args.command == "validate":
        value = validate(
            json.loads(args.summary.read_text()),
            json.loads(args.runtime.read_text()) if args.runtime else None,
            args.minimum_samples,
        )
    else:
        value = compare(
            json.loads(args.baseline.read_text()), json.loads(args.candidate.read_text())
        )
    _write(args.output, value)
    return 0 if args.command != "validate" or value["passed"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
