# Long-press preview benchmark

This protocol measures the production Gallery gesture, not a second media player.
The supported graphics contract remains Metal on macOS and OpenGL QRhi on
Windows/Linux; D3D11 remains the existing Detail-only experiment.

## Isolation and evidence

`tools/long_press_preview_benchmark.py collect` copies only manifest media,
associated `.ipo` files and explicit `extra_paths` into a temporary library. It
isolates bootstrap settings, application settings and shader caches. Source
libraries remain read-only. Choose a new output directory for each run.

A formal performance result requires a packaged build, a native window system,
the intended hardware renderer, identical dependency/build configuration, and
at least 30 samples per media/cache/platform category. Source runs are useful
native diagnostics but always report `performance_evidence=false`. Offscreen
and minimal runs cannot provide GPU evidence. Keep raw profiles under ignored
`benchmark-output/`; commit only the reviewed technical report.

Baseline and candidate must include the same harness. The harness is deliberately
compatible with the previous PreviewController/PreviewWindow: a baseline can
backport only `preview_benchmark_harness.py`, its opt-in `gui/main.py` hook, and
settings/shader-cache isolation. Do not backport rendering, preparation,
foreground admission or lifetime changes. Record the baseline SHA and exact
observability patch. Test in an idle desktop session; cursor movement is part of
the test. An interrupted run is invalid, regardless of earlier successful samples.

## Manifest and commands

Generate reproducible supplemental SDR fixtures in a new directory:

```bash
.venv/bin/python tools/generate_preview_samples.py --output-dir /absolute/new/fixture-directory
# Add --full for 1080p/4K × 24/30/60 × H.264/Main10 SDR.
```

The generator refuses existing output directories and verifies container rotation.
Real HDR/Dolby Vision still require real samples. `--capture-frames` saves actual
GPU viewport images for functional review and invalidates formal performance
evidence. A sample can use `scenario: cancel` or `switch_paths: [B, A]` with
`switch_ms` to exercise cancelled/rapid gestures. The driver waits for the actual
cached visible row before pressing; it does not click unloaded Gallery slots.


Start with `LONG_PRESS_PREVIEW_MANIFEST.example.json`. Paths are relative to the
read-only corpus. The same still/MOV pair must be copied together when testing
Live Photo. Its MOV is normally hidden by pairing, so do not simultaneously
request that MOV as a standalone Gallery row. Inspect codec, transfer function,
actual frame rate and rotation with ffprobe before assigning category names.

```bash
.venv/bin/python tools/long_press_preview_benchmark.py collect \
  --app /absolute/path/to/iPhotron.app \
  --library /absolute/path/to/dedicated/corpus \
  --manifest docs/requirements/LONG_PRESS_PREVIEW_MANIFEST.example.json \
  --commit CANDIDATE_SHA --repetitions 30 --hold-ms 2500 \
  --output-dir benchmark-output/preview/macos-metal/candidate \
  --baseline-summary benchmark-output/preview/macos-metal/baseline/summary.json
```

Windows uses the packaged `.exe`; Linux uses the AppImage with separate XCB and
Wayland sessions. Supply the executable through `--app`. Keep Windows Defender
enabled. `IPHOTO_PREVIEW_BACKEND=raster` explicitly exercises the conservative
compatibility route; it does not change `IPHOTO_RHI_BACKEND` or MainWindow's API.
Complex edits, trim, HDR/unknown transfer and ambiguous rotation do not silently
fall back to raw video: the existing thumbnail remains and a non-modal message
reports unavailability.

For native source diagnostics replace `--app ...` with `--source-tree .` and
invoke the runner using the checkout's `.venv/bin/python`. This never promotes
the output to packaged evidence. Regenerate summaries and comparisons with:

```bash
.venv/bin/python tools/long_press_preview_benchmark.py summarize \
  benchmark-output/preview/events.jsonl --output benchmark-output/preview/summary.json
.venv/bin/python tools/long_press_preview_benchmark.py compare \
  benchmark-output/baseline/summary.json benchmark-output/candidate/summary.json \
  --output benchmark-output/comparison.json
.venv/bin/python tools/long_press_preview_benchmark.py validate \
  benchmark-output/preview/summary.json --runtime benchmark-output/preview/runtime.json \
  --minimum-samples 30 --output benchmark-output/preview/validation.json
```

