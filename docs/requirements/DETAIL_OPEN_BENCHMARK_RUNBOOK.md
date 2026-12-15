# Gallery → Detail benchmark runbook

正式数据必须来自 packaged 构建、本地图形后端和专用测试图库。每个平台、媒体等级及冷/热缓存组合至少采集 30 次；原始输出放在被忽略的 `benchmark-output/`，不得提交。

## 采集

### 源码运行与原始视频对照

在原生桌面使用项目解释器运行源码。临时图库、设置及着色器目录与日常图库隔离。
同一素材在 manifest 中依次放入 `cold` 和 `hot`，category 包含 `video` 和对应的缓存组。
冷组在每次采样前清除应用内视频探测、布局缓存和常规打开策略提示，让播放器重新等待策略判定。
热组可复用元数据和常规打开策略提示。两组都重新打开原文件，并保留快速探测失败记录。
设置 `scenario: gallery-open` 可在每次呈现后通过 Detail 返回图库，再发起下一次点击。
默认的 `open` 场景连续切换，计时包含上一个视频的播放器释放开销。
可在 manifest 顶层指定 `"mute_output": true`，此时只静音输出设备，音轨依然参与解码。

```bash
.venv/bin/python tools/run_detail_packaged_benchmark.py --source-tree . \
  --library /absolute/test/corpus --manifest /absolute/test/manifest.json \
  --output-dir benchmark-output/detail/source-candidate --repetitions 30 \
  --baseline-summary benchmark-output/detail/source-baseline/summary.json
```

使用 `video_open_policy`、`video_preparation_ready`、`video_source_set`、
`media_loaded`、`first_valid_frame_decoded`、`video_first_frame_staged` 和
`video_first_frame_presented` 区分策略判定、探测、解码和首次提交。
默认探测与快速打开都应在每次加载的首个有效帧通过筛选后记录一次
`first_valid_frame_decoded`。确认两组均有 `loaded_to_decoded` 和 `decoded_to_presented` 样本。
检查帧的起止时间与剪辑区间是否重叠，要求 `invalid_video_starts` 为零，并统计 `video_fast_open_retry`。
对照组可通过 `IPHOTO_VIDEO_FAST_OPEN=0` 关闭自动加速。
源码运行保留 `packaged=false`，完成数、绝对门槛和相对改善分开报告。
即使所有交互完成，未达到延迟门槛时工具也会返回 2。

### Windows 图库点击与播放器接管

保留原来的 `open` 和 `gallery-open` 作为 `open_row()` 对照。要测量按下准备、松开取消和
Playback 接管，在两组使用相同的采集器和 `gallery-click` 样本。只切换
`IPHOTO_WINDOWS_VIDEO_PRELOAD`，对照组设为 `0`，候选组设为 `1`。保持快速探测开启。

```json
{"path":"late.mov","category":"video-heavy-500-hot","scenario":"gallery-click",
 "cache_group":"hot","hover_ms":500,"press_ms":65}
```

采集器移动光标并向实际 Gallery viewport 发送 Qt 按下和释放事件。无停留时先留出
20 ms 排空光标移动事件。分别采集 0、250、500 ms 停留与 cold、hot 组合，每组至少 30 次。
`release_to_presented` 包含取消预览的开销，`release_to_click` 隔离松开至路由的耗时。
`click_to_video_first_frame` 继续用于仓库原有门槛。`video_preload_adopted` 带有真实
源打开时间及已收到的加载完成时间，提前打开时 `click_to_source` 可为负值。
`benchmark_video_cost` 记录悬停前至呈现的进程 CPU 时间和 Windows 逻辑读取量。
汇总中的 `diagnostics.video_open` 列出实际打开和接管事件次数、CPU 毫秒数与读取字节数的分位数。
预览和 Detail 的 generation 分开统计，检查短按的重复打开时应同时查看两类源事件。

