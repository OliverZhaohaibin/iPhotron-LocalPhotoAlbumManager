# Long-press preview benchmark

This protocol measures the production Gallery gesture, not a second media player.
The supported graphics contract remains Metal on macOS and OpenGL QRhi on
Windows/Linux; D3D11 remains the existing Detail-only experiment.

## Late audio in original MOV/MP4

For source comparisons, run `collect --source-tree .` with the checkout's
Python interpreter in a native desktop session. Compare identical manifests
on the baseline and candidate. Include a late-audio original and its edited,
trimmed copy, an ordinary interleaved MP4 and HEVC. Alternate cold and hot
groups, 30 repetitions each. The cold action evicts the layout decision with
the other header facts. Preserve the same file URL, animation and GPU reveal
milestones. Check `preview_video_source_set` for `late_audio` and `probe_bytes`,
`preview_limited_probe_retry` for fallback, and `visible_content` for trim.
Verify zero retained media at close and no GUI media reads, including 100
successive previews and 100 pre-confirmation cancellations. Use
`IPHOTO_VIDEO_FAST_OPEN=0` for a separate automatic-policy control. Leave
the Windows front-index and threaded experiments disabled during comparisons.
Source observations retain `performance_evidence=false`.

## Windows hover and handoff

Use the same observers on `238ec791` and the candidate. Keep automatic fast
open enabled. Set `IPHOTO_WINDOWS_VIDEO_PRELOAD` to `0` for the control and
`1` for the candidate. Give each sample a distinct category for each
`hover_ms` value (0, 250, 500) and cache state. Alternate the arms and record
at least 30 gestures per cell. Cold clears application metadata, including
indexed facts. Report the Windows filesystem cache separately.

The driver moves the pointer through the real viewport before the press.
Count `video_preload_started`, `preview_video_preload_adopted` and
`preview_video_source_set` separately. The adoption event supplies the
original source and load times. A matching handoff has one open, one adoption
and zero ordinary opens. Check `trigger_to_video_visible` against
`trigger_to_gpu_presented` and use the independent DXGI pass below for
desktop timing. `preview_benchmark_video_cost` measures process CPU and
logical read bytes from before hover through presentation. Confirm that
the slot drains before recording close counters. The summary includes open
counts and process percentiles under `diagnostics.video_open`. Include 100 holds, 100
`cancel` gestures and 100 A/B/A gestures using `switch_paths`. Keep the
existing release gates separate from the
[Windows comparison](../finished/performance/WINDOWS_VIDEO_PRELOAD.md).

## V4 Windows original-source validation

Use `3909ccf3` as the implementation baseline and backport the same benchmark
observer to both arms. Record the observer patch and retain the current V3
milestones. `app_extra_wait` uses the application's reveal event. `extra_wait`
uses a verified desktop timestamp, paired with the animation end for the same
gesture. The `groups` summary keeps each category, cache state and platform
together with its own percentiles. Use a fresh output directory for each arm.

For source diagnostics, run `collect --source-tree` on an interactive Windows
desktop. In an independent desktop batch, specify `--desktop-timestamp-exe` and
give each eligible manifest sample a `desktop_probe` with `region` set to the
physical desktop x, y and width of a horizontal scanline inside the preview.
Omit `video_rgb` on a calibration pass. Check the first distinguishable desktop
frame against the actual video and use its 15 channel values for `video_rgb` on
the matched pass. The helper samples five pixels and uses DXGI `LastPresentTime`.
Coalesced captures, ambiguous pixels and unavailable duplication produce an
explicit diagnostic status. Run with desktop sampling inactive for uninstrumented
latency and resource comparisons. Source and desktop-capture runs retain
`performance_evidence=false`.

`IPHOTO_WINDOWS_PREVIEW_EARLY_SOURCE=0` isolates the serialized source route.
`IPHOTO_WINDOWS_PREVIEW_LIMITED_PROBE=1` opts into the verified AVC experiment.
Use fresh processes and keep all other settings equal. The existing
threaded decoder has its own opt-in and must satisfy its cadence and latency gates.
Confirm packaged results manually with the same manifest and `collect --app`.

## V3 stages and ablations

