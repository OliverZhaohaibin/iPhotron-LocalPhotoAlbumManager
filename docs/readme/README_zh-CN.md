# 📸 iPhotron
> 受 macOS *照片* 启发的文件夹原生照片管理器，支持 Windows、macOS 与 Linux，提供实况照片、地图和智能相册。

![Platform](https://img.shields.io/badge/platform-Windows%20%7C%20macOS%20%7C%20Linux-lightgrey)
![Language](https://img.shields.io/badge/language-Python%203.12%2B-blue)
![Framework](https://img.shields.io/badge/framework-PySide6%20(Qt6)-orange)
![License](https://img.shields.io/badge/license-MIT-green)
[![GitHub Repo](https://img.shields.io/badge/github-iPhotron-181717?logo=github)](https://github.com/OliverZhaohaibin/iPhotron-LocalPhotoAlbumManager)

**语言 / Languages:**  
[![English](https://img.shields.io/badge/English-Click-blue?style=flat)](../../README.md) | [![中文简体](https://img.shields.io/badge/中文简体-点击-red?style=flat)](README_zh-CN.md) | [![Deutsch](https://img.shields.io/badge/Deutsch-Klick-yellow?style=flat)](README_de.md)

---

## ☕ 支持

[![请我喝杯咖啡](https://img.shields.io/badge/Buy%20Me%20a%20Coffee-支持开发-yellow?style=for-the-badge&logo=buy-me-a-coffee&logoColor=white)](https://buymeacoffee.com/oliverzhao)
[![PayPal](https://img.shields.io/badge/PayPal-支持开发-blue?style=for-the-badge&logo=paypal&logoColor=white)](https://www.paypal.com/donate/?hosted_button_id=AJKMJMQA8YHPN)

## 📥 下载与安装

<!-- project-release:start -->

[![下载 Windows 版本](https://img.shields.io/badge/⬇️%20下载-Windows%20(.exe)-blue?style=for-the-badge&logo=windows)](https://github.com/OliverZhaohaibin/iPhotron-LocalPhotoAlbumManager/releases/download/v7.0.0/iPhotron-7.0.0-windows-x64-setup.exe)
[![下载 Linux 版本（.deb）](https://img.shields.io/badge/⬇️%20下载-Linux%20(.deb)-orange?style=for-the-badge&logo=linux&logoColor=white)](https://github.com/OliverZhaohaibin/iPhotron-LocalPhotoAlbumManager/releases/download/v7.0.0/iphotron_7.0.0_amd64.deb)
[![下载 Linux 版本（.AppImage）](https://img.shields.io/badge/⬇️%20下载-Linux%20(.AppImage)-brightgreen?style=for-the-badge&logo=linux&logoColor=white)](https://github.com/OliverZhaohaibin/iPhotron-LocalPhotoAlbumManager/releases/download/v7.0.0/iPhotron-7.0.0-x86_64.AppImage)
[![下载 Linux 版本（.flatpak）](https://img.shields.io/badge/⬇️%20下载-Linux%20(.flatpak)-purple?style=for-the-badge&logo=flatpak&logoColor=white)](https://github.com/OliverZhaohaibin/iPhotron-LocalPhotoAlbumManager/releases/download/v7.0.0/com.github.OliverZhaohaibin.iPhotron-7.0.0-x86_64.flatpak)

[![地图扩展 — Windows](https://img.shields.io/badge/%E5%9C%B0%E5%9B%BE%E6%89%A9%E5%B1%95-Windows%20(zip)-blue?style=for-the-badge)](https://github.com/OliverZhaohaibin/iPhotron-LocalPhotoAlbumManager/releases/download/v5.0.0/extension.zip)
[![地图扩展 — Linux](https://img.shields.io/badge/%E5%9C%B0%E5%9B%BE%E6%89%A9%E5%B1%95-Linux%20(tar.xz)-orange?style=for-the-badge)](https://github.com/OliverZhaohaibin/iPhotron-LocalPhotoAlbumManager/releases/download/v5.0.0/extension.tar.xz)
[![人物与宠物模型（全平台通用）](https://img.shields.io/badge/%E4%BA%BA%E7%89%A9%E4%B8%8E%E5%AE%A0%E7%89%A9%E6%A8%A1%E5%9E%8B%EF%BC%88%E5%85%A8%E5%B9%B3%E5%8F%B0%E9%80%9A%E7%94%A8%EF%BC%89-ZIP-green?style=for-the-badge)](https://github.com/OliverZhaohaibin/iPhotron-LocalPhotoAlbumManager/releases/download/People%26Pets-models-v2/iphotron-recognition-models-v2.zip)

如果应用内下载或安装失败，可通过以上按钮手动下载。
**人物与宠物模型 ZIP 全平台通用（Windows、macOS、Linux）**，下载后在设置中的
“人物与宠物模型”选择“从文件安装…”。地图按钮分别直链下载 **Windows 的 extension.zip**
和 **Linux 的 extension.tar.xz**，请下载对应平台的文件，再从设置中的
“地图扩展”选择“从文件安装…”。macOS 地图扩展随应用提供，首次使用时自动准备；
地图压缩包不跨平台通用。详见[地图安装帮助](../misc/MAP_EXTENSION_INSTALLATION.md)。

**💡 快速安装：** 点击上方按钮直接下载最新安装程序。

**最新稳定版：** v7.0.0。下方功能文档描述的是当前开发分支；标记为
Unreleased 的功能不一定包含在上方 v7.0.0 安装包中。

- **Windows：** 直接运行 `.exe` 安装程序。
- **Linux：** 安装命令为：

```bash
sudo apt install ./iphotron_7.0.0_amd64.deb
```

- **Linux（AppImage）：** 赋予执行权限后直接运行：

```bash
chmod +x iPhotron-7.0.0-x86_64.AppImage
./iPhotron-7.0.0-x86_64.AppImage
```

- **Linux（Flatpak）：** 使用 Flatpak 安装 bundle：

```bash
flatpak install --user ./com.github.OliverZhaohaibin.iPhotron-7.0.0-x86_64.flatpak
```

<!-- project-release:end -->

已发布的 Flatpak bundle 可能使用历史应用身份；当前 Flatpak 构建器使用
`io.github.oliverzhaohaibin.iPhotron`。迁移方法见
[Flatpak 指南](../misc/BUILD_FLATPAK.md#migration-from-the-v668-legacy-id)。

**开发者安装：**

```bash
pip install -e .
```

---

## 🚀 快速开始

```bash
iphoto-gui
```

或直接打开特定相册：

```bash
iphoto-gui /photos/LondonTrip
```

---

## 🌟 Star 历史

<a href="https://www.star-history.com/?repos=OliverZhaohaibin%2FiPhotron-LocalPhotoAlbumManager&type=date&legend=bottom-right">
 <picture>
   <source media="(prefers-color-scheme: dark)" srcset="https://api.star-history.com/chart?repos=OliverZhaohaibin/iPhotron-LocalPhotoAlbumManager&type=date&theme=dark&legend=bottom-right&sealed_token=Lc1mEAZl71QksVWnIyQYzFqd7tdPL2k1R9gQrEO-qQNiQMfrYgwsdrFiWvaChH3Iuyimi_hZTg0bbigPlPFx8N09refu-FvmiY1Gg64fn7pD4mcLmFLZyw" />
   <source media="(prefers-color-scheme: light)" srcset="https://api.star-history.com/chart?repos=OliverZhaohaibin/iPhotron-LocalPhotoAlbumManager&type=date&legend=bottom-right&sealed_token=Lc1mEAZl71QksVWnIyQYzFqd7tdPL2k1R9gQrEO-qQNiQMfrYgwsdrFiWvaChH3Iuyimi_hZTg0bbigPlPFx8N09refu-FvmiY1Gg64fn7pD4mcLmFLZyw" />
   <img alt="Star History Chart" src="https://api.star-history.com/chart?repos=OliverZhaohaibin/iPhotron-LocalPhotoAlbumManager&type=date&legend=bottom-right&sealed_token=Lc1mEAZl71QksVWnIyQYzFqd7tdPL2k1R9gQrEO-qQNiQMfrYgwsdrFiWvaChH3Iuyimi_hZTg0bbigPlPFx8N09refu-FvmiY1Gg64fn7pD4mcLmFLZyw" />
 </picture>
</a>

## 🚀 Product Hunt
<p align="center">
  <a href="https://www.producthunt.com/products/iphotron/launches/iphotron?embed=true&amp;utm_source=badge-featured&amp;utm_medium=badge&amp;utm_campaign=badge-iphotron" target="_blank" rel="noopener noreferrer">
    <img alt="iPhotron - A macOS Photos–style photo manager for Windows | Product Hunt" width="250" height="54" src="https://api.producthunt.com/widgets/embed-image/v1/featured.svg?post_id=1067965&amp;theme=light&amp;t=1772225909629">
  </a>
</p>

<p align="center">
  <span style="color:#FF6154;"><strong>请为我们点赞支持</strong></span> •
  <span style="color:#FF6154;"><strong>关注我们</strong></span> •
  <span style="color:#FF6154;"><strong>在论坛参与讨论</strong></span>
</p>

---

## 🌟 概述

**iPhotron** 是一款受 macOS *照片* 启发的**文件夹原生照片管理器**。  
它保留文件夹作为相册结构，将文件夹本地清单与 library 级
`.iPhoto/global_index.db` 结合使用，并区分可重建缓存事实与不可丢失的用户选择，
同时让编辑操作保持非破坏性，不覆盖原始媒体内容。

核心亮点：
- 🗂 文件夹原生设计 —— 每个文件夹*就是*一个相册，无需导入。
- ⚙️ 文件夹本地清单记录封面、精选、排序等相册元数据。
- ⚡ **SQLite 驱动的全局数据库**，为海量图库提供基于 session 的高速查询。
- 🖼 按需驱动的 Gallery 滚动，支持稀疏异步窗口、微型缩略图兜底和内存感知的全尺寸缩略图预取。
- 🧠 智能增量扫描，使用持久化 SQLite 索引。
- 🎥 完整的**实况照片**配对和播放支持。
- 🗺 可选地图视图，可视化所有照片和视频的 GPS 元数据；缺少 maps extension 时会优雅降级。
- 👥 可选的 People 人脸扫描，支持 face cluster、人物命名、封面、隐藏人物与多人 group。
- 🐾 可选的 Pets 扫描，支持猫狗检测、宠物个体 cluster、命名、封面、隐藏、侧栏固定与 People & Pets group。
![Main interface](../picture/mainview.png)
![Preview interface](../picture/preview.png)
---

## 🗺 Maps Extension

iPhotron 的离线 OBF 地图运行时以自包含的 **maps extension** 形式提供，
根目录位于 `src/maps/tiles/extension/`。本项目源码运行、Nuitka 打包产物、
以及各平台安装产物都以这套目录结构作为运行时约定。
即使缺少这套 extension，应用的图库浏览、编辑、People & Pets 和 Live Photo 功能仍可使用；
地图相关视图和面板会通过运行时可用性边界显示优雅降级状态。

当前 extension 主要包含：
- `World_basemap_2.obf` 离线地图数据
- `misc/`、`poi/`、`rendering_styles/`、`routing/` 以及相关运行时资源目录
- `search/geonames.sqlite3` 离线地点搜索数据
- `bin/` 下的平台原生二进制
  - Windows：`osmand_render_helper.exe`、`osmand_native_widget.dll`、
    `OsmAndCore_shared.dll`、`OsmAndCoreTools_shared.dll` 以及所需 Qt DLL
  - Linux：`osmand_render_helper`、`osmand_native_widget.so`、
    `libOsmAndCore_shared.so`、`libOsmAndCoreTools_shared.so`
  - macOS：`osmand_render_helper`、`osmand_native_widget.dylib` 以及复制到
    `bin/` 下的非系统 Mach-O 依赖

平台地图运行时说明：
- 当平台运行时可用时，iPhotron 既可使用 helper-backed OBF renderer，也可使用原生 OsmAnd widget。
- 如果仓库旁边存在 `PySide6-OsmAnd-SDK/` 工作区，Linux 和 macOS 开发环境可优先使用其中 `tools/osmand_render_helper_native/dist-*` 的 widget 构建产物。
- 原生 Linux widget 会在 XCB 已由用户、launcher 或运行环境选中时使用 XCB + desktop OpenGL 路径。iPhotron 不会强制把 Wayland 会话切换到 XCB；仅当 `QT_QPA_PLATFORM=xcb` 已设置时，才补充 `QT_OPENGL=desktop` 与 `QT_XCB_GL_INTEGRATION=xcb_glx` 默认值。
- macOS 上 legacy OpenGL 地图使用 `QOpenGLWindow + createWindowContainer()`，以避开透明主窗口下 `QOpenGLWidget` 的合成问题；媒体预览默认走支持 Metal 的 QRhi 路径，可通过 `IPHOTO_RHI_BACKEND=opengl` 强制 OpenGL。

| 未启用 maps extension | 启用 maps extension |
| --- | --- |
| ![未启用 maps extension](../picture/without_extension.png) | ![启用 maps extension](../picture/maps_extension.png) |

这套 extension 的上游构建工作区是独立子项目
[PySide6-OsmAnd-SDK](https://github.com/OliverZhaohaibin/PySide6-OsmAnd-SDK)。
该仓库维护 vendored OsmAnd 源码、Windows、Linux 与 macOS 构建脚本、原生 Qt Widget bridge
以及预览程序，本仓库消费的运行时产物正是由它生成。

完整的“如何基于 side project 构建本仓库 maps extension”流程请参阅
[Development](../development.md)；
Nuitka 打包、runtime 同步与安装器说明请参阅
[Executable Build](../misc/BUILD_EXE.md)。

## ✨ 功能特性

### 🗺 位置视图
在交互式地图上显示您的照片足迹，根据 GPS 元数据聚类附近的照片。
![Location interface](../picture/map1.png)
![Location interface](../picture/map2.png)

### 🎞 实况照片支持
使用 Apple 的 `ContentIdentifier` 无缝配对 HEIC/JPG 和 MOV 文件。  
静态照片上会显示"实况"徽章 —— 点击即可内联播放动态视频。
![Live interface](../picture/live.png)

### 🧩 智能相册
侧边栏提供自动生成的**基础图库**，将照片分组为：
`所有照片`、`视频`、`实况照片`、`收藏`和`最近删除`。

### 👥🐾 People、Pets、Face Cluster 与 Group
可选的 People 管线会检测照片中的人脸，生成 face cluster，并在「人物与宠物」页面以人物卡片展示。
您可以为人物命名、合并重复 cluster、隐藏或重新显示隐藏人物，并让选定封面在重新扫描后继续保留。

独立的 Pets 管线使用 YOLOX 检测猫狗、使用 DINOv2 生成 embedding，并在同一页面展示宠物个体卡片。
宠物可以命名、合并、隐藏和固定。通过宠物卡片或侧边栏固定项打开宠物图库后，右键点击有匹配检测的照片，
即可选择「设为封面」。
明显的人脸冲突通常会抑制重复的 pet 检测，避免生成重复卡片、宠物图库结果、详情标注或 overlay；
但运行时会保留包含较小人脸的明显更大的宠物身体检测框，避免把被人抱着的真实宠物误删。该规则只
比较检测框，People 与 Pets 的模型、记录、索引和持久状态仍保持独立。

拖动人物和宠物卡片可以调整它们在面板中的顺序。从卡片右键菜单选择「新建分组」，即可查看所选人物与宠物
共同出现的照片。分组卡片支持自定义封面和拖拽排序，也可以解散未固定的分组。

人脸扫描使用可选的 `ai-demo` 依赖。即使不安装 AI 运行时，核心照片管理功能仍可使用。People 状态通过
library session 边界持久化，人物命名、封面、隐藏状态、分组和手动人脸标注都会在重新扫描后保留。
宠物扫描使用可选的 `pets-ai`。缺少依赖或模型时，候选资源会保持 pending，应用的其他功能仍可使用。
![People and groups interface](<../picture/People & Group.png>)

### ⚡ 大型图库 Gallery
Gallery 使用稀疏异步 SQL 窗口，不会在打开集合时物化整个图库。
扫描过程中，照片和视频的缩略图就绪后就可以陆续显示。
滚动意图会分别驱动可见区、近端保护区与远端推测缩略图队列；
高速连续滚动时优先保证输入响应，并使用已预热的微型缩略图。
完整缩略图在 GUI 线程之外解码，内存与 worker 预算会根据平台和物理内存调整，
过期 viewport 任务则通过 generation 校验取消或丢弃。

### 🖼 沉浸式详细视图
优雅的照片/视频查看器，带有胶片条导航器和浮动播放栏；GPU 渲染路径会按平台选择：
macOS 默认 QRhi/Metal，Windows 与 Linux 使用 OpenGL-backed QRhi。

### 🎨 非破坏性照片编辑
全面的编辑套件，包含**调整**和**裁剪**模式：

#### 调整模式
- **光线调整：** 亮度、曝光、高光、阴影、明度、对比度、黑场
- **颜色调整：** 饱和度、自然饱和度、色偏（白平衡校正）
- **黑白：** 强度、中性、色调、颗粒，带有艺术胶片预设
- **色彩曲线：** RGB 和单通道（R/G/B）曲线编辑器，可拖动控制点进行精确色调调整
- **可选颜色：** 针对六个色相范围（红/黄/绿/青/蓝/品红）进行独立的色相/饱和度/亮度控制
- **色阶：** 5 点输入-输出色调映射，带有直方图背景和单通道控制
- **主滑块：** 每个部分都有一个智能主滑块，可在多个微调控件之间分配值
- **实时缩略图：** 实时预览条显示每个调整的效果范围
![edit interface](../picture/editview.png)
![edit interface](../picture/professionaltools.png)
#### 裁剪模式
- **透视校正：** 垂直和水平梯形失真调整
- **拉直工具：** ±45° 旋转，亚度精度
- **翻转（水平）：** 水平翻转支持
- **交互式裁剪框：** 拖动手柄、边缘吸附和宽高比约束
- **黑边防止：** 自动验证确保透视变换后不出现黑边
  
![crop interface](../picture/cropview.png)
所有编辑都通过编辑 session surface 存储在 `.ipo` 附属文件中，保持原始照片不被触动。

### ℹ️ 浮动信息面板
切换浮动元数据面板，查看 EXIF、相机/镜头信息、曝光、光圈、焦距、尺寸、文件大小和拍摄时间等。
如果当前资源已有识别数据，面板与图片 overlay 会同时显示人脸和宠物标注，并通过各自服务支持删除、
移动到其他身份或创建新身份。

位置工具也集成在面板中：带 GPS 的资源可以显示内嵌地图；没有位置的资源可以通过
“Assign a Location” 搜索、选择并确认地点。地点会始终保存到本机图库数据库；如果
ExifTool 可用，iPhotron 还会尽力把 GPS 写回原始媒体文件，写回失败时会给出提示。
如果 maps extension 缺失，面板会提供下载入口，而不是静默失效。

| 带地图的信息面板 | 详情页浮动信息面板 |
| --- | --- |
| ![带地图的信息面板](../picture/info.png) | ![详情页浮动信息面板](../picture/info2.png) |

### 💬 丰富的交互
- 从资源管理器/访达直接拖放文件到相册。
- 多选和上下文菜单，用于复制、在文件夹中显示、移动、删除、恢复。
- 流畅的缩略图过渡和 macOS 风格的相册导航。

---

## 📚 文档

详细技术文档请参阅（英文版）：

[![Architecture](https://img.shields.io/badge/📐_Architecture-blue?style=for-the-badge)](../architecture.md)
[![Development](https://img.shields.io/badge/🧰_Development-green?style=for-the-badge)](../development.md)
[![Executable Build](https://img.shields.io/badge/🧱_Executable_Build-purple?style=for-the-badge)](../misc/BUILD_EXE.md)
[![Security](https://img.shields.io/badge/🔒_Security-red?style=for-the-badge)](../security.md)
[![Changelog](https://img.shields.io/badge/📋_Changelog-orange?style=for-the-badge)](../CHANGELOG.md)

| 文档 | 说明 |
|------|------|
| [Architecture](../architecture.md) | 当前 vNext library-scoped modular monolith 架构、模块边界、legacy 隔离策略、数据流和关键设计决策 |
| [Development](../development.md) | 开发环境、依赖、调试，以及面向 Windows / Linux / macOS 的 maps extension 构建流程 |
| [Pets Runtime](../misc/PETS_RECOGNITION_RUNTIME.md) | 当前宠物模型、扫描调度、持久化、变更安全和 People & Pets 组合契约 |
| [Executable Build](../misc/BUILD_EXE.md) | Nuitka 打包、AOT、QRhi shader 资源、maps extension 同步与平台运行时说明 |
| [AppImage Build](../misc/BUILD_APPIMAGE.md) | Linux standalone 到 AppImage 的规范打包与验证流程 |
| [Flatpak Build](../misc/BUILD_FLATPAK.md) | x86_64 standalone-wrapper Flatpak bundle 的规范构建流程 |
| [Security](../security.md) | 权限、加密、数据存储位置、威胁模型 |
| [Changelog](../CHANGELOG.md) | 所有版本更新记录 |

---

## 🧩 外部工具

| 工具 | 用途 |
|------|------|
| **ExifTool** | 读取 EXIF、GPS、QuickTime 和实况照片元数据；在用户执行 Assign Location 时写入 GPS 元数据。 |
| **FFmpeg / FFprobe** | 生成视频缩略图并解析视频信息。 |
| **InsightFace / ONNXRuntime + `buffalo_s` 模型** | 可选的 People 人脸扫描；模型来自可写 cache、显式 override 或预置/随包模型。 |
| **YOLOX + DINOv2 / ONNX Runtime** | 可选的 Pets 扫描；模型来自平台用户 cache、显式 override 或预置/随包模型。YOLOX 可在完整性校验下下载，当前 DINOv2 artifact 必须预先提供。 |

> 请确保 FFmpeg/FFprobe 已加入系统 `PATH`；如果需要把指定地点的 GPS 写回原始媒体文件，
> 也请安装 ExifTool。
> AI 识别运行时是可选功能；源码安装可使用 `pip install -e ".[recognition]"`，
> 离线打包版本需要保留 `extension/models`。

Python 依赖（例如 `Pillow`、`reverse-geocoder`）会通过 `pyproject.toml` 自动安装。

---

## 📄 许可证

**MIT 许可证 © 2025**  
由 **Haibin Zhao (OliverZhaohaibin)** 创建  

> *iPhotron —— 一个文件夹原生、人类可读且完全可重建的照片系统。*  
> *无需强制导入。没有专有锁定。只有您的照片，优雅地组织。*
