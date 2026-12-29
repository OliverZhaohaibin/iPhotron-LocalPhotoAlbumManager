# 长按视频与 Live Photo 预览优化 V3

日期：2026-12-10。基线为 `codex/long-press-preview-performance-v2` / `a9b8b838`。
本轮性能表的实现基线快照为 `4ea8007d`，另有后续生命周期/观测修复后的 Final 独立复测；原始目录区分保存，未混合样本。
本报告延续 [V2 报告](LONG_PRESS_PREVIEW_OPTIMIZATION_REPORT.md)，当前合同仍以
[architecture](../../architecture.md) 与 [benchmark runbook](../../requirements/LONG_PRESS_PREVIEW_BENCHMARK_RUNBOOK.md) 为准。

## 结果与证据边界

V3 将媒体准备提前到鼠标按下后，确认长按时提升同一会话，并增加独立的缩略图动画。
Windows 保留原有两段 composition reveal barrier，macOS 保留每次手势一个 native popup。
主 OpenGL program 与 crop overlay 使用 Qt cacheable API，overlay 的 GL 资源延迟到第一次实际使用。
没有降低媒体质量、缩短 130 ms 阈值、增加播放器池或修改正式编辑 shader。

三个结果分别统计：按下后的真实媒体准备、冷 renderer 初始化、确认后的可见反馈。
120 ms 动画采用完成后交接，因而它会给热视频的可见时间增加下限。
提前解码的收益不能抵消这个视觉策略本身的等待；Final 的视频首帧未达到 100 ms 目标，
不能用缩略图出现时间声称达到。表内所有时间均为实测事件，不是理论节省的 130 ms。

本机为 Apple M4 / macOS arm64 / Python 3.12.10 / Qt 6.11.1，主路径 Cocoa + Metal。
所有源媒体只读，测试只操作专用副本；应用可控缓存位于隔离测试路径，未清理生产图库、生产 shader cache 或 OS 文件缓存。系统/driver 私有缓存未能统一隔离或清空，因此这些数据不是 driver-cache-cold 证据。
按本次确认范围未运行 Nuitka，源码原生采集始终 `performance_evidence=false`。
Windows/Linux 原生 compositor、包内运行、多屏混合 DPR 仍需对应机器验收。

| 组别 | N | 合格解码相对确认 P95 ms | 缩略图 P95 ms | 视频可见 P50 / P95 / Max ms | GUI 按下 / 确认 P95 ms | 未呈现 / trim 越界 |
| --- | ---: | ---: | ---: | --- | --- | --- |
| Baseline | 120 | 318.8 | — | 84.8 / 104.6 / 167.0 | 1.5 / 30.2 | 0 / 30 |
| A | 120 | -42.8 | — | 40.0 / 57.3 / 64.6 | 1.7 / 30.1 | 0 / 0 |
| B | 120 | 90.2 | — | 91.4 / 107.5 / 156.3 | 1.9 / 30.1 | 0 / 0 |
| C | 120 | 90.0 | 37.7 | 194.1 / 206.9 / 211.0 | 2.0 / 22.5 | 0 / 0 |
| Final | 120 | -59.7 | 23.2 | 176.1 / 183.6 / 189.7 | 1.5 / 9.8 | 0 / 0 |

每组 4 类素材各 30 次；400 ms 可见 hold，同一环境，未捕获 framebuffer 的性能批次。
Baseline 的 30 个 trim 样本首可见 PTS 越界（25% 正确性失败），其较短视频时间不能作为合格 trim 首帧。
候选消融组共同保留生命周期与 trim 正确性修复，A/B/C 只控制新增优化；因此不把 B 相对原基线的差异归因于 shader cache。
Final 表取生命周期修复后的独立 120 次复测。早期 `matrix-final` 另有 120 次完整采集，缩略图 / 视频 P95 为 24.5 / 189.8 ms，未与复测拼样。
GUI 按下 P95 达到 5 ms；确认同步处理 P95 仍超过 5 ms。Final 缩略图达到 32 ms 目标，真实视频没有达到 100 ms。

| 独立进程首次预览（H.264） | N | 视频 P50 / P95 / Max ms |
| --- | ---: | --- |
| Baseline | 5 | 163.0 / 177.7 / 177.7 |
| A | 5 | 49.7 / 58.0 / 58.0 |
| B | 5 | 164.6 / 167.5 / 167.5 |
| C | 5 | 204.9 / 209.9 / 209.9 |
| Final | 5 | 174.9 / 186.2 / 186.2 |