The V3 implementation report is
[LONG_PRESS_PREVIEW_OPTIMIZATION_V3_REPORT.md](../finished/performance/LONG_PRESS_PREVIEW_OPTIMIZATION_V3_REPORT.md).
Use the same harness on baseline `a9b8b838` and the candidate. A baseline checkout
may receive only instrumentation and benchmark isolation; save the exact patch.
`collect --variant baseline|a|b|c|final` selects private benchmark ablations:
A enables speculative media, B cacheable GL programs/lazy crop overlay, C immediate
thumbnail feedback, and Final all three. Outside a benchmark plan these controls
are ignored and the final implementation is used.

The trace joins production request generations to sample generations at mouse
press, including events before the threshold. It distinguishes metadata, source
set, LoadedMedia, eligible decoded frame, speculative pause, source staging,
upload command recording, actual content submission, platform reveal barrier,
thumbnail paint, animation start/end, video visibility, resume, cancellation and
resource/lease release. GL compile/register/link, imports, runtime completion,
QRhi pipeline creation and draw-recording spans are CPU wall times, not GPU
execution fences. Cacheable registration does not measure deferred compilation:
that work belongs to `link()`. Do not add glFinish to normal measurement.

`decoded_frame` must overlap the trim range. A frame can start before trim-in
and still cover it. Negative trigger-relative decode times represent real
pre-trigger preparation and remain negative. The summary
reports pre-trigger media time and the number decoded before confirmation.
`visible_content` verifies the retained first-visible frame's trim boundary;
invalid trim presentations fail correctness validation. `gui_press` and the
legacy trigger `gui_prepare` are separate measurements; production controller
spans must not be double-counted as another benchmark sample.

Program binary caches are separate from source bytes, driver caches and QRhi
pipeline caches. Benchmark children enable QStandardPaths test mode; a generated
source namespace separates their GL program keys from other test suites.
For cross-process miss/hit diagnostics use one new `--shader-cache-namespace`
for the miss and reuse it for the hit. Record Qt disk-cache diagnostics and
actual extension/binary-format support. A cache-disabled run is not a cache miss.
Qt-standard cache paths are not redirected in production via HOME/XDG overrides.
An unsupported platform reports cache miss/hit as unavailable, not zero-cost hits.

Use separate processes for first-preview diagnostics and retain their sample
counts. Process-cold does not imply OS/driver-cache-cold. Source runs always remain
`performance_evidence=false`. Use at least 30 valid hot samples per category and
keep failed/interrupted batches alongside successful reruns. Run a 100-preview
sequence and 100 pre-threshold cancellations; inspect closed sources, frames,
source-sized textures and foreground leases as well as RSS/threads/handles.

## Isolation and evidence

`tools/long_press_preview_benchmark.py collect` copies only manifest media,
associated `.ipo` files and explicit `extra_paths` into a temporary library. It
isolates bootstrap settings, application settings and shader caches. Source
libraries remain read-only. Choose a new output directory for each run.

A formal performance result requires a packaged build, a native window system,
the intended hardware renderer, identical dependency/build configuration, and
at least 30 completed presentations per media/cache/platform category.
The validator checks `presentation_samples` against the plan recorded in
`runtime.json`. Missing planned groups count as zero, and intentional
cancellation scenarios are excluded. Regenerate older summaries from their
traces to obtain the sample counts. Source runs are useful
native diagnostics but always report `performance_evidence=false`. Every
observed renderer must match the target GPU backend. Raster fallback, CPU
renderers, offscreen and minimal runs are diagnostic only. Keep raw profiles under ignored
`benchmark-output/`; commit only the reviewed technical report.