桌面采集使用单独的 `--desktop-timestamp-exe` 运行。按
[长按协议](LONG_PRESS_PREVIEW_BENCHMARK_RUNBOOK.md) 在 Detail 视频内部另行校准
`desktop_probe`，校准时省略 `video_rgb`。采集器在 GPU 提交后保留窗口 250 ms。
只有验证通过的 DXGI 时间戳进入 `release_to_desktop_video_visible`。保存失败的状态和批次。

### 自动 packaged harness（Phase 5）

先复制示例 manifest，并为每个平台补齐专用 JPEG/PNG/HEIC/RAW、MP4/MOV/MKV、H.264/H.265、4K/HDR
样本。manifest 只保存相对路径与非隐私 category；驱动会把列出的媒体和同名 `.ipo` 复制到临时图库，退出后
删除临时副本，不修改源测试图库。

```bash
.venv/bin/python tools/run_detail_packaged_benchmark.py \
  --app dist/main.app \
  --library tools/testbase \
  --manifest docs/requirements/DETAIL_BENCHMARK_MANIFEST.example.json \
  --output-dir benchmark-output/macos-metal/candidate/cold \
  --baseline-summary benchmark-output/macos-metal/baseline/cold/summary.json \
  --commit <candidate-commit> \
  --build-label candidate \
  --repetitions 30
```

packaged 应用通过私有 `IPHOTO_DETAIL_BENCHMARK_PLAN` 启动 harness，并沿真实
`GalleryViewModel.open_row()` 路径发出事务。`runtime.json` 必须显示目标 QRhi backend；`offscreen`、`minimal`、
software/null renderer 会让本次运行直接无效。退出码非 0 或 `validation.json passed=false` 均不得进入正式汇总。
传入 `--baseline-summary` 时还会生成 `comparison.json` 与 `comparison_validation.json`；后者逐 category 强制
P50 改善至少 40%、P95 改善至少 25%。

manifest 的 `cache_group` 支持 `cold`、`disk`、`memory`、`gpu`、`preserve`；`scenario` 支持 `open`、
`sidecar-only`、`fullscreen`、`lod`、`memory-pressure`、`edit-cancel`、`edit-done`、`rapid-switch`。快速切换使用
`switch_paths` 描述 B→A，所有附加媒体同样只复制到临时图库。cold 会在每次样本前清除临时图库的 Detail
surface 与 GPU residency；sidecar/edit-done 也只修改临时副本。
`runtime.json` 记录 app/version、显式 `--commit`、baseline/candidate 标签、OS/Qt、实际 graphics backend 及
去路径化样本 category/suffix；`summary.json` 记录 backend 与 fallback 分布。

baseline 必须在只加入同一 benchmark instrumentation、尚未实施 Phase 5 render/backend 清理的提交构建；candidate
使用最终代码。两者必须使用相同机器、packaged 配置、manifest、重复次数和缓存场景。

启动应用前指定结构化输出文件：

```bash
IPHOTO_DETAIL_PROFILE=1 \
IPHOTO_DETAIL_PROFILE_PATH=benchmark-output/macos-metal/candidate/hot/events.jsonl \
<packaged-app-command>
```

依次点击固定媒体矩阵。冷 Detail cache 组每次重启应用；系统冷缓存只能在平台允许且不会影响其他用户任务时单独执行。日志不包含绝对媒体路径，只含媒体类型、后缀、generation 与时间。

Phase 2 still 采样必须同时保留以下事件，并按 `asset_id + generation` 关联：

- `level_selected`：检查 `suffix`、`decode_level`、物理 viewport、请求原因；`full` 必须有可解释的
  极端 crop、未知旧库尺寸或 texture-limit 原因。
- `backend_selected`：记录格式实际使用 `qt`、`imageio`、`wic` 或 `rawpy` 以及 worker 解码耗时，
  不得从扩展名推断 backend。macOS 非 RAW 样本应记录 `imageio`，不得错误归类为 `qt`；Windows JPEG 路由变更必须在同一台机器、同一批样本上与变更前基线比较；
  `jpeg-cold` 和 `jpeg-hot-gpu` 的 `click_to_image` P50/P95 均不得回退，并继续满足 150/80ms 绝对门槛。
