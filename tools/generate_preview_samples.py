#!/usr/bin/env python3
"""Generate dedicated, labelled SDR preview fixtures without touching a library."""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from iPhoto.io.sidecar import save_adjustments
from iPhoto.utils.ffmpeg import _run_command, probe_video_rotation


def generate(output: Path, *, full: bool = False, duration: float = 4) -> Path:
    output = output.expanduser().absolute()
    output.mkdir(parents=True, exist_ok=False)
    samples = []
    combinations = [(1920, 1080, 30, "h264"), (1920, 1080, 30, "hevc-main10-sdr")]
    if full:
        combinations = [
            (w, h, fps, codec)
            for w, h in [(1920, 1080), (3840, 2160)]
            for fps in (24, 30, 60)
            for codec in ("h264", "hevc-main10-sdr")
        ]

    def run(arguments):
        completed = _run_command(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", *arguments], timeout_seconds=300
        )
        if completed.returncode:
            raise RuntimeError(completed.stderr.decode(errors="replace"))

    for width, height, fps, codec in combinations:
        name = f"{codec}-{width}x{height}-{fps}.mp4"
        encoder = ["-c:v", "libx264", "-preset", "ultrafast", "-crf", "20", "-pix_fmt", "yuv420p",
            "-x264-params", "colorprim=bt709:transfer=bt709:colormatrix=bt709"]
        if codec != "h264":
            encoder = [
                "-c:v",
                "libx265",
                "-preset",
                "ultrafast",
                "-crf",
                "24",
                "-pix_fmt",
                "yuv420p10le",
                "-x265-params",
                "pools=2:frame-threads=2:log-level=error:colorprim=bt709:transfer=bt709:colormatrix=bt709",
                "-tag:v",
                "hvc1",
            ]
        run(
            [
                "-f",
                "lavfi",
                "-i",
                f"testsrc2=size={width}x{height}:rate={fps}",
                "-t",
                str(max(4, duration)),
                "-an",
                *encoder,
                "-color_primaries",
                "bt709",
                "-color_trc",
                "bt709",
                "-colorspace",
                "bt709",
                str(output / name),
            ]
        )
        samples.append({"path": name, "category": "synthetic-" + name[:-4], "cache_group": "hot"})
    source = output / "h264-1920x1080-30.mp4"
    for angle in (90, 180, 270):
        name = f"h264-rotation-{angle}.mov"
        run(
            [
                "-display_rotation",
                str(angle),
                "-i",
                str(source),
                "-c",
                "copy",
                str(output / name),
            ]
        )
        if probe_video_rotation(output / name)[0] != (-angle) % 360:
            raise RuntimeError(f"Rotation metadata was not written correctly: {name}")
        samples.append(
            {"path": name, "category": f"synthetic-rotation-{angle}", "cache_group": "hot"}
        )
    for name, edits in (
        ("h264-edited.mp4", {"Exposure": 0.5, "Crop_Rotate90": 1.0, "Crop_W": 0.7, "Crop_H": 0.8}),
        (
            "h264-trim.mp4",
            {"Video_Trim_In_Sec": 0.25, "Video_Trim_Out_Sec": max(4, duration) - 0.25},
        ),
    ):
        shutil.copy2(source, output / name)
        save_adjustments(output / name, edits)
        samples.append({"path": name, "category": "synthetic-" + name[:-4], "cache_group": "hot"})
    manifest = output / "manifest.json"
    manifest.write_text(
        json.dumps(
            {"schema": 1, "synthetic": True, "transfer": "SDR BT.709", "samples": samples}, indent=2
        )
        + "\n"
    )
    return manifest


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output-dir",
        type=Path,
        required=True,
        help="new dedicated directory; existing paths are rejected",
    )
    parser.add_argument(
        "--full", action="store_true", help="1080p/4K x 24/30/60 x H.264/Main10 SDR"
    )
    parser.add_argument("--duration", type=float, default=4)
    args = parser.parse_args(argv)
    print(generate(args.output_dir, full=args.full, duration=args.duration))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
