# 启动链路人工实机验收包

更新日期：2026-12-03

> 当前启动合同以 [`docs/architecture.md`](../architecture.md) 为准。Windows、
> macOS、Linux 均必须在 top-level `show()` 前完成隐藏 Detail shell 和三个
> QRhi surface 的最终 native parenting；首帧之后只完成非 native Detail chrome
> 与 multimedia runtime，不允许创建或 reparent QRhi surface。

> 2026-07-22：用户报告已完成多平台人工 smoke，未发现明显 bug。由于未附
> artifact、build fingerprint 和逐项报告，该记录为
> `user_reported_multi_platform_smoke_pass`，下列正式矩阵状态保持不变。

> 2026-11-18：补充图库准备、迁移和凭据失效的通用验收场景；本次仅核对
> 文档及源码测试，没有新增实包验收证据，以下平台状态不变。

## 通用要求

每个平台使用独立、可丢弃的图库和 settings。每个 generation 必须恰好一个 terminal：`startup.completed`、`startup.degraded`、`startup.failed`、`startup.cancelled`。报告不得包含真实用户路径；原始日志先脱敏再共享。

通用通过阈值：

- `show -> interactive/degraded <= 2000 ms`
- 每个命名 GUI job 与 interactive 后最大 GUI stall `<= 100 ms`
- 不可用存储约 3 秒进入可重试状态
- 无遗留 helper、thread、timer、watcher、input guard 或信号连接
- Gallery/首缩略图 P50 相对固定 baseline 改善至少 30%，P95 不退化
- 三个 QRhi surface 在 `show()` 前已有最终 native parent；`show()` 后没有
  surface creation、reparent、parentless warm-up 或平台特例 hide/show
- pre-show native hierarchy 失败时本进程明确失败退出，不宣称通过 startup
  generation retry 重建 native hierarchy