- `decode_fallback`：统计 `imageio_to_qt`、`wic_to_qt`、`pillow`、`qt_full_scale`、`half`、`full`、`full_level`；没有 fallback
  的样本也要计入分母。
- `surface_ready`：核对最终 detached surface 的宽高与 decode level。
- Windows/OpenGL 冷首开同时保留 `gl_runtime_preloaded`、
  `image_surface_init_requested`、`qrhi_initialize_started/finished` 与
  `presentation_suppressed/resumed`、`post_submit_scheduled/armed`。模块预热
  只能由 startup terminal 之后的 hover/click 触发；不得出现在无用户交互的
  startup profile 中。suppressed 区间不得产生旧 generation 的
  `gpu_upload`、`presented` 或 media submission。
- video transition 必须在 active surface 确定后记录
  `video_surface_blank_requested`；对应的 `presentation_resumed` 只能出现在
  current-generation frame 的 GPU upload 和 draw 均成功之后。GPU upload
  失败必须记录 `video_gpu_upload_retry`、保留 retryable frame 并只提交 opaque
  clear。frame rotation/staging/install 失败时 suppression 必须保持有效。异步 preparation 切换 native/adjusted
  renderer 时必须再记录 `reason=surface_switch`、当前 media generation 和最终
  surface；正常非 transition 切换不得产生该事件。
- `presented`：仍是 click-to-present 的终点；stale generation 不得产生该事件。
- 正常 Windows reveal 记录 `surface_revealed(reason=composition)`；缺少额外
  composition 时允许在匹配内容已提交后记录
  `post_submit_deadline`、`surface_revealed(reason=deadline)`。过期 epoch、
  generation、source 或 surface 只能产生 `post_submit_discarded`，不得 reveal。
  快速切换主动取消 scheduled/armed barrier 时也必须记录 discard 的旧 epoch、
  `state=scheduled|armed` 与取消 reason，不能只依赖 deadline 路径记录。
- RAW 冷解码同时保留 `raw_probe`、`raw_candidate_selected`、`raw_thumb_decode`、
  `raw_postprocess`、`raw_surface_convert` 和 `color_stats`。未知几何必须先由 `raw_probe` 修复后再产生
  `level_selected`；每个 cache miss 只能选择 embedded、half、full 之一，不得在同一请求中连续执行
  half 和 full。事件只记录阶段耗时、候选和尺寸，不记录媒体路径。
- RAW 样本应覆盖竖拍、180° 和镜像方向，以及带方向标签的内嵌 JPEG、无方向标签的 JPEG 和内嵌位图。方向有歧义时检查去马赛克候选。首次预览、放大后的全图和重开的缓存图应保持同一方向。解码契约 5 会按需重建旧契约的磁盘表面。

开发机可用仓库 NEF 运行非门禁分段微基准；结果只用于定位 codec 阶段，不能替代 packaged SLO：

```bash
.venv/bin/python tools/benchmark_raw_detail_decode.py \
  tools/testbase/15/DSC_0291.NEF
```

Phase 3 追加四组互斥采样，每组、每格式、每平台至少 30 次：

- cold decode：清空 Detail surface/GPU cache 后打开，必须出现 `surface_cache_miss` 和
  `backend_selected`。
- hot disk/mapped surface：保留 `<library>/.iPhoto/cache/detail-surfaces/v3` 及其 `index.sqlite3`，重启或清空内存层；
  必须出现 tier=`disk`/`memory` 的 `surface_cache_hit`。
- hot GPU：不离开当前图库并重访 current/previous/next；必须出现 `gpu_cache_hit`，同 key 不得新增
  `gpu_upload`。
- sidecar-only：只修改 `.ipo` 后重访；source revision 不变时 `backend_selected` 增量为 0，已有 GPU
  texture 的 `gpu_upload` 增量也为 0。

