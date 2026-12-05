# 视频与 Live Photo 长按预览优化报告

日期：2026-12-05。实现基线：`edit-base` / `8b19bb2b`；候选为该基线上的本次工作区变更。
当前实现契约以 `docs/architecture.md` 为准；可重复验证步骤见
`docs/requirements/LONG_PRESS_PREVIEW_BENCHMARK_RUNBOOK.md`。

## 实现与边界

长按预览现在使用独立的 GPU-first 呈现事务。GUI 只提取缓存行快照与视口位置；
视频路径、Live Photo 配对补全、source revision、容器方向、原始/显示尺寸、Linux hint、
时长和 sidecar/trim 都由 session 的 `media_preparation` 在 worker 中准备。
Live Photo 使用 MOV 的容器事实及静态照片的 `.ipo`。嵌套曲线等编辑数据深度冻结，
进入 renderer 时转换为独立的 render-owned 副本。

源探测缓存保持 512 项，按规范路径、mtime、大小、ctime、device/inode 版本化。
最后三项修复同大小、保留 mtime 的文件替换。编辑版本不进入源事实缓存；没有引入数据库迁移。
同版本 in-flight 探测共享；取消的等待者不占住 worker，失去所有有效订阅者的 ffprobe
会被终止并回收。一个 speculative lane 与一个可提升的前台 lane 保持队列有界，等待队列只保留最新请求。

普通 Windows/Linux 视频使用 `VideoRendererWidget`，复杂编辑使用现有 adjusted 路径。
macOS 保留单 adjusted surface 及 raw/edited profile 隔离；切换 profile 时创建新的独立
popup shell，不在已显示的 shell 下重建或重新挂载 Detail 的 QRhi 控件。
准备期间保留 Gallery 缩略图；只显示一个原生 popup，避免第二个 macOS leave 事件取消手势。
shader 文件字节由 worker 预读到 16 项进程缓存，QShader、播放器和 GPU 对象仍由 GUI/renderer 创建。

光栅兼容路径只在需要时创建，强制文件 URL 播放。默认全局 512 MB 阈值保持不变，
预览不创建 QByteArray/QBuffer 整文件缓存。兼容准入保守：无可见编辑/trim、方向已确认、
已知 SDR transfer。无法保真呈现时保留缩略图并显示本地化非模态提示。
GPU 失败单向降级并记住失败状态，避免反复切换；延迟错误按媒体 generation 过滤。

130 ms 判定、150 ms 延迟关闭、静音、焦点、滚轮拦截、定位及结尾行为保持原有语义。
停止顺序保持：失效 generation → 清除应用帧 owner → 解绑并清空 sink → 清空 source →
重置编辑/播放状态。预览释放 source-sized textures，复用 pipeline/LUT/小型占位资源。
关闭、取消、异常、窗口销毁及切库都释放前台活动 lease；后台扫描/识别只在新工作边界让步，
不打断已经运行的事务或推理，也不绕过 People 既有激活门槛。

## fork 对照