Baseline and candidate must include the same harness. For `edit-base` at
`8b19bb2b`, copy `src/iPhoto/gui/preview_benchmark_harness.py` and the isolated
settings changes in `bootstrap/bootstrap_settings.py`, `bootstrap/qt_shader_cache.py`
and `settings/manager.py`. In `gui/main.py` copy only the
`IPHOTO_PREVIEW_BENCHMARK_PLAN` branch in `_start_coordinator()`. Run the candidate's
collection tool with `--source-tree` pointing to the instrumented baseline.
The baseline uses the grid hold state and the visible popup, observes the first
GPU submission or raster paint and clears its native-size cache for cold samples.
It has no production request-generation events. Keep rendering, preparation,
foreground admission and lifetime code unchanged. Record the baseline SHA and
exact observability patch. Test in an idle desktop session. Cursor movement is
part of the test. An interrupted run is invalid regardless of earlier successes.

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
  `PreviewWindow.mediaPresented` after the actual reveal, not the earlier
  `mediaFirstFrameReady` content submission. The hold interval also starts at
  reveal. A preview that ends during the hold fails the sample even if it
  already presented a first frame. Windows first waits for current content and
  an additional active-surface composition with its native popup at zero
  opacity, preserving Gallery and transparent corners. Older baselines without
  `mediaPresented` retain their first-frame observation. Submission is not an
  OS compositor scanout fence.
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

### Windows high-bitrate original video

Run the same Windows package configuration on the baseline and candidate,
with at least 30 gestures each for a cold metadata cache and a cache hit.
Use a private manifest pointing to the original sample in an isolated test
library. Collect the local run first, then an already available OneDrive copy
and an online-only fixture. Keep provider download time separate from app
preparation and source-to-frame time.

For `莱茵河畔.mov`, compare P50 confirmation-to-video against 700 ms on
a metadata miss and 500 ms on a hit, and require a P95 improvement in both
groups. Record metadata preparation, Qt media load, eligible decoder frame,
GPU presentation and `source_clear`. Count any `limited_probe_retry` and
`threaded_preview_fallback` events. A cold metadata group evicts both metadata
caches before a gesture.

Set `IPHOTO_WINDOWS_THREADED_PREVIEW=1` in the benchmark process environment
to exercise the threaded NV12 candidate. Confirm that the frame format trace
reports `owned_planes`. Before enabling the candidate by default, require a
median `playback_fps` of at least 24 and a
`playback_gui_event_loop_delay` P95 of at most 25 ms. Both exclude time before
reveal and after release. Verify that every closed snapshot has zero media
sources and sink frames, no retained frame and an idle threaded decoder.

## Windows handoff and transparent-corner regression

Run the production popup against three synthetic solid-color motion sources on
light, dark and colored backdrops. This exercises raw, edited and Live Motion
presentation transactions; use the Gallery manifest for actual Live Photo pairing
and gestures. The probe alternates thumbnail colors, positions and video aspect
ratios to catch retained window pixels before the first repaint. It also samples
desktop pixels during handoff and playback, compares all four cutouts against the
cached shadow composited over the known backdrop, and checks closed
source/sink/frame/texture ownership. Fixed 1x1 placeholder textures are excluded
from source-sized texture accounting.

```powershell
..\.venv\Scripts\python.exe tools/windows_preview_probe.py `
  --output-dir benchmark-output/preview/windows-corners --repetitions 100
..\.venv\Scripts\python.exe tools/windows_preview_probe.py `
  --output-dir benchmark-output/preview/windows-animation --repetitions 30 --check-animation
# Adjust QT_SCALE_FACTOR in fresh processes to obtain dpr=1, 1.25, 1.5, 2.
$env:IPHOTO_RUN_WINDOWS_COMPOSITOR_TESTS = "1"
..\.venv\Scripts\python.exe -m pytest -q tests/test_windows_preview_probe.py
```

Each output directory must be new. Keep the desktop idle and the probe unobscured.
`--check-animation` samples a desktop scanline across the pressed tile, records
the distinct on-screen thumbnail widths, and requires at least two intermediate
widths between the anchor and the final preview. Run the default mode separately
for the stale opening-bitmap check with its deliberately delayed first repaint.
Qt scale overrides are per-process diagnostics; retain actual `dpr` and separately
validate OS display-scale and mixed-monitor behavior. Desktop captures affect
timing, so this probe always reports `performance_evidence=false`. It does not
replace packaged acceptance or the performance harness above.