同时保留 `surface_cache_write/corrupt`、`gpu_cache_miss/upload/evict`、
`lod_upgrade_requested/presented` 和 `context_rebuild`。主动 zoom 用独立 generation 统计；LOD 替换前的旧层
继续显示，但只有新纹理实际 draw 后才能记录 `lod_upgrade_presented`。`tools/detail_benchmark.py` schema 2
兼容旧 `image_presented` 与生产 `presented`，并输出 cache tier、decode、GPU upload/hit 计数。

Phase 4 增加共享 render session 采样。每张静态照片在已完成首次 Detail 呈现后，分别执行至少 30 次：

- Detail → Edit → Detail Cancel：应出现 `render_session_acquired`、`edit_state_updated`、
  `render_session_released(committed=false)`；区间内 `decode_started/backend_selected/gpu_upload` 增量均为 0。
- Detail → Edit → Detail Done：写入 sidecar 后应出现 `render_session_released(committed=true)`，不得通过
  `MediaRestoreRequest` 重放静态 Detail；同 source texture key 保持不变。
- 编辑期间触发 Gallery 刷新，或让静态预览失效后点击 Done。核对草稿写入进入 Edit 时绑定的媒体，
  并且旧 session 的调整、比较和裁剪值不会应用到接管 viewport 的其他媒体。
- 视频 Done 返回 Detail 时保留本次 Edit 获得的时长。测试在恢复过程中同时刷新 Gallery
  的索引元数据，核对裁剪区间和调整结果都按同一视频的恢复时长解析。覆盖有明确出点与
  出点使用视频结尾两种情况。
- 分别在普通、窄窗口、最大化窗口中反复执行照片和视频的 Edit → Done，覆盖 Filmstrip
  开关、Edit 内手动调整窗口尺寸及退出 Edit 全屏。窗口几何应保留用户最后选择的大小和位置，
  splitter 恢复进入 Edit 前的分栏尺寸并适应当前可用宽度。确认 Edit 与 Detail 标题栏只占一行，
  Filmstrip 在退出动画结束后恢复。缩短窗口后，Crop 可在未聚焦的透视滑块上滚动，
  滑块聚焦后滚轮才调整其值。
- Edit fullscreen enter/exit：只允许 viewport/LOD 事件；不得出现同步 source load、CPU preview session 或
  以 `Path` 为 key 的新 GPU upload。
- Windows 裁剪＋拉直全屏检查：使用采集器 `-Scenario Fullscreen`（固定 OpenGL），保留
  `fullscreen_environment/fullscreen_trace`。同图不同 LOD 的 cover 应仅受比例/拉直角度影响；
  进入和退出全屏均适配裁剪结果，LOD 替换不得改变手动视角。诊断事件使用 generation 0，
  不计作新的媒体事务或 SLO 完成；用既有 GPU/LOD 事件关联内容代次。
  该模式的限量 GL 查询有额外开销，不与未开启诊断的性能基线混用。实机操作和独立合成图
  像素探针见 `docs/WINDOWS_SCAN_PLAYBACK_DIAGNOSTICS.md`。
  后续 `--fullscreen-border`/`-FullscreenBorder` 是默认关闭的 Windows OpenGL 合成候选：
  `fullscreen_composition_border(applied=true)` 只证明既有 HWND 的样式位已生效，
  不代表真实屏幕已正确呈现。`fullscreen_gl_context` 记录上下文配置，不计作媒体事务。
  已验证 border 对目标机器无效。Windows OpenGL 普通启动默认使用窗口式全屏；
  `fullscreen_strategy_selected` 记录所选策略，不计作媒体事务。`-NativeFullscreen` 为旧路径对照。
  `--fullscreen-overscan`/`-FullscreenOverscan` 显式选择同一窗口的窗口式全屏；`fullscreen_composition_overscan(applied=true)` 及
  `fullscreen=true, qt_fullscreen=false` 证明配置生效，仍需实机像素/肉眼验收。
  同一目标三次失败后只允许一次 `fullscreen_native_fallback`，成功时记录
  `fullscreen_native_fallback_verified`；再次失败记录
  `fullscreen_session_ended(reason=native_fallback_failed)` 并恢复窗口和控件。
  这些 generation 0 事件不计入媒体事务。像素探针必须使用 schema 2 的
  `desktop_region` 采样；旧的透明 HWND 截图及其通过/失败计数不能作为验收证据。