每个平台还需用隔离图库覆盖
[图库准备与恢复契约](../architecture.md#library-preparation-and-schema-recovery)：

- 延迟首次绘制超过 1.8 秒，确认日志记录 `startup.first_paint_watchdog` 并请求 Qt 更新。
  在下一次超时前恢复绘制，`first_paint` 应先于 `interactive`、Detail 多媒体初始化和图库探测。
  如窗口在第二个 1.8 秒内仍未绘制，应记录 `first_paint_timeout` 并退出，且不运行后续任务。
- 启动探测图库 A 时手动选择图库 B，分别让 A 返回成功、失败以及在提交前切库。
  确认 B 和用户选择的相册保持可用，启动代次正常结束。
- 手动打开需要迁移的旧图库，同时操作当前图库并连续选择两个目标。确认迁移期间窗口可响应，
  最后一次有效选择才切换图库。目标不可用或验证失败时应保留当前图库。
- 在区分大小写的卷上，用已有 `.iphoto/global_index.db` 和收藏的旧图库启动，
  确认继续使用同一索引目录。若最近一次全库扫描中断，确认恢复浏览后重新排队扫描。
- 当前 schema 重开不重复全表修复；旧 schema 的版本升级保留有效 SQLite
  在线备份及迁移状态，覆盖已提交 WAL 数据和升级中关窗后的恢复。
- 兼容的完整无版本 schema 走事务内接纳路径；未知 schema 不得套用该快路径。
- 较新 schema 明确拒绝打开，不降级或重建；数据库与备份同时损坏时保留证据。
- 准备完成后替换或修改数据库（包括 WAL 中 schema 变化）、切库、取消或重试，
  旧结果不得绑定；validated credential 不能重复消费。
- helper 普通超时、迁移超时与关闭终止后，主窗口保持正确终态，不遗留进程或
  重新启动已取消的工作。记录实际 revision、artifact 和通过/失败结果。
- 在图库或媒体错误回调已入队时关闭窗口。确认关窗时和关窗后均无错误弹窗，
  且已关闭的图库不会被刷新。
- 在空固定入口校验、封面恢复或识别投影恢复进行时关闭窗口或切换图库（含同路径重开）。
  确认旧结果不弹确认框、不解除固定、不刷新旧卡片；大图库的首次恢复资料回填及投影
  重建只在后台读取任务中执行，不阻塞 GUI 绑定或绕过识别 quiet gate。
- 关闭详情人名显示后重启，直接打开空固定人物、宠物或群组入口并选择保留，不访问
  People 或 Info 面板。媒体返回后当前画廊应自动刷新；切库、同路径重开及关窗后不应
  遗留旧会话的可用性监听或应用已排队的刷新。

## Long-press preview lifecycle

- First long press after startup does not construct a second Detail player or
  reparent any existing QRhi surface. The independent popup owns final native
  parents before its own show. A valid press may complete multimedia and prime
  a muted frame while the popup remains hidden; it must not initialize a cold
  GPU renderer, acquire focus or hold a foreground lease on every short click.
- Alternate raw/edited previews, release then immediately press another asset,
  double-click into Detail, remove the pressed asset, switch libraries and close
  during preparation.
  Reject all old callbacks and release the preview activity lease/source/sink.
- Click a video while its speculative player is still loading. Check that
  Detail routes before the cancelled loader finishes, that its late signals
  cannot start playback, and that mutation or shutdown drains the old handle.
- Verify thumbnail feedback begins at confirmation before media readiness, and
  hands off only once after animation and current-content presentation. On macOS
  the same native host carries both phases, including late metadata and raster
  failure. Verify macOS shows a single popup per gesture; changing an already
  activated profile creates a fresh owned popup shell. Unexposed speculation may
  rebind before its first native rendering activation. No old close timer may hide the next request.
- On Windows, the GPU popup must remain fully transparent until current content and
  an additional active-surface composition have been submitted. Rapid A/B/A,
  close during the pending reveal, and resource recovery must not expose old
  content. The existing alpha/rounded clipping and GPU stacking flags remain.
- With the Windows OpenGL warm handoff enabled, repeat the same aspect/profile
  within two seconds. Check that the zero-opacity tool passes native input and
  owns no media while parked. Change size, DPR or profile, switch libraries,
  and cancel a press with a retained frame. Verify the popup retires in each case
  and also expires naturally while idle. Shader cache warming begins after Gallery
  readiness and a quiet period. Check first use while the helper is still running
  and confirm a normal handoff when the shader cache is unavailable.
- On Windows, hold the left button over the same tile through the thumbnail
  animation and video playback. Release to verify the close delay, then repeat
  and drag to another tile to verify cancellation.
- Exercise the Windows limited probe with a verified AVC MOV and force an
  initial probe failure. The default probe should retry once during the same
  hold. Release during either attempt and verify that no later frame appears.
  Run the threaded candidate with its benchmark switch on a 4K NV12 source.
  Repeat A/B/A and switch libraries while the decoder is retiring. Verify that
  the old source clears before the next load, incompatible frames fall back
  to the original-source player, and the window keeps the release delay.
- At high Windows display scales, verify visible intermediate sizes between the
  pressed tile and the final preview, including on the first cold GPU preview.
  Late metadata can prime the decoder while the thumbnail animates. Check that
  it maintains the thumbnail's motion and that video starts after the animation.
- Hold partially visible media tiles at both vertical edges of the Gallery.
  The viewport stays in place during the hold. Scrolling the Gallery with the
  wheel or scrollbar cancels the preview.
- Alternate distinct landscape and portrait videos at different Gallery positions
  on Windows. The thumbnail animation starts at the pressed tile. Reject any
  opening frame that shows the previous thumbnail or its position and size.
- Check all four corners on light, dark and colored backgrounds at 100%, 125%,
  150% and 200% scale, for raw/edited video and Live Photo. Include pending,
  first reveal, playback, resize and raster fallback. Reject opaque corner
  blocks, square borders and per-frame shadow generation. Desktop capture must
  show the background through the rounded cutouts, with only the expected shadow.
- Use the long-press benchmark runbook for 100-cycle resources and codec/FPS
  checks. Windows/Linux compositor and packaged checks remain required.

## macOS Apple Silicon / Intel

Metal 与 OpenGL 分开采集：

```bash
.venv/bin/python tools/startup_benchmark.py collect \
  --revision CURRENT_SHA --scenario local-ssd-indexed \
  --library /absolute/dedicated/library --confirm-dedicated-library \
  --build-manifest /absolute/path/to/build-manifest.json \
  --runtime packaged --qt-backend cocoa --graphics-backend metal \
  --cache-state hot --samples 30 \
  --output-dir benchmark-output/macos-ARCH/candidate/metal/hot \
  -- /absolute/iPhotron.app/Contents/MacOS/iPhotron
```

把 `metal` 替换为 `opengl` 采集兼容路径。验证统一 pre-show final-parent
hierarchy、首帧后的 Detail chrome/multimedia 完成、库不可用、SQLite
lock/corrupt、probe 超时、重试、启动中关窗、切库和首次地图安装。Apple
Silicon 本轮由工程任务执行；Intel 保持 `pending_manual_validation`。

## Windows

保持 Defender 开启，使用 Nuitka `.exe` 执行同一 `collect` 协议。至少覆盖：

- 本地 SSD indexed hot 30 次
- 断开的移动盘和盘符复用
- 延迟/离线 UNC 或 SMB
- SQLite lock/corrupt 与 helper timeout
- 用已有大图库验证索引升级。普通探测使用 3 秒时限，helper 进入迁移或恢复后使用独立的
  30 分钟时限。验证迁移期间关窗仍会终止 helper，重新打开后可完成恢复。
- 启动中关闭、连续重试、切库
- 单顶层窗口、统一 pre-show final-parent QRhi hierarchy，且结束后无
  probe/helper 子进程
- 可选 `IPHOTO_WINDOWS_FULLSCREEN_BORDER=1` 合成候选：仅进入 OpenGL 全屏后修改既有
  HWND 样式，不得提前创建或重建 native surface；验证退出/最小化/恢复及 Edit 全屏。
  该选项默认关闭，日志中样式位已生效不能代替真实屏幕无黑屏验收。
- Windows OpenGL 默认使用窗口式全屏，`IPHOTO_WINDOWS_FULLSCREEN_OVERSCAN=0` 可回退对照；保留原生
  句柄和 QRhi 层级，Qt 原生 fullscreen 为 false，但应用 fullscreen 为 true；验证
  任务栏遮挡、Alt-Tab、双击/Esc、最大化状态恢复、跨屏 DPI 与退出后的窗口几何。
  需同时验证 PyCharm Run、普通终端和打包启动；不能只用带诊断参数的启动代替普通入口验收。
- Overscan 几何拒绝三次后仅回退一次原生全屏；原生进入也失败时恢复原窗口/控件。
  验证无 Resize 事件、旧回调、最小化恢复，以及 Edit → 系统最大化 → 再次全屏。
  系统退出时不得调用 showNormal 覆盖系统刚设置的最大化状态。像素验收采用桌面区域
  采样，覆盖负坐标副屏、100%/150%/250% DPI、部分跨屏及透明顶层窗口。

收集 Windows 版本、CPU/架构、Qt backend、构建参数、Defender 状态、盘类型和事件阈值。当前状态：`pending_manual_validation`。

## Linux

交付物使用 AppImage，分别在 XCB、原生 Wayland、Wayland 无 XWayland 环境执行。至少覆盖：

- 本地 SSD indexed hot 30 次
- AppImage 冷/热启动（只有受控 OS cache eviction 才算正式 cold）
- 网络 mount、卸载/不可用 mount
- helper timeout、关窗、重试、切库
- XCB 与 Wayland 均使用统一 pre-show final-parent QRhi hierarchy
- Wayland 无 XWayland 时主程序可用、地图明确降级
- XCB/GLX 地图 helper 崩溃不结束主进程

记录发行版、kernel、桌面环境、Wayland/XCB、GPU/driver、AppImage runtime。当前状态：`pending_manual_validation`。

## Pets 审查修复人工矩阵

下列项目只保留当前主机和自动化无法证明的 packaged 权限、网络故障、真实升级
数据与交互体验。所有未附证据项一律为 `pending_manual_validation`。

| 场景 | 必测平台/输入 | 通过条件 | 状态 |
| --- | --- | --- | --- |
| 只读安装目录与首次模型落盘 | macOS Apple Silicon、macOS Intel、Windows `Program Files`、Linux AppImage | bundled root 保持只读；Pets 查找顺序为 override、用户 cache、bundled；缺失 YOLOX 只写用户 cache；DINOv2 使用预置且校验通过的 artifact；首次识别成功 | `pending_manual_validation` |
| 模型获取与自愈 | YOLOX 在线下载、DINOv2 预置/override、离线 bundled fallback、损坏 cache、代理失败、证书失败 | YOLOX 在线文件 hash/size/shape 正确；DINOv2 不尝试无 URL 下载；离线可用 bundled；损坏 cache 可重取或回退；代理/证书失败给出可操作提示且不污染 cache | `pending_manual_validation` |
| DINOv2 production artifact provenance | user cache/override 与 offline bundled artifact | production 仅执行 ONNX Runtime；`dinov2_vits14.onnx` 在加载前通过 manifest 中的 exact SHA-256、byte size 和 shape 校验；v2 null URL 不触发下载，离线 ZIP 可用；记录 artifact/build manifest SHA；损坏文件不能进入 runtime | `pending_manual_validation` |
| 桌面识别激活 gate | 普通启动、metadata scan、已有 pending/retry、打开 People 并完成首个 viewport | 前三种情况均不启动模型 worker；只有 People 已显示且首 viewport ready 后经过 350 ms quiet delay 才激活；已激活 worker 可消费后续 committed rows | `pending_manual_validation` |
| 真实旧图库升级 | 含 name、cover、hidden、rejection、pet merge、跨类型 merge 的脱敏副本 | interactive 不被 backfill 阻塞；后台清空 pending/retry；durable state 不丢；失败资产明确显示 stale/source generation | `pending_manual_validation` |
| 真实照片识别 | 多宠照片、小目标 tile、People overlap、抱宠照片、墙面人像、大狗+远处小猫、重叠 cat/dog | 类别、bbox、去重和 overlap 层级符合契约；明显更大且占图低于阈值的 pet body 包含小人脸时保留，mural-shaped 冲突仍抑制；旧 source annotation 与 canonical identity 显示一致 | `pending_manual_validation` |
| Windows Live Photo 静态图方向 | Windows packaged，优先复测 `IMG_3684.HEIC` 的脱敏副本，并覆盖 iPhone Orientation 5/6/7/8 的 HEIC+MOV/JPEG+MOV | 静态图与动态视频视觉方向一致；静态图无二次 EXIF 旋转；JPEG 等 WIC 未预转正格式仍正确应用 EXIF；首次展示、Live Motion 返回静帧和连续切换均通过 | `user_verified_original_sample_pass / formal_artifact_evidence_pending` |
| 取消、切库与恢复 | 扫描中快速取消、连续切库、journal 各提交点进程 kill/restart | GUI 不阻塞；旧 worker 不写新库或发迟到事件；重启最终 `finalized`；无 redirect/detection/rejection/cover/group-cache split-brain | `pending_manual_validation` |
| Durable Restore 写入准入 | 删除隔离副本的 runtime cache；恢复前立即触发识别提交、身份编辑和跨 People/Pets 操作 | 完整投影与其 journal 收尾前拒绝/延后写入；历史身份可读；不在 GUI 线程同步回放；后台完成后可编辑；Pin、cover、order 不变 | `pending_manual_validation` |
| Durable Restore 状态证据 | 历史检测后 Retry/Failed；Pending 手动人脸；成功空结果；detector/generation 升级后移走并恢复媒体 | 仅有可信且匹配 detector target 的自动完成证据复用 Done；Retry、手动标注和退役记录不绕过 gate；模型缺失时仍可展示合法历史身份 | `pending_manual_validation` |
| Durable Restore 中断 | 回放中关闭、同路径重开、切换图库；state 写完/native ack 或 journal finalize 前 kill/restart | 已提交 receipt 幂等恢复；未持久化批次仅重排受影响资产；旧会话不污染新库；无 UI 卡死或持久化身份丢失 | `pending_manual_validation` |
| 50k packaged 报告 | 上述四类平台各自正式产物，已有 50k 再新增 2 个 | 记录耗时、峰值 RAM、WAL 增量、取消延迟、退出线程与后台恢复；满足 `pets-scale-contract` 阈值 | `pending_manual_validation` |

每条结果必须记录以下字段，任一缺失都不能改为 pass：

```text
artifact_sha256:
build_manifest_path_and_sha256:
platform / arch / OS version:
model_sha256:
redacted_fixture_id_and_sha256:
redacted_log_path_and_sha256:
scenario:
observed_metrics:
result: pass | fail | pending_manual_validation
```

真实图库只允许使用脱敏 fixture；日志不得包含用户名、图库绝对路径、原图内容或
数据库中的用户文本。失败项应同时保留 operation ID、generation ID、journal 状态
和恢复后的最终状态。

## 故障采集

```bash
IPHOTO_STARTUP_PROFILE=1 \
IPHOTO_STARTUP_HANG_DIAG=1 \
IPHOTO_STARTUP_PROFILE_PATH=/safe/path/startup.jsonl \
/path/to/iPhotron
```

同时保存 stdout/stderr、退出码、是否超时、残留进程列表和复现步骤。不要上传图库、settings、数据库、用户名或完整绝对路径。

## 脱敏报告模板

```text
platform/arch:
os/runtime:
artifact revision:
build/dependency fingerprint:
scenario/backend/cache state:
sample count / eligible count:
P50/P95 metrics:
max GUI job/stall:
terminal event count:
helper/thread/watcher cleanup:
result: pass | fail | pending_manual_validation
failure code and redacted reproduction:
```

所有目标平台都为 `pass` 后，状态才能改为 `cross_platform_validated`。本矩阵作为
长期发布协议保留在 `docs/requirements/`；每次 lifecycle、profiler schema 或平台
backend 合同变化时必须同步更新。