## Timing, caches and resource interpretation

- The harness uses QTest mouse input and the actual 130 ms timer. It retains
  Qt's button state, including macOS native-leave suppression. `press_to_trigger`
  includes scheduling jitter; all first-frame metrics start at trigger.
- `trigger_to_decoded_frame` measures first valid sink arrival, including Qt
  dispatch; it is not an isolated codec execution duration. `gpu_presented` uses
  identified current-generation content submission, not an opaque-clear signal.
  Submission is not an OS compositor scanout fence.
- Per-sample FPS uses distinct submitted content serials. Paused/retained-frame
  redraws do not count as new frames. Very short clips and VFR require separate
  interpretation; never discard slow samples to improve the percentiles.
- `cache_group=cold` clears the application's versioned probe cache only. It
  does not evict OS disk cache. Hot means repeated metadata/player/surface use,
  with the decoder/source still released on every close. Record controlled OS
  eviction separately before calling any measurement storage-cold.
- GUI `stat`, `resolve`, media `open/read_bytes` and ffprobe are counted during
  trigger handling. QSB resource reads are reported separately as shader reads,
  never disguised as video reads. Preparation runs during the hold interval. The scheduler permits one speculative
  preparation and reserves the second lane for a promoted foreground request.
  Cancelled ffprobe owners are killed/reaped unless a live same-version
  subscriber still requires the result. Waiting cancelled subscribers release
  their worker without waiting for that owner. Probe keys include ctime and
  device/inode identity so same-size replacements preserving mtime invalidate.
- GUI task and 16 ms heartbeat-delay P50/P95/P99, CPU, RSS, thread/fd/handle peaks and frame format/handle
  type are retained. `psutil` is optional diagnostic tooling, not a new app
  dependency; unavailable metrics remain absent. GPU utilization requires
  platform tooling and is explicitly `not_collected` by this runner.
- Closed snapshots report player/surface counts, application-retained frames,
  active sources, sink frames and QRhi media texture bytes. The latter counts
  known plane/RGBA allocations, not total driver VRAM. Fixed shader/LUT/placeholder
  resources may remain; source-sized textures and decoder references must not.
  Backplate paint counts may increase as Qt composites video, but
  `shadow_generations_during_playback` must remain zero without a real style,
  geometry or DPR change. Sink-to-submission coalescing counts do not measure
  decoder-internal drops before QVideoSink.
- Run at least 100 continuous previews, then inspect the first, middle and last
  resource windows. Flat object counts do not prove an RSS plateau; report
  allocator/driver high-water growth and investigate continued growth.

## Required matrix and acceptance

Cover H.264 and HEVC Main10; 1080p/4K; 24/30/60 FPS; real HDR/Dolby Vision under
existing SDR display policy; 0/90/180/270-degree sources; rotate/flip/crop/color/
trim combinations; edited and unedited Live Photos; short/large/corrupt/missing
motion; cold/hot; cancel, rapid A/B/A, double-click Detail, library switch and
shutdown; background scan/thumbnail/recognition competition; GPU failure.
Synthetic 10-bit SDR must not be relabelled HDR or Dolby Vision. Use deterministic
unit tests for stale callbacks/failure injection and native runs for codec,
compositor, appearance, resource recreation and FPS.

Correctness gates: no GUI media probe/full-video read, stale presentation or
per-frame shadow generation; bounded resources; unchanged edit/orientation and
130/150 ms interactions. Targets, not presumed results: GUI preparation P95
<=5 ms; hot first GPU frame <100 ms; cold <250 ms; 24/30 FPS near source cadence.
Always retain failures/cancellations/fallbacks and actual numbers.

Run the architecture, startup, Detail/Edit, video renderer, Gallery demand,
scan and i18n regression groups from `docs/architecture.md`. Changes to demand
admission additionally require the real Gallery scroll benchmark on Windows and
Linux before merge. Native/source/offscreen results do not replace packaged
validation; record every unavailable platform as `pending_manual_validation`.