For hot handoff A/B, use `--compatible-pairs --check-animation --repetitions 60`
in fresh processes. Set `IPHOTO_WINDOWS_PREVIEW_WARM_HANDOFF=0` for the control
and `=1` for the candidate. Each second gesture repeats the same geometry and
profile with different pixels. Check the distinct animation widths, native
input passthrough, two-second expiry, and closed media ownership. The probe
records both the reveal callback and the first matching desktop pixel received
through DXGI Desktop Duplication. The capture receipt includes sampling and
transport time. For the two-refresh-period P95 gate, use `--desktop-timestamp-exe`
with the native helper. It samples a scanline independently of the GUI thread
and reports the DXGI frame's `LastPresentTime` on the same performance-counter
clock as the probe. Animation widths can then be checked without synchronously
grabbing desktop pixels on each Qt tick.
Build it in a Visual Studio Developer PowerShell from the repository root.

```powershell
cl /nologo /std:c++17 /O2 /EHsc /Fobenchmark-output/preview-timestamp.obj `
  /Febenchmark-output/preview-timestamp.exe tools/windows_preview_desktop_timestamp.cpp `
  d3d11.lib dxgi.lib user32.lib
..\.venv\Scripts\python.exe tools/windows_preview_probe.py `
  --output-dir benchmark-output/preview/windows-warm `
  --compatible-pairs --check-animation --repetitions 60 `
  --desktop-timestamp-exe benchmark-output/preview-timestamp.exe
```

For adjusted OpenGL first use, collect a fresh shader namespace with
`IPHOTO_WINDOWS_PREVIEW_SHADER_WARMUP=0` for the cold control, and use a separate
namespace with the helper enabled for prewarming. Include an early press while
the helper is still running. Compare `preview_shader_warmup_end`,
`preview_first_valid_frame_decoded`, `preview_main_program_link_end` and
`preview_gpu_presented`. Enable `qt.opengl.diskcache` logging to verify the
renderer actually loaded a binary. The helper's successful link alone only
records that it compiled or loaded the program.

### Windows worker and warm handoff source validation, 2026-12-11

The source build ran on Windows 11 with Qt 6.10.1 and Intel Iris Xe at 60 Hz.
The ignored results are under `benchmark-output/windows-preview-workers/`.

| Check | Observed result |
| --- | --- |
| DXGI handoff at 250% | Compatible repeats reached the desktop at P95 126.7 ms with reuse disabled (30 repeats) and 22.0 ms with reuse enabled (50 repeats). The warm-window target was 33.3 ms. |
| Animation and window ownership | All 100 candidate gestures at 250% and 10 per Qt scale at 100%, 125%, 150% and 200% met the intermediate-frame gate. Input passthrough, rounded corners, two-second expiry and closed media ownership passed. |
| Adjusted shader | A cold renderer link took 938 ms. A confirmed binary cache hit on the same asset took 3.2 ms. With the helper deliberately delayed, Gallery presented through its standard shader load. |
| Matched Gallery media load | With 24 gestures per arm and a shared shader cache, source-to-first-qualified-frame P95 was 179 ms with reuse disabled and 178 ms with reuse enabled. The medians were 107 and 119 ms. Confirmation-to-video P95 was 363 and 315 ms. |
| Gallery scenarios | 30 GPU presentations with raw and edited video, trim, rotation, Live Photos and rapid A/B/A. Another 100 early-release gestures produced zero presentations. Switching libraries retired a parked tool and released the old source before the new library played. |

Packaged validation and physical mixed-DPI monitor switching remain pending.

### Windows source follow-up, 2026-12-07

Validated against the working-tree fix after `40c21716`, Python 3.12.6 and Qt
6.10.1, with the production OpenGL backend. These are source diagnostics, not
packaged performance evidence. Raw artifacts are ignored under
`benchmark-output/windows-preview-fix/`.

| Check | Observed result |
| --- | --- |
| Desktop pixels, DPR 1 / 1.25 / 2 | 9 final-code previews per scale; raw, edited and Live Motion transactions crossed with all three backgrounds and alternating landscape/portrait/wide geometry; zero stale-media or opaque-corner errors |
| Desktop pixels, DPR 1.5 | 100 continuous final-code previews with the same geometry/background changes; zero errors; first revealed images inspected, including the edited surface's antialiased boundary |
| Negative corner control | Disabling alpha-rounded clipping at runtime produced 84 `opaque_corner` failures across three samples; the pixel checker rejects opaque corners |
| Production Gallery gesture harness | 11 scenarios completed: H.264, Main10 SDR, 90/180/270-degree rotation, edits, trim, cancel, rapid A/B/A and raw/edited paired Live Photos; 10 presentations, 1 intentional cancellation, 0 failures and 0 stale presentations |
| Focused preview/video/init-cover/transaction/startup regressions | 307 passed, 3 visible-compositor cases skipped in the offscreen run; final output in `final-regressions.log` |
| Opt-in desktop regression | `tests/test_windows_preview_probe.py`: 1 passed in a separate real-Windows child process |
| Architecture | `tools/check_architecture.py` passed; `tests/architecture`: 24 passed |
| Syntax and basic lint | Product `src`, both preview tools and Ruff `E9,F` checks passed; `git diff --check` passed |

The 100-preview run kept 20 QWidget objects. Every closed snapshot had no media
source, retained frame, valid sink frame or source-sized texture allocation.
Shadow generations advanced once per changed geometry and never during playback.
Handle counts were 662 / 677 / 674 at samples 1 / 50 / 100, with peak 678. RSS
started at 252.6 MiB, peaked at 358.9 MiB and ended at 352.1 MiB; the last three
20-sample windows peaked at 357.3 / 358.9 / 358.3 MiB. This records the
allocator/driver warm-up high water, not total driver VRAM or proof of arbitrary
duration leak freedom.

Representative commands actually run (with new output directories):

```powershell
..\.venv\Scripts\python.exe tools/windows_preview_probe.py `
  --output-dir benchmark-output/windows-preview-fix/final-stress-100 `
  --repetitions 100 --hold-ms 150