- Edit crop/rotate/perspective/zoom：若需要更高 LOD，应记录 `lod_upgrade_requested/presented`，旧层保持显示，
  stale/failed upgrade 不得替换 current texture。

同时保留 `render_session_created/acquired/released`、`edit_state_updated` 和 `surface_owner_*` 诊断事件。ColorStats 从 surface cache v3 header
复用；同 source revision 跨 LOD 的统计计算次数必须为 1。packaged 日志只能证明实际运行结果，不能以
session 单测或 shader compile 代替三平台数据。
Edit 转场和 Done 的离屏回归命令见
[Detail 与 Edit 测试](../architecture.md#detail-rendering-decoders-caches-and-edit)。

JPEG、PNG、HEIC、RAW 每种格式、每个平台至少采集 30 次。汇总表至少包含样本数、level 分布、backend
分布、fallback 次数/比例、surface 尺寸和 click-to-present P50/P95。插件或系统能力不同导致的 backend
差异必须原样记录，不能用 source/offscreen 单测结果代替 packaged 数据。

## 汇总与对比

```bash
.venv/bin/python tools/detail_benchmark.py summarize \
  benchmark-output/macos-metal/candidate/hot/events.jsonl \
  --output benchmark-output/macos-metal/candidate/hot/summary.json

.venv/bin/python tools/detail_benchmark.py compare \
  --baseline benchmark-output/macos-metal/baseline/hot/summary.json \
  --candidate benchmark-output/macos-metal/candidate/hot/summary.json \
  --output benchmark-output/macos-metal/comparison-hot.json

.venv/bin/python tools/detail_benchmark.py validate \
  benchmark-output/macos-metal/candidate/hot/summary.json \
  --minimum-samples 30 \
  --output benchmark-output/macos-metal/candidate/hot/validation.json
```

正式检查 `click_to_image`、`click_to_video_first_frame` 与合并的 `click_to_final_media`。P95 使用 nearest-rank。取消事务单独计数，不混入完成延迟；快速切换场景必须同时检查旧 generation 未产生最终呈现事件。

## 平台矩阵

- macOS Metal；macOS OpenGL 诊断模式。两者的非 RAW packaged 样本都必须确认
  `imageio` 选择；原生解码失败时必须记录 `imageio_to_qt`。
- Windows OpenGL QRhi。
- Linux OpenGL QRhi。
- JPEG/PNG/HEIC/RAW，MP4/MOV/MKV，H.264/H.265，4K/HDR、旋转、trim、adjusted video 与 Live Photo。

source/offscreen 数据只作回归趋势，不作为正式性能证据。门槛采用实施计划中的普通/重型媒体绝对 P95，并要求 P50 至少改善 40%、P95 至少改善 25%。

任何失败组必须保留原 events/summary/validation，按 queue、surface cache、decode、GPU upload、draw 定位；修正后
先重跑失败组，再完整重跑该平台矩阵。不得用删除失败样本、合并取消事务或降低重复次数的方式通过门槛。

## Source surface-cache CI microbenchmark

`tools/detail_surface_cache_benchmark.py` compares the fixed v2 baseline with
the candidate at 16, 64 and 180 MiB. `pair-fresh` collects at least 40 pairs,
alternating baseline/candidate order. Each process measures its first hit and
then a second hit through the same initialized store. Both fresh and warm P95
gates therefore use paired observations over the same sampling interval, rather
than comparing two separate bursts of warm reads on a shared runner.

Results retain every paired sample and the original sequential warm measurement
under `unpaired_warm`; checksum checks include both warm series. Memory budgets,
nearest-rank P95, and the existing latency limits remain unchanged. A failed
comparison writes its JSON and prints the failing metric, actual value and limit
to the job log. Keep the uploaded `metrics/*.json` when investigating a failure;
this source microbenchmark does not establish packaged rendering performance.