独立进程仅 N=5/组，用于源码冷首用诊断，不满足正式冷启动 SLO 采样要求；不代表 OS/driver cache miss。

A 组 119/120、Final 复测 119/120 次在确认前收到合格帧。Final 的实际媒体准备重叠 P50 / P95 / Max 为 34.1 / 55.2 / 72.8 ms。这是 source_set 到首合格帧之间与判定窗口重合的实测时间，不是理论节省 130 ms。A 的真实视频可见 P95 为 57.3 ms；Final 增加了动画完成条件后为 183.6 ms。

## 调用链、接口与状态

V2：

```text
press → PreviewToken → worker 元数据/sidecar/shader bytes
130 ms → 建立事务、取得 foreground lease
→ show_prepared → complete_runtime → present_video(begin_load + commit)
→ setSource → show popup → play
→ decoded frame → upload/draw → submission → Windows barrier → video visible
```

V3：

```text
press → 内存描述符/缩略图/anchor → token 与独立事务 → worker preparation
metadata ready → 验证 epoch/session/当前描述符 → prepare_preview
→ prepare_media → 原 VideoArea begin_load + commit_presentation（一次）
→ file-URL setSource → LoadedMedia 后定位 trim → 静音解码
→ 拒绝 trim 前帧 → renderer 保留合格帧；未确认则暂停
130 ms → promote → acquire lease → activate_preview → 缩略图动画
→ 原媒体继续播放 → 当前内容 upload/draw/submission → 平台 barrier
→ 动画结束与 barrier 同时满足 → 一次视频接替与 mediaPresented
release → 禁止晚到回调 → 150 ms → frame/sink/source/纹理/lease 释放
```

`show_prepared()` / `show_preview()` 保留兼容入口；生产 Gallery 使用独立的
`prepare_preview()` 与 `activate_preview()`。`VideoArea.prepare_preview_frame()`
和 `activate_preview_playback()` 复用原 player/sink，不另建媒体管理器。
`mediaFramePrepared` 只表示合格帧已交到现有 surface，不等价于 GPU 呈现。
数据库、session 对外接口与编辑 sidecar 格式没有迁移。

```mermaid
stateDiagram-v2
    [*] --> Metadata
    Metadata --> Loading: 当前 token / epoch / session / source
    Loading --> Decoding: LoadedMedia 后定位 trim
    Decoding --> Primed: 合格 PTS，确认前暂停
    Primed --> Activated: 130 ms / 原会话恢复
    Decoding --> Activated: 已确认则继续解码播放
    Activated --> Submitted: 当前 surface upload / draw / submit
    Submitted --> BarrierPassed: Windows 后续 event-loop composition
    BarrierPassed --> Visible: 动画已结束
    Visible --> Closing: release
    Closing --> Released: 150 ms / 清理与 lease 释放
    Metadata --> Released: 阈值前取消
    Loading --> Released: 阈值前取消
    Decoding --> Released: 阈值前取消
    Primed --> Released: 阈值前取消
```

缩略图动画从确认开始，与上述媒体状态独立；source_set、LoadedMedia、合格帧、
CPU staging、upload 命令、draw 命令、composition submission、barrier、video_visible
各有独立观测。命令记录/提交并不是 DMA 完成 fence，更不是显示器 scanout fence。
常规采集未调用 glFinish。首帧的 trim 校验使用帧 PTS，不能以 player.position() 替代：
隐藏解码诊断中 seek 到 1000 ms 后先收到 985000 us，再收到 1001667 us。

## 文件与阶段

| 阶段 | 主要文件 | 原因 |
| --- | --- | --- |
| 0 观测 | `detail_profile.py`、`preview_benchmark_harness.py`、`long_press_preview_benchmark.py`；renderer init/upload 入口 | 关联确认前事件，拆分 imports/runtime/shader/pipeline/draw，保持旧视频终点可比较 |
| 1 媒体 | `preview_controller.py`、`video_area.py`、`preview_window.py`、`asset_grid.py` | 隐藏加载与可见激活分开，首帧暂停、一次 source、加载后 trim、立即取消和滚动取消 |
| 2 GPU | `gl_shader_manager.py`、`gl_renderer.py`、`shader_data.py`、`qt_shader_cache.py` | Qt program binary cache、完整失败诊断、普通编译回退、懒 overlay、测试缓存隔离及统一 source-bytes key |
| 3 呈现 | `preview_window.py`、`windows_preview_probe.py` | 缩略图动画、稳定 GPU 几何、generation-bound 动画完成、Windows 双层与 macOS 单 host |
| 4 回归 | 预览/GL/cache/benchmark 测试与 owning docs | source revision 变化取消、raster 晚到回调过滤、闭合资源记录和独立性能数据 |