参考 [GPU 路由 fc80f9c](https://github.com/zhangzhanglaila/local-photo-manager/commit/fc80f9c)、
[静态阴影 3db6863](https://github.com/zhangzhanglaila/local-photo-manager/commit/3db6863)、
[探测优化 d123266](https://github.com/zhangzhanglaila/local-photo-manager/commit/d123266)
及规划时核对的 fork `main` / `85c82fe5`。

| 分类 | 处理 |
|---|---|
| 采用 | GPU-first、按下时准备、前台活动协调、静态阴影、避免热路径探测与整文件读取 |
| 当前分支已覆盖 | VideoPresentationState、独立 request/media generation、sink 绑定、最新帧合并、实际 GPU 提交确认、retained-frame/surface transition、Windows 释放顺序 |
| 保留当前平台保护 | macOS 单 surface/profile 隔离、Windows OpenGL 默认及 D3D11 实验边界 |
| 拒绝直接移植 | 老版 VideoArea/renderer、固定三个 worker、路径唯一缓存、未知方向先按 0° 播放再切 backend、全局 8 MB 阈值、旧 stop 顺序、静态图片长按和循环播放 |

本机实测发现 RHI shadow backplate 也随视频逐帧重绘，因此没有沿用“独立背板必然无成本”的假设。
GPU 和光栅 popup 都改为离屏静态形状的 Qt 原始 blur 栅格结果，缓存键包含尺寸、DPR、圆角、颜色、
blur/offset 和背景参数。视频更新只绘制缓存 pixmap；没有关闭阴影或降低画质。

## 调用链

修改前：

```text
AssetGrid 130 ms → PreviewController 读取角色/同步 describe_adjustments
→ PreviewWindow 同时构造 raster/GPU 播放设施
→ 普通 Windows/Linux: MediaController → 整文件可选预读 → QGraphicsVideoItem
→ macOS/edited: present_video → 零旋转/零尺寸 presentation state → GPU
另一路异步 native-size probe 只修正 popup 布局
```

修改后：

```text
mouse press → cache-only descriptor → session worker preparation + shader bytes
130 ms → 当前 epoch/request 的事务 → 准备完成后选择独立 popup
→ begin_load(已知最终 surface) → commit_presentation(真实 metadata/edit/trim)
→ QMediaPlayer(file URL) → generation-bound QVideoSink → 现有 GPU renderer
→ 匹配内容提交确认 → 一次 presented
release → 150 ms → frame/sink/source/媒体纹理释放 → activity lease 释放
```

## 验证与实测

本机：macOS arm64 / Apple M4 / Qt 6.11.1 / Python 3.12.10 / Cocoa + Metal。
对照素材为同一真实 HEVC Live Photo motion，1920×1440，默认 640 逻辑像素 popup；
baseline/candidate 各 30 次顺序重访（含一次首用），hold 1500 ms，未清理 OS 文件缓存。
两者使用同版观测代码及独立临时库/设置。
输入视频轨 25 帧、1.166667 s，`avg_frame_rate=150/7`；它是 VFR，不是恒定 30 FPS 样例。

| 指标 | 基线 | 候选 |
|---|---:|---:|
| GUI 同步准备 P50 | 15.101 ms | 8.746 ms |
| GUI 同步准备 P95 | 30.839 ms | 17.555 ms |
| 触发至首个 GPU 提交 P50 | 114.945 ms | 95.642 ms |
| 触发至首个 GPU 提交 P95 | 153.672 ms | 122.146 ms |
| GUI heartbeat 延迟 P95 | 17.958 ms | 13.586 ms |
| CPU 采样峰值（单核百分比） | 98.60 % | 67.00 % |
| RSS 采样峰值 | 703.95 MiB | 690.47 MiB |
| 线程峰值 | 47.00  | 43.00  |
| fd/handle 峰值 | 49.00  | 51.00  |
| 该 VFR 播放窗口呈现 FPS P50 | 20.908 | 19.182 |
| GUI 媒体 resolve/stat 总次数 | 90 / 150 | 0 / 0 |
| GUI shader read/open 总次数 | 4 / 4 | 0 / 0 |
| GUI ffprobe / 整文件视频读取 | 0 / 0 | 0 / 0 |
| 关闭后的播放器数量 | 3 | 2 |
| 关闭后的 sink 有效帧 | 1 | 0 |
| 关闭后 source-sized QRhi 纹理字节 | 4,147,216 | 0 |

候选首帧 P50/P95 分别改善约 16.8% / 20.5%，CPU 峰值降低约 32%。
GUI 准备 P95 仍超过 5 ms，热首帧 P95 也未稳定低于 100 ms。VFR FPS P50 下降，
不能据此宣称该素材播放帧率改善；恒定 30 FPS 的合成 H.264/Main10 SDR 功能样例记录约 31 FPS，
这里只作为接近素材 cadence 的功能观察，不代替三平台性能矩阵。

最终 100 次原生压力测试：播放器始终 2 个；关闭后应用 retained frame、活动 source、sink frame、
媒体纹理字节均为 0；各样例播放期间 `shadow_generations_during_playback=0`。
第 41–50 / 91–100 次资源窗口：平均 RSS 约 575.45 / 591.86 MiB，峰值约 617.59 / 661.36 MiB；
线程峰值均 41，fd 峰值均 45。没有播放器、帧或句柄持续累积的证据，但 RSS 高水位仍需更长观察。

原生功能检查通过：7 个合成视频（H.264、Main10 SDR、真实容器 90/180/270°、编辑和 trim），
4 次真实 HEIC/MOV Live Photo（含静态 sidecar 编辑），3 次已知 BT.709 光栅兼容播放，
以及 3 组快速 A→B→A / 阈值前取消。合成旋转帧已通过 GPU readback 视觉核对。
最初生成器未成功写入旋转/transfer 的样例及中断/失败采集均保留在 ignored 输出中，未混入上述有效对照。


原始事件、runtime metadata、summary、comparison 和功能截图位于被忽略的
`benchmark-output/long-press-preview/`。源码原生运行始终保留 `performance_evidence=false`，
不冒充发行包验收。提交确认也不是系统 compositor 的物理 scanout fence。

自动化覆盖包括：内存模型角色访问、未知方向不转成成功的 0°、同版本探测去重、失败重试、
保留 mtime 的替换、取消进程回收、活跃共享订阅者保护、前台通道保留、嵌套编辑不可变性、
Live Photo 双源语义、Detail restore duration、旧 generation 错误/回调、延迟关闭与新请求隔离、
静态阴影/DPR 缓存及 source/sink 清理。其余 Gallery、Detail/Edit、startup、scan、recognition 与 i18n
使用现有回归组合。

最终源码检查命令（均从仓库根目录执行）：

```bash
python3 tools/check_architecture.py
python3 tools/check_i18n_strings.py src/iPhoto/gui src/maps
.venv/bin/python -m compileall -q src tools
git diff --check
QT_QPA_PLATFORM=offscreen IPHOTO_DISABLE_OPENGL=1 .venv/bin/python -m pytest -q \
  -k 'not test_map_runtime_service_keeps_native_widget_available_when_macos_python_gl_probe_fails and not test_choose_native_widget_class_uses_native_only_when_runtime_probe_succeeds and not test_choose_native_widget_class_falls_back_when_runtime_probe_fails and not test_choose_native_widget_class_can_force_python_renderer and not test_choose_map_widget_backend_prefers_native_when_runtime_files_are_available'
QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q \
  tests/test_map_runtime_service.py tests/test_maps_main.py tests/test_photo_map_view.py \
  -k 'test_map_runtime_service_keeps_native_widget_available_when_macos_python_gl_probe_fails or test_choose_native_widget_class_uses_native_only_when_runtime_probe_succeeds or test_choose_native_widget_class_falls_back_when_runtime_probe_fails or test_choose_native_widget_class_can_force_python_renderer or test_choose_map_widget_backend_prefers_native_when_runtime_files_are_available'
QT_QPA_PLATFORM=offscreen IPHOTO_DISABLE_OPENGL=1 IPHOTO_RUN_GALLERY_SCROLL_BENCHMARK=1 \
  .venv/bin/python -m pytest -q tests/performance/test_gallery_scroll_qt_benchmark.py
```

全仓 offscreen 组合禁用真实 macOS OpenGL probe；五个专门验证 Maps backend 协商的测试单独在
没有该禁用变量的环境执行，避免环境本身改变它们的预期。并未修改 Maps 代码或放松这些断言。
变更 Python 文件的 Ruff `F,E9` 检查、i18n 提取/编译及架构检查也已执行。

最终全仓组合：`4896 passed, 56 skipped, 5 deselected, 11 warnings in 340.70s (0:05:40)`。单列 Maps backend 协商：`5 passed`。
本机 offscreen 真实 Qt Gallery scroll 回归：`13 passed in 103.60s`；其中策略模拟不替代 Windows/Linux 原生验证。架构、i18n、compileall、变更文件 Ruff `F,E9` 与 diff 检查均通过。


## 剩余验证与限制

- Windows/Linux 原生 graphics/decoder/compositor、真实 4K/60 FPS 与 HDR/Dolby Vision 的完整矩阵仍需人工验证；
  不能用本机源码或 offscreen 结果代替。
- 观察到 NV12/P010 和 `NoHandle`：帧传输仍包含 CPU 可访问数据与现有纹理上传，未宣称零拷贝。
  Qt 使用 FFmpeg backend，但硬件解码选择与 GPU 利用率尚需平台诊断确认。
- RSS 包含 decoder/Qt/driver 分配器高水位；对象和句柄有界不单独证明长期 RSS 无泄漏。
  必须保留资源窗口并继续观察高水位后的趋势。
- 常规兼容播放拒绝未知 transfer、复杂编辑、trim 或未确认方向；这会保守地减少 fallback 可播放范围，
  但不会显示缺失编辑效果的原片。
- 按用户要求，不执行 Nuitka 打包验证。没有新增 shader/运行时资源，新增 Python 模块在既有
  `--include-package=iPhoto` 范围内；本次没有修改打包脚本或打包配置。
