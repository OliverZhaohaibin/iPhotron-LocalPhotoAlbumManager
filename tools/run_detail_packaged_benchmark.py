#!/usr/bin/env python3
"""Run the isolated Detail harness against a package or a source checkout."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path, PureWindowsPath

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools.detail_benchmark import (
    compare,
    summarize,
    validate_comparison,
    validate_desktop_probe,
    validate_summary,
)


def _resolve_executable(value: Path) -> Path:
    candidate = value.expanduser().absolute()
    if candidate.suffix == ".app" and candidate.is_dir():
        macos_dir = candidate / "Contents" / "MacOS"
        executables = sorted(
            path for path in macos_dir.iterdir()
            if path.is_file() and os.access(path, os.X_OK)
        )
        if not executables:
            raise ValueError(f"app bundle has no executable: {candidate}")
        return executables[0]
    if not candidate.is_file():
        raise ValueError(f"packaged executable does not exist: {candidate}")
    return candidate


def _sample_path(value: str | Path) -> Path:
    # Manifests travel between platforms. A rooted or drive-relative Windows
    # path can replace part of the destination even when is_absolute() is false.
    relative = Path(value)
    windows = PureWindowsPath(value)
    if (not relative.parts or relative.anchor or windows.anchor
            or ".." in relative.parts or ".." in windows.parts):
        raise ValueError(f"sample path must remain within the library: {value}")
    return relative


def _sample_file(root: Path, relative: Path) -> Path:
    candidate = root / _sample_path(relative)
    if not candidate.resolve().is_relative_to(root.resolve()):
        raise ValueError(f"sample path must remain within the library: {relative}")
    return candidate


def _load_manifest(path: Path) -> dict:
    payload = json.loads(path.read_text(encoding="utf-8"))
    samples = payload.get("samples")
    if not isinstance(samples, list) or not samples:
        raise ValueError("manifest requires a non-empty samples array")
    for item in samples:
        if not isinstance(item, dict) or not str(item.get("path") or "").strip():
            raise ValueError("each manifest sample requires a relative path")
        switch_paths = item.get("switch_paths", [])
        if not isinstance(switch_paths, list):
            raise ValueError("sample switch_paths must be an array")
        for value in (item["path"], *switch_paths):
            _sample_path(value)
        if "desktop_probe" in item:
            validate_desktop_probe(item["desktop_probe"])
    return payload


def _copy_benchmark_library(source_root: Path, destination: Path, samples: list[dict]) -> None:
    destination.mkdir(parents=True, exist_ok=True)
    copied: set[Path] = set()
    for item in samples:
        relatives = [Path(str(item["path"]))]
        relatives.extend(Path(str(value)) for value in item.get("switch_paths", ()))
        for relative in relatives:
            if relative in copied:
                continue
            copied.add(relative)
            source = _sample_file(source_root, relative)
            if not source.is_file():
                raise ValueError(f"sample does not exist: {source}")
            target = _sample_file(destination, relative)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
            sidecar_rel = relative.with_suffix(".ipo")
            sidecar = _sample_file(source_root, sidecar_rel)
            if sidecar.is_file():
                shutil.copy2(sidecar, _sample_file(destination, sidecar_rel))


def run(args: argparse.Namespace) -> int:
    source_tree = args.source_tree.absolute() if args.source_tree else None
    command = (
        [sys.executable, str(source_tree / "src/entrypoint.py")]
        if source_tree else [str(_resolve_executable(args.app))]
    )
    source_library = args.library.expanduser().absolute()
    manifest = _load_manifest(args.manifest)
    output_dir = args.output_dir.expanduser().absolute()
    output_dir.mkdir(parents=True, exist_ok=True)
    events_path = output_dir / "events.jsonl"
    if events_path.exists():
        raise ValueError("use a new output directory for each benchmark")
    metadata_path = output_dir / "runtime.json"
    summary_path = output_dir / "summary.json"
    validation_path = output_dir / "validation.json"

    with tempfile.TemporaryDirectory(prefix="iphoto-detail-benchmark-") as temporary:
        # Match the session's canonical root (e.g. /var -> /private/var on macOS).
        library_copy = Path(temporary).resolve() / "library"
        _copy_benchmark_library(source_library, library_copy, manifest["samples"])
        plan = {
            **manifest,
            "library_root": str(library_copy),
            "repetitions": max(1, int(args.repetitions)),
            "desktop_timestamp_exe": str(args.desktop_timestamp_exe.resolve(strict=True))
            if getattr(args, "desktop_timestamp_exe", None) else None,
        }
        plan_path = Path(temporary) / "plan.json"
        plan_path.write_text(json.dumps(plan, indent=2) + "\n", encoding="utf-8")
        environment = os.environ.copy()
        environment.update(
            {
                "IPHOTO_DETAIL_PROFILE": "1",
                "IPHOTO_DETAIL_PROFILE_PATH": str(events_path),
                "IPHOTO_DETAIL_BENCHMARK_PLAN": str(plan_path),
                "IPHOTO_DETAIL_BENCHMARK_METADATA": str(metadata_path),
                "IPHOTO_DETAIL_BENCHMARK_COMMIT": str(args.commit),
                "IPHOTO_DETAIL_BENCHMARK_BUILD": str(args.build_label),
                "IPHOTO_SETTINGS_PATH": str(Path(temporary) / "settings.json"),
                "IPHOTO_LOG_DIR": str(output_dir / "application-logs"),
            }
        )
        completed = subprocess.run(  # noqa: S603 - explicit benchmark target
            command,
            cwd=source_tree,
            env=environment,
            check=False,
            timeout=max(60, int(args.timeout_seconds)),
        )

    if not events_path.is_file() or not metadata_path.is_file():
        return completed.returncode or 2
    summary = summarize([events_path])
    summary_path.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    validation = validate_summary(summary, minimum_samples=max(1, int(args.repetitions)))
    validation_path.write_text(json.dumps(validation, indent=2) + "\n", encoding="utf-8")
    comparison_validation = None
    if args.baseline_summary is not None:
        baseline = json.loads(args.baseline_summary.read_text(encoding="utf-8"))
        comparison = compare(baseline, summary)
        (output_dir / "comparison.json").write_text(
            json.dumps(comparison, indent=2) + "\n",
            encoding="utf-8",
        )
        comparison_validation = validate_comparison(comparison)
        (output_dir / "comparison_validation.json").write_text(
            json.dumps(comparison_validation, indent=2) + "\n",
            encoding="utf-8",
        )
    runtime = json.loads(metadata_path.read_text(encoding="utf-8"))
    passed = (
        completed.returncode == 0
        and runtime.get("result") == "complete"
        and validation["passed"]
        and (comparison_validation is None or comparison_validation["passed"])
    )
    return 0 if passed else 2


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--app", type=Path)
    target.add_argument("--source-tree", type=Path, help="run the checkout with this Python interpreter")
    parser.add_argument("--library", required=True, type=Path)
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument("--repetitions", type=int, default=30)
    parser.add_argument("--timeout-seconds", type=int, default=3600)
    parser.add_argument("--desktop-timestamp-exe", type=Path, help="DXGI helper for gallery-click samples")
    parser.add_argument("--baseline-summary", type=Path)
    parser.add_argument("--commit", default="unknown")
    parser.add_argument("--build-label", choices=("baseline", "candidate"), default="candidate")
    return run(parser.parse_args(argv))


if __name__ == "__main__":
    raise SystemExit(main())