资源仍有界：一个当前推测性会话；原 scheduler 两条准备 lane / 最新 pending 请求；
源事实缓存 512 项、shader bytes 16 项。只有确认后取得 foreground lease。
阈值前取消不会等待 150 ms。关闭先失效 generation，释放应用帧，再解绑/清空 sink、
清空 source、释放 source-sized textures，最后释放 lease。GL program QObject 也会延迟销毁，
不把已清空的 program 留在父 widget 下累计。

## GPU 初始化与缓存

| 分段：Final 独立进程首用 | N | P50 / P95 / Max ms |
| --- | ---: | --- |
| 首次 viewer Python 依赖（postpaint Detail） | 5 | 6.701 / 7.741 / 7.741 |
| Multimedia 类载入（可能已缓存） | 5 | 0.215 / 0.239 / 0.239 |
| 首次 QMediaPlayer/runtime 构造 | 5 | 4.501 / 4.719 / 4.719 |
| 预览 deferred runtime completion | 5 | 1.438 / 1.553 / 1.553 |
| 预览 QMediaPlayer 构造 | 5 | 0.039 / 0.047 / 0.047 |
| QRhi renderer initialize 总体 | 5 | 2.349 / 2.564 / 2.564 |
| Metal 主 pipeline create | 5 | 0.443 / 0.483 / 0.483 |
| 首帧 CPU source staging | 5 | 0.678 / 0.743 / 0.743 |
| 首帧纹理上传命令记录 | 5 | 0.416 / 0.440 / 0.440 |
| 首次 draw 命令记录 | 5 | 1.054 / 1.089 / 1.089 |

表中是 CPU wall time，包含父子嵌套区间，不能相加。共用依赖已由既有 postpaint Detail 完成部分加载，
不能把预览中的短 import span 当成全进程 DLL 首载耗时。本机 Metal renderer 首用约 2 ms，没有复现 Windows 的近 1 s。
GL vertex/fragment/link/bind、VAO 与 overlay 分段已加入；Metal 不执行这些 GL 阶段。FBO/render target 的 Qt 内部建立只由 native-surface/init 时间线覆盖，未伪称精确 driver CPU 分解。
强制 macOS OpenGL 的默认兼容 context 不支持项目 GLSL 330；错误被完整记录并安全降级，3 次 raw SDR raster 呈现通过。
该失败诊断的首次 OpenGL Python import 约 158 ms，不能把失败的 shader 编译时间当成成功初始化收益。未为此改变全局 Maps/context 格式。

Qt cacheable registration 的编译可能延迟到 link，所以缓存模式统计 register 与 link，
不把 register 的短耗时报告成 shader 编译变快。普通编译分支仍拆分 vertex/fragment/link，
两个分支保留 program.log()。不支持 binary 的驱动会让 cacheable API 直接普通编译，因此该平台 register span 也可能包含编译，不能从 API 名推断执行路径。Qt 无可用 binary、缓存失效/损坏时先走 Qt 自身回退；
cacheable 初始化仍失败时用新 program 重试普通编译一次，失败保留完整诊断。
VAO/FBO/program handle 不跨不兼容 context 复用。

| 缓存 | 本轮处理 |
| --- | --- |
| Source bytes | 同一 shader_resource_path key，避免 symlink 路径导致 GUI 再读/resolve；16 项进程缓存 |
| Driver shader cache | 沿用已有 managed 环境配置；不声称它覆盖 Qt program binaries |
| Qt OpenGL program binary | Qt 的 QStandardPaths 路径；本机 OpenGL 4.1 没有 GL_ARB_get_program_binary，因此 miss/hit 收益为不可测 |
| QRhi pipeline | 与 OpenGL program cache 分开；沿用当前配置，记录实际 pipeline create 时间 |