..\.venv\Scripts\python.exe tools/long_press_preview_benchmark.py collect `
  --source-tree . --library benchmark-output/windows-flicker/fixtures `
  --manifest benchmark-output/windows-preview-fix/gallery-manifest.json `
  --commit working-tree-after-40c21716 --repetitions 1 --hold-ms 400 `
  --timeout-seconds 180 --output-dir benchmark-output/windows-preview-fix/gallery-source
..\.venv\Scripts\python.exe tools/check_architecture.py
..\.venv\Scripts\python.exe -m pytest -q -p pytest_mock tests/architecture
..\.venv\Scripts\python.exe -m compileall -q src `
  tools/windows_preview_probe.py tools/long_press_preview_benchmark.py
```

Broader checks were not all green on this runner. PlaybackCoordinator had 10
Windows root-relative fake-path failures; loading the unmodified HEAD preview
modules in memory reproduced the same 10 failures. Offscreen Edit geometry tests
had 8 failures; the two German-width cases also reproduced with HEAD modules.
The separate Edit Done integration group aborted in Qt during transition event
processing, so it has no successful result. Three cache checks failed with a
long benchmark temporary path and passed when rerun with `--basetemp=tmp/pv-cache`.
Recursive compilation of all `tools` also encounters vendored Python 2 scripts;
the scoped product/preview compilation above passed. None of these broader
failures is counted as a passing check.

The Gallery source run recorded `trigger_to_gpu_presented` P50 263.5 ms / P95
1328.5 ms across its 10 mixed-media presentations, zero GUI ffprobe calls and no
full-media byte reads. It is not a controlled cold/hot or packaged performance
comparison and does not establish the timing targets above. Packaged Windows,
macOS/Linux native rendering, real HDR/Dolby Vision, OS display-scale changes and
mixed-monitor acceptance remain `pending_manual_validation`.

### Input and observer ownership

Benchmark wrappers retain Qt targets through weak methods/weak references; do
not install an instance closure which captures that same QObject strongly. Such
cycles kept invalid PySide wrappers alive during rapid native shell disposal.
The input driver synchronizes cursor-warp/window-system events before the actual
press and yields one event-loop turn; it never prepares media before that press.
This benchmark-only synchronization is not a GPU fence, decoder-ready inference,
or production startup/warm-up policy. Keep the actual press and trigger events,
and retain cursor/model/scroll cancellation diagnostics. Existing hover import
preloads, if present, must still be recorded when classifying cold scenarios.