已实测本机 Apple M4 OpenGL 4.1 的 program-binary extension 为 false；Metal 主路径也不使用
QOpenGLShaderProgram。能力查询用的显式 4.1 context 不用于预热或资源共享。不能用这台机器证明 Windows 首次约 1 s 的根因或跨进程 binary-hit 收益。
Windows/Linux 应用新增细分事件和 Qt disk-cache 日志补齐该数据，当前列为待验。
没有用全局 HOME/XDG 环境改写生产缓存路径；benchmark 子进程使用 QStandardPaths test mode
与 suite 独立 source key。Qt 官方 API/实现参考：
[QOpenGLShaderProgram](https://doc.qt.io/qt-6/qopenglshaderprogram.html)、
[Qt 6.11.1 binary cache](https://github.com/qt/qtbase/blob/v6.11.1/src/gui/opengl/qopenglprogrambinarycache.cpp)。

未增加启动/首次 Gallery 的 GPU warm-up，也未建立临时或跨线程共享 context。
本机实际瓶颈与目标平台数据不足以支持这类高风险改造；QTimer 排队不被当作“后台 GPU 初始化”。
Qt 内部 native/context 建立的区间含框架调度，不能把未归因的剩余时间全部算成 shader 编译。

## 呈现屏障与平台行为

Windows 保留 `_invalidate_gpu_reveal`、`_begin_gpu_reveal`、content submission、
下一 event-loop turn 的 arm、额外 active-surface composition、surface invalidation 和最终 reveal。
动画完成只满足视觉条件，不替代任一 GPU 条件；barrier 先完成也不能提前暴露稳定目标尺寸的视频。
surface 变化会作废旧 ready/epoch；旧内容、旧 surface、旧 popup、旧动画都不能 reveal 新请求。
保留 `WA_AlwaysStackOnTop` 与 alpha-rounded shader，未用普通 QWidget cover 遮 QRhi。

缩略图与 GPU 使用同一最终 content geometry、圆角和静态阴影参数；动画只改变轻量缩略图的
绘制几何，GPU 不逐帧 resize。Windows 真实桌面像素验收仍需运行更新后的 probe，
不能把本机模拟 Windows barrier 的测试计为 Windows compositor 通过。

macOS 的 thumbnail 与视频留在同一个 popup；元数据晚到时，在第一次 show 前换掉旧 profile shell，
可见后只绑定该 shell 的首个 profile。QRhi 子控件已有最终父级，动画期间隐藏，合格帧及动画
结束后才进入视频呈现。没有全局禁止 leave 事件。GPU/raster 失败也保留当前 host 的占位反馈。

## 验证与资源

- 全仓 offscreen：`4934 passed, 57 skipped, 5 deselected, 11 warnings`，353.90 s。最终局部变更另跑对应 gates：`267 passed, 4 skipped`；随后新增的 queued-native-sink 与初始化失败通知测试 `3 passed`。
- Maps backend 协商的 5 个测试在不设置 OpenGL 禁用变量的独立环境通过。
- 真实 Qt Gallery scroll 回归：`13 passed in 104.00s`（offscreen 源码回归，不冒充 Windows/Linux native）。
- Cocoa/Metal 功能 11 场景通过：H.264、Main10 SDR、90/180/270°、edit/trim、真实 4K/59.94 FPS 与 Dolby Vision/HLG，以及两组合成 Live Photo（含 still sidecar 编辑）。
- 100 次阈值前取消通过；100 组 A/B/A（300 次按下、100 次最终呈现）通过。每个快速取消 source 均立即失效。
- 重复 raster 30 次、强制 OpenGL 初始化失败后安全回退 3 次通过。复杂颜色/crop/rotation 另有 3 次 native 首帧截图检查通过。
- 架构脚本、architecture tests、i18n gate、scoped compileall、Ruff F/E9 与 diff 检查通过；Nuitka 按约定未运行。

代表性实际命令（原始日志保留完整参数和 source SHA）：

```bash
python3 tools/check_architecture.py
python3 tools/check_i18n_strings.py src/iPhoto/gui src/maps
QT_QPA_PLATFORM=offscreen IPHOTO_DISABLE_OPENGL=1 .venv/bin/python -m pytest -q \
  -k 'not test_map_runtime_service_keeps_native_widget_available_when_macos_python_gl_probe_fails and not test_choose_native_widget_class_uses_native_only_when_runtime_probe_succeeds and not test_choose_native_widget_class_falls_back_when_runtime_probe_fails and not test_choose_map_widget_backend_prefers_native_when_runtime_files_are_available and not test_choose_native_widget_class_can_force_python_renderer'
QT_QPA_PLATFORM=offscreen IPHOTO_DISABLE_OPENGL=1 IPHOTO_RUN_GALLERY_SCROLL_BENCHMARK=1 \
  .venv/bin/python -m pytest -q tests/performance/test_gallery_scroll_qt_benchmark.py
.venv/bin/python tools/long_press_preview_benchmark.py collect --source-tree . \
  --variant final --library benchmark-output/long-press-preview-v3/fixtures \
  --manifest benchmark-output/long-press-preview-v3/fixtures/comparison.json \
  --repetitions 30 --hold-ms 400 --commit MEASURED_SHA \
  --output-dir benchmark-output/long-press-preview-v3/NEW_DIRECTORY
```

早期 rapid 批次暴露 benchmark 包装器对 Qt 对象的自引用，产生 PySide 原生崩溃；改为弱方法/弱对象捕获并清空恢复引用。
生产端也将 queued sink 改为可退休的 QObject 接收上下文，卸载前移除其排队 MetaCall，避免帧参数活过 decoder 清理。
未曝光的 speculative shell 只有 prepared profile，实际 GPU 激活后才绑定 native profile；因此短点击切换不反复构造 QRhi 树，已激活的 profile 隔离仍保留。
另有 cursor warp 的迟到 move 导致人工拖动取消；harness 仅在实际按下前同步窗口系统状态，没有禁用应用 leave/drag 规则，计时仍始于实际 press，未在同步前发起媒体准备。
这些失败/中断批次保留，没有抽取其中较快样本补入完整批次。

| Final 120 次资源窗口 | 平均 / 峰值 RSS MiB |
| --- | --- |
| 1–10 | 583.9 / 678.2 |
| 41–50 | 697.8 / 794.6 |
| 81–90 | 744.4 / 824.4 |
| 111–120 | 764.6 / 851.0 |

Final 120 次，关闭快照最大值：`{"players": 2, "video_areas": 2, "media_sources": 0, "retained_frames": 0, "sink_frames": 0, "media_texture_bytes": 0, "foreground_lease_held": false}`。

阈值前取消 100 次，关闭快照最大值：`{"players": 2, "video_areas": 2, "media_sources": 0, "retained_frames": 0, "sink_frames": 0, "media_texture_bytes": 0, "foreground_lease_held": false}`。

快速 A/B/A 100 组，关闭快照最大值：`{"players": 2, "video_areas": 2, "media_sources": 0, "retained_frames": 0, "sink_frames": 0, "media_texture_bytes": 0, "foreground_lease_held": false}`。

| 批次 | 线程峰值 | fd 峰值（macOS） | RSS 峰值 MiB |
| --- | ---: | ---: | ---: |
| Final 120 | 46 | 53 | 851.0 |
| Cancel 100 | 38 | 44 | 515.3 |
| Rapid 100 | 41 | 44 | 724.9 |

播放器数量包含 Detail 与 Preview。source-sized 纹理不含固定 placeholder/LUT；它不是总 VRAM。
Final 复测的 RSS 高水位仍在上升，不能仅凭 120 次就声称长期稳定。扩展 200 次的批次在第 83 次被输入移动取消后中断，未计为 200 次通过；其前 1–10 / 41–50 / 81–82 次平均 RSS 约 663.1 / 741.3 / 746.4 MiB。较早的完整 matrix-final 后段有平台期，但本轮不据此宣称长期 RSS 验收通过。所有已完成关闭快照的应用媒体引用仍为零。GPU utilization/总 VRAM 未采集。

原始 JSONL、runtime、summary、观测补丁和诊断截图在 ignored 的
`benchmark-output/long-press-preview-v3/`。中断和失败批次也保留。
第一轮 B 组在 trim 路径超时，已由 LoadedMedia 后定位/启动修复；不能把失败批次的前半段并入完整批次。

## 尚未完成的验证与目标

- Windows/Linux 的 native decoder/compositor、Windows 100/125/150/200% DPR 与跨屏、打包验证仍待实机。
- 源目录没有真实 Live Photo 配对；本机功能检查使用明确标注的合成配对，不能替代真实 HEIC/MOV 矩阵。
- 原生合成与 framebuffer 截图证明的范围不同，不能从读取 framebuffer 推断桌面没有短暂合成异常。
- 热视频可见 P95 100 ms 目标与“完整动画后交接”的当前选择不同时满足；本轮保留稳定交接，明确报告代价。
- Windows 首次约 1 s 和 binary cache miss/hit 仍需在支持平台补测，未宣称本机证明其下降。
- RSS/driver 高水位、硬件解码选择、总 VRAM 与长期泄漏仍需平台工具及更长观察；复测 RSS 仍有增长，未通过长期稳定性验收，不能以对象计数有界代替该结论。
