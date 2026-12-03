# Building the Executable with Nuitka and AOT

This document outlines the process for building the iPhotron executable, including the mandatory Ahead-Of-Time (AOT) compilation step for Numba filters.

## Overview

The application uses **Numba** for JIT-compiled image processing kernels at
development time. For release builds the kernels are compiled ahead-of-time
(AOT) into a native C-extension so that the heavy `numba` and `llvmlite`
packages can be completely excluded from the final distribution.

Runtime Numba imports use **conditional (try/except)** import guards; the AOT
build tool itself requires Numba. When the compiled extension (`_jit_compiled`) is present the
application loads it directly; when it is absent and Numba is installed it
falls back to runtime JIT; otherwise it uses a pure-NumPy implementation.
This means the executable works correctly without `numba` or `llvmlite`
installed as long as the AOT module has been built.

## Prerequisites

1. Install the development dependencies (Numba is required for the AOT
   compilation step):

   ```bash
   python -m pip install -e ".[dev]"
   ```

2. Ensure **Nuitka** is installed:

   ```bash
   python -m pip install nuitka
   ```

## Maps Extension in Release Builds

The [Maps development guide](MAP_EXTENSION_DEVELOPMENT.md) owns SDK build,
sync, and staging. SDK commands run in the separate upstream checkout, not this
repository. Stage the intended platform runtime under
`src/maps/tiles/extension/` before a build that includes bundled maps.

The layout includes `World_basemap_2.obf`, OsmAnd resource directories,
`search/geonames.sqlite3`, and helper/native libraries under `bin/`. Windows
base builds omit this large extension and can install it through Settings;
`-IncludeOptionalAssets` includes staged assets. The maintained Linux and macOS
scripts include staged map assets. Runtime discovery keeps managed user targets
separate from read-only bundled fallbacks.

All maintained Nuitka scripts bundle `src/maps/tiles/0` through
`src/maps/tiles/6`, plus `metadata.json` and `tiles.json`, under `maps/tiles`.
These base tiles are included on Windows without `-IncludeOptionalAssets`.
On macOS they live in `Contents/Resources/maps/tiles`; only the large
`extension/` subtree is archived as `Contents/Resources/maps/extension.tar`.

Keep all required QSB shaders and translations in every enabled media/UI
configuration. Test the packaged app on the target OS using the
[Map installation matrix](../requirements/MAP_EXTENSION_INSTALL_VALIDATION.md)
and the [startup matrix](../requirements/STARTUP_MANUAL_VALIDATION_MATRIX.md).
A successful source map preview is not packaged acceptance.

## Face Recognition in Release Builds

The People feature uses InsightFace for face detection and embeddings. The
maintained platform scripts explicitly include this runtime. Any frozen build
that promises People scanning must include its Python dependencies even when
models are provisioned later: standalone/no-site output will not read packages
from the user's Python environment after packaging.

Use a fresh build environment with the shared ONNX-only runtime:

```bash
python -m pip install -c packaging/recognition-cpu-constraints.txt -e ".[recognition]"
python tools/recognition_packaging.py environment --output recognition-dependencies.json
```

`ai-demo` and `pets-ai` remain compatible source extras. Model export tools and
PyTorch must stay in a separate environment. Intel Mac uses the 1.23 ORT wheel
series and Python 3.12/3.13; the default Apple Silicon baseline is ORT 1.25.1.

People loads local ONNX models with InsightFace downloads disabled. The
[shared extension contract](../architecture.md#recognition-extension-installation)
owns installation roots, automatic attempts, and recovery. The official ZIP supplies both
recognition model sets on first use or through Settings. An offline build can
bundle models from the ignored `src/extension/models/` staging directory, with
the People ONNX files under `src/extension/models/buffalo_s/`.

On Windows the extension is installed into
`%LOCALAPPDATA%\iPhoto\extensions\recognition\v2\models`. The Face model
directory can be overridden for debugging:

```powershell
$env:IPHOTO_FACE_MODEL_DIR = "D:\path\to\models"
```

Important packaging rules:

- Include `insightface` and `onnxruntime` in the Nuitka bundle.
- On Windows, `-IncludeOptionalAssets` includes staged `src/extension/models`
  as `extension/models`. Linux/macOS include that directory when it exists.
  Validate the intended offline payload before building.
- Do not rely on installing `insightface` or `onnxruntime` next to an already
  built executable; standalone/no-site builds will not load those packages.
- Exclude `albumentations`, `albucore`, `pydantic`, `pydantic_core`, and
  `typing_inspection`. The People pipeline installs a lightweight
  albumentations stub because InsightFace's mask-rendering import path is not
  used by iPhotron.
- Keep InsightFace limited to local `detection` and `recognition` sessions,
  with downloads disabled as described in the [People runtime](PEOPLE_RECOGNITION_RUNTIME.md).
  People clustering needs only bounding boxes and embeddings. Loading
  landmark/gender-age models in packaged builds has caused asset-level
  failures such as `'NoneType' object has no attribute 'shape'`.

The Windows build script already applies these rules. If writing a manual
Nuitka command, include the equivalent flags:

```bash
--include-package=insightface
--include-package=onnxruntime
# Optional for a fully offline build:
--include-data-dir=src/extension/models=extension/models
--nofollow-import-to=albumentations
--nofollow-import-to=albucore
--nofollow-import-to=pydantic
--nofollow-import-to=pydantic_core
--nofollow-import-to=typing_inspection
```

## Pets Recognition in Release Builds

People and Pets use the same ONNX Runtime policy and distinct model sessions.
The maintained scripts explicitly include `onnxruntime` and `usearch`, retain
native provider dependencies, refuse polluted build environments, and produce
`nuitka-compilation-report.xml`, `recognition-dependencies.json` and
`recognition-artifact.json`. They preserve the existing LTO, AOT, Qt, multimedia,
RAW, Maps and OpenGL settings.

Models are separate from the runtime. To make an offline-ready package, pass
`--recognition-model-dir dist/onnx-migration/models` on macOS,
`-RecognitionModelDir dist\onnx-migration\models` on Windows, or set
`IPHOTO_RECOGNITION_BUNDLE_MODELS=dist/onnx-migration/models` on Linux.
The staging tool checks the release hashes and copies only the required
`buffalo_s` ONNX files, YOLOX ONNX, DINOv2 ONNX and its metadata. It never copies
legacy `.pt`, unused face models, conversion fixtures or a whole developer cache.

```text
extension/models/pets/
├── detector/yolox_nano_coco.onnx
└── embedding/dinov2_vits14/
    ├── dinov2_vits14.onnx
    └── dinov2_vits14.onnx.metadata.json
```

Without bundled models, download or import the verified
[v2 ZIP](https://github.com/OliverZhaohaibin/iPhotron-LocalPhotoAlbumManager/releases/download/People%26Pets-models-v2/iphotron-recognition-models-v2.zip)
from Settings. The published attachment matches the measured local artifact.
Default builds use the CPU wheel. Optional `cuda`, `directml` and `openvino`
profiles require their matching exclusive extra/wheel in separate environments.
Never install several ORT distributions together or bundle GPU SDKs by default.
The [ONNX release protocol](../requirements/UNIFIED_ONNX_RUNTIME_VALIDATION.md)
contains export, dependency, platform and manual acceptance commands.

## Step 1: AOT Compilation

Before packaging with Nuitka, you **must** compile the Numba JIT filters into
a C-extension. This step uses Numba's `pycc` AOT compiler to produce a
platform-specific shared library.

Run the build script:

```bash
python src/iPhoto/core/filters/build_jit.py
```

This will generate a shared object file in `src/iPhoto/core/filters/`:

- Linux: `_jit_compiled.cpython-<version>-<arch>-linux-gnu.so`
- Windows: `_jit_compiled.pyd`
- macOS: `_jit_compiled.cpython-<version>-darwin.so`

### Verify the AOT module

```bash
python -c "from iPhoto.core.filters import _jit_compiled; print('AOT module loaded successfully')"
```

## Step 2: Build with Nuitka

When building with Nuitka, exclude **both** `numba` and `llvmlite` to
completely remove them from the final binary. The application detects the
AOT module at import time and will never attempt to load Numba.

### Recommended Windows build script

Run the maintained script from the repository root:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\build_nuitka_windows.ps1 -OutputDir build
```

The default is a fast-starting base package: it omits the map extension's
roughly 45,000 files and optional staged People/Pets models. The runtime uses
its platform-specific search roots and can install both model sets through the
combined People & Pets extension. This still requires the corresponding Python
AI runtimes in the frozen app. Pass
`-IncludeOptionalAssets` when a controlled deployment requires a completely
offline bundle. Every build writes `nuitka-compilation-report.xml` below the
output directory for import auditing. The executable icon comes from the
repository's `logo.png` by default. The build interpreter uses Pillow to create
`iphotron-build.ico` in the output directory before Nuitka embeds it.
The script builds `src/entrypoint.py` and writes `entrypoint.dist\entrypoint.exe`
and `nuitka-compilation-report.xml` under the output directory. The default base
package leaves the Maps runtime and People/Pets model weights to extension
installation. Use `-IncludeOptionalAssets` to bundle staged assets for offline
deployments and verify the Python runtimes required by the enabled features.

When `-PythonExe` is omitted, the script selects the first Python 3.12 or newer
interpreter that has Nuitka, PyExifTool, `pillow_heif`, `_pillow_heif`, and `reverse_geocoder`
installed. It checks the repository `.venv`, the parent directory `.venv`,
`py.exe -3.12`, and finally a real `python.exe` on `PATH`. The Microsoft Store
`WindowsApps\python.exe` execution alias is rejected. To choose the interpreter
explicitly, use:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\build_nuitka_windows.ps1 `
  -PythonExe "D:\python_code\iPhoto\.venv\Scripts\python.exe" `
  -OutputDir build
```

Windows Explorer's **Run with PowerShell** action is also supported. Relative
output and icon paths are resolved from the repository root, so the default
output remains `<repository>\build` even when Explorer starts PowerShell with a
different working directory. The script also switches the process working
directory to the repository root before probing imports, preventing packages
beside the virtual environment from shadowing `Lib\site-packages`. Running from
an existing PowerShell window is still preferable for troubleshooting because
the console remains open.

The build explicitly freezes the `exiftool` Python package and Pillow-HEIF's
Python/native modules because Nuitka cannot reliably infer these indirect and
lazy imports. The script does not search for, validate, or copy an
`exiftool.exe`; it includes the Python files installed by `PyExifTool`.

The base package also includes `reverse_geocoder/rg_cities1000.csv` for offline
GPS-to-place lookup. `--include-package=reverse_geocoder` includes compiled
Python code but does not collect this database. The script explicitly collects
the CSV by its absolute path from the selected build interpreter using
`--include-data-files=<source>=reverse_geocoder/rg_cities1000.csv`, runs a real
offline lookup before compilation, and checks the database
in the standalone output before generating the build manifest. A missing
`reverse_geocoder` directory in older output does not mean its Python code was
omitted: Nuitka embeds that code in the executable.
The CSV must be inside the `reverse_geocoder` directory, not at the standalone
root. Copying the whole installed package can restore lookups because it also
restores that relative data path; shipping the Python source files is unnecessary.

The script checks required data paths and language catalog files before
compilation. It puts this checkout's `src` first on `PYTHONPATH` and verifies
the startup profiler's source file and callable `configure` export, including
under Python optimization. Nuitka streams unbuffered progress to the terminal.
The script restores the caller's Python environment after the build attempt.

The maintained base profile already includes `--include-package=OpenGL`,
`--include-package=OpenGL_accelerate`, translation resources, GLSL and QRhi QSB
shaders, and `iPhoto/pets/model_manifest.json`.

With `-IncludeOptionalAssets`, the script performs these map-specific jobs
before invoking Nuitka:

1. it optionally rebuilds the native runtime with
   `tools\osmand_render_helper_native\build_native_widget_msvc.ps1` when
   `-RebuildNativeRuntime` is supplied
2. it copies the required runtime binaries from
   `tools\osmand_render_helper_native\dist-msvc` into
   `src/maps/tiles/extension/bin`
3. it adds `src/maps/tiles/extension` to the standalone bundle alongside the
   always-bundled zoom 0–6 tiles and tile metadata

The sync step currently requires these files to exist in
`tools\osmand_render_helper_native\dist-msvc`:

- `osmand_render_helper.exe`
- `osmand_native_widget.dll`
- `OsmAndCore_shared.dll`
- `OsmAndCoreTools_shared.dll`

All `*.dll` files in that directory are then copied into
`src/maps/tiles/extension/bin`.

Useful flags:

- `-RebuildNativeRuntime`
  Rebuild the native runtime before packaging.
- `-SkipNativeRuntimeSync`
  Skip the copy into `src/maps/tiles/extension/bin` if you already staged the
  runtime manually.
- `-IncludeOptionalAssets`
  Bundle the staged map extension. Use `-RecognitionModelDir` separately for verified recognition models.
- `-ConsoleMode disable|attach|force`
  Select the Windows console mode. `disable` is the default for the packaged GUI.
- `-Jobs <n>`
  Set the parallel build job count.
- `-PythonExe <path>`
  Use a specific Python 3.12+ interpreter with Nuitka installed.
- `-IconPath <path>`
  Override the executable icon with a PNG or ICO file.

If you built the runtime in the separate `PySide6-OsmAnd-SDK` checkout, either:

- copy `PySide6-OsmAnd-SDK\tools\osmand_render_helper_native\dist-msvc\*` into
  this repository's `tools\osmand_render_helper_native\dist-msvc\` and let the
  packaging script perform its normal sync, or
- stage `src/maps/tiles/extension/bin` yourself and call
  `scripts\build_nuitka_windows.ps1 -SkipNativeRuntimeSync`

### Recommended Linux standalone build script

For Linux packaging, prefer:

```bash
bash scripts/build_nuitka_fast.sh
```

The Linux profile uses the system GCC toolchain through Nuitka's default
compiler selection. Install your distribution's GCC development tools before
building.

Both the Linux and macOS build scripts resolve `reverse_geocoder/rg_cities1000.csv`
from their selected build interpreter, verify a real offline lookup before
compilation, explicitly include the CSV, and reject missing or empty databases
in the output before generating the build manifest. On Linux it lives under
`entrypoint.dist/reverse_geocoder/`; on macOS it lives under
`entrypoint.app/Contents/MacOS/reverse_geocoder/`. AppImage and Flatpak copy the
Linux standalone tree, including this database. This CSV supports GPS-to-place
labels independently of the Maps extension's `search/geonames.sqlite3`.

That script already includes `src/maps/tiles`, so the offline OBF/resources
layout is bundled automatically. The Linux maps runtime is picked up from
`src/maps/tiles/extension/bin`, and the native widget expects Qt's XCB desktop
OpenGL path when it is selected at runtime.

The Linux standalone also explicitly includes `src/iPhoto/gui/ui/icon`,
`src/iPhoto/gui/ui/qml`, and `src/iPhoto/schemas`. Their data files live under
`entrypoint.dist/iPhoto/`, without a `src/` prefix. Including the `iPhoto` Python
package alone does not collect these SVG, QML and JSON resources. The build
checks every required resource for missing or empty output before generating
the build manifest; AppImage and Flatpak preserve the same package layout.

Recognition models are omitted by default. Set
`IPHOTO_RECOGNITION_BUNDLE_MODELS` to the verified v2 model root to bundle them;
staging is explicit and copies only the release whitelist. A populated ignored
`src/extension/models` developer cache is never copied implicitly.

The directory-based standalone carries `logo.png` alongside the executable.
The Linux delivery packages use the repository PNG for their desktop launchers.
[AppImage](BUILD_APPIMAGE.md) · [Flatpak](BUILD_FLATPAK.md) · [Debian](BUILD_DEB.md)

### Recommended macOS runtime sync

Before building a macOS package, build the SDK runtime and sync it into the
iPhotron extension layout:

```bash
QT_ROOT=/opt/homebrew/opt/qt bash ../PySide6-OsmAnd-SDK/tools/osmand_render_helper_native/build_macos.sh
python scripts/sync_macos_map_extension.py --sdk-root ../PySide6-OsmAnd-SDK
bash scripts/build_nuitka_macos.sh
```

The script stages Maps, signs `entrypoint.app`, and records its executable in
`build-manifest.json` under the selected output directory.

The macOS build passes the repository's `logo.png` to `--macos-app-icon` by
default. Nuitka converts the PNG to ICNS using `imageio`. Install `imageio`
in the selected build interpreter when the preflight reports it missing. Pass
`--icon <path>` to override the default.

The sync script copies `World_basemap_2.obf`, `search/geonames.sqlite3`, OsmAnd
resources, `osmand_render_helper`, `osmand_native_widget.dylib`, recursively
resolved non-system Mach-O dependencies, then patches `install_name`/rpaths and
ad-hoc signs the staged binaries. A manual macOS packaging command must include
`src/maps/tiles` and the QRhi `.qsb` shader files just like the Windows script.

### Maintained Build Profiles

Use the platform scripts for complete flags, QSB assets, translations, optional
model staging, and build-manifest generation. Partial manual Nuitka commands
are not equivalent release procedures. A custom profile must provide the same
required assets and its own truthful build/validation evidence; it must not be
labeled as output from an unchanged maintained script.

The fast profiles use directory-based standalone output and exclude `numba`
and `llvmlite` after AOT. `no_site`, LTO, and compiler selection belong to the
platform script. Keep directory-based output for startup comparisons: onefile
startup adds extraction cost and is a different performance target.

### Key flags explained

| Flag | Purpose |
|---|---|
| `--nofollow-import-to=numba` | Prevents Nuitka from bundling the `numba` package |
| `--nofollow-import-to=llvmlite` | Prevents Nuitka from bundling the `llvmlite` package (dependency of `numba`) |
| `--nofollow-import-to=pytest` | Prevents Nuitka from bundling `pytest` (only needed for development) |
| `--nofollow-import-to=iPhoto.tests` | Excludes the in-tree test sub-package from the build |
| `--include-package=iPhoto` | Ensures all iPhoto sub-packages (including the AOT `.so`/`.pyd`) are included |
| `--include-package=insightface` | Bundles the InsightFace runtime used by People scanning |
| `--include-package=onnxruntime` | Bundles the ONNX runtime used by InsightFace models |
| `--include-data-dir=src/extension/models=extension/models` | Optional: bundles ignored, explicitly staged People/Pets models for an offline build |
| `--nofollow-import-to=albumentations` and related pydantic packages | Avoids unused InsightFace mask-rendering dependencies that are not needed for People clustering |
| QRhi `.qsb` data files | Required for macOS/Metal and OpenGL QRhi media previews; include `image_viewer_rhi.*`, `image_viewer_overlay.*`, and `video_renderer.*` |

## Step 3: Verify the Distribution

For startup failures or blank playback on Windows, use the
[packaged diagnostic launcher](WINDOWS_NUITKA_TROUBLESHOOTING.md#capture-startup-and-playback-errors).

Verify the distribution on the target OS. The Windows commands below use the
default output directory.

1. Verify the `_jit_compiled` extension in the packaged `iPhoto/core/filters/`
   directory.

   ```bash
   # Linux / macOS
   find dist/ -name "_jit_compiled*"
   # Windows (PowerShell)
   Get-ChildItem -Recurse .\build\entrypoint.dist -Filter "_jit_compiled*"
   ```

2. Check that the distribution omits `numba` and `llvmlite`.

   ```bash
   # Should produce no output
   find dist/ -type d -name "numba"
   find dist/ -type d -name "llvmlite"
   ```

3. With a dedicated test library, launch the packaged application and verify
   photos, videos, Live Photos, and image adjustments in Edit.

4. For a build with bundled Maps, verify the map data and native runtime.

   ```powershell
   Get-ChildItem -Recurse .\build\entrypoint.dist -Filter "World_basemap_2.obf"
   Get-ChildItem -Recurse .\build\entrypoint.dist -Filter "osmand_render_helper.exe"
   Get-ChildItem -Recurse .\build\entrypoint.dist -Filter "osmand_native_widget.dll"
   ```

   ```bash
   find dist/ -name "World_basemap_2.obf"
   find dist/ -name "osmand_render_helper"
   find dist/ -name "osmand_native_widget.so"
   find dist/ -name "osmand_native_widget.dylib"
   ```

5. For a build with bundled Maps, launch the map preview and verify the offline
   search database. Verify the QRhi shaders in every build.

   ```bash
   find dist/ -path "*/maps/tiles/extension/search/geonames.sqlite3"
   find dist/ -name "image_viewer_rhi.frag.qsb"
   find dist/ -name "image_viewer_overlay.frag.qsb"
   find dist/ -name "video_renderer.frag.qsb"
   ```

6. Verify every explicitly staged model in an offline recognition build. A
   clean Linux checkout without `src/extension/models` should produce a build
   without an `extension/models` payload.

   ```powershell
   Get-ChildItem -Recurse .\build\entrypoint.dist -Filter "det_500m.onnx"
   Get-ChildItem -Recurse .\build\entrypoint.dist -Filter "w600k_mbf.onnx"
   Get-ChildItem -Recurse .\build\entrypoint.dist -Filter "yolox_nano_coco.onnx"
   Get-ChildItem -Recurse .\build\entrypoint.dist -Filter "dinov2_vits14.pt"
   ```

7. The People & Pets page can scan a small image folder and create the enabled
   face/pet clusters. Name an identity, set a cover, create a group, and restart
   the packaged app to confirm stable recognition state persists.
   During a diagnostic run, check the app log at
   `%LOCALAPPDATA%\iPhoto\iPhoto.log` for messages such as `Face detection
   failed for ...` or `Face scan failed for asset ...`.

## Step 4: Build the Windows installer (Inno Setup)

After the Windows Nuitka build succeeds, compile the installer from the
repository root using **Inno Setup 6.5 or newer**:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\build_windows_installer.ps1
```

The wrapper reads `[project].version` from `pyproject.toml`, takes the complete
`build\entrypoint.dist` directory, and writes
`dist\installer\iPhotron-<version>-windows-x64-setup.exe`. The installer script
is `scripts/windows_installer.iss`; the release version comes from
`pyproject.toml`. Use a fresh Nuitka output directory for each release and
compile only a build verified against the current checkout and project version.
The wrapper packages existing output; it does not run Nuitka or prove that the
output is current. Retain the Nuitka manifest and recognition reports alongside
the installer as release evidence.

The small PNGs read by `InitializeWizard` are the first `[Files]` entries,
stored with `dontcopy noencryption nocompression`. Keep them ahead of the
standalone tree: extracting a later file from a solid stream would first
decode the preceding application payload while the wizard is still invisible.
The app itself retains LZMA2 solid compression. The pre-visible bitmap budget
is 2 MiB of stored files and 8 million decoded pixels in total, checked by
`tests/test_windows_installer.py`. Setup logs preview initialization after any
upgrade confirmation and logs completion after loading the images.

Paths are resolved from the repository root, including when launched from a
different working directory. For a custom build/compiler:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\build_windows_installer.ps1 `
  -BuildDir "build-onnx" `
  -OutputDir "dist\installer" `
  -IsccPath "C:\Program Files (x86)\Inno Setup 6\ISCC.exe"
```

`-BuildDir` must contain `entrypoint.dist\entrypoint.exe`. The wrapper uses
`<BuildDir>\iphotron-build.ico` when available; pass `-IconPath path\app.ico`
when Nuitka used an existing ICO. Without either, Setup uses Inno's default
icon; the installed app retains the icon embedded by Nuitka.
The default installer includes English, Simplified Chinese, and German. It
always shows the language selector with English selected initially, including
upgrades; the previous installation language and Windows locale do not override
that default. Selecting a language switches the installation and uninstallation
messages and the license page:

| Setup language | Message catalog | License page |
| --- | --- | --- |
| English | Inno's `Default.isl` | Repository `LICENSE` |
| Simplified Chinese | `scripts/Languages/ChineseSimplified.isl` | `scripts/Languages/License.zh-CN.txt` |
| German | Inno's `Languages/German.isl` | `scripts/Languages/License.de.txt` |

The translated licenses include their reference translation followed by the
English MIT original. The checked-in Chinese catalog targets Inno Setup 6.5+;
keep that compiler baseline when building. No extra language argument or
private directory outside the repository is needed. `-ChineseMessagesFile`
remains available to override the Chinese catalog for a compatible custom
translation. Direct ISCC builds also use the repository catalog by default.
Application translations come from the standalone bundle and are independent
of Setup UI; selecting Setup's language does not change the app's preference.

For direct IDE/ISCC builds, define `MyAppVersion` explicitly and optionally
`StandaloneDir`, `InstallerOutputDir`, `SetupIconPath`, and
`ChineseMessagesFile`. Absolute paths are recommended. For example:

```powershell
& "C:\Program Files (x86)\Inno Setup 6\ISCC.exe" `
  /DMyAppVersion=7.0.0 scripts\windows_installer.iss
```

The installer requires Windows 10+ on x64-compatible systems and administrator
rights. It preserves the original `EDABED0E-8055-45E6-9841-2A1FFA1C0573` AppId
and historical `Program Files\iPhoto` default, allowing Inno to reuse an
existing installation directory. Keep that AppId stable across releases.
Setup checks the matching uninstall registration in HKLM/HKCU, in both
32-bit and 64-bit views, using a key derived from the declared AppId. After
language selection, an existing installation produces a localized Yes/No
confirmation showing the incoming version and the current destination folder.
Yes accepts overwriting that folder and skips destination selection. No is the
default and continues the normal installation flow with the destination page
shown, so the user can choose another folder; it does not exit Setup. The
normal native defaults and any explicit `/DIR` value remain available in that
page. The Ready page always shows the destination before installation starts.
Libraries/settings remain intact, and same-version reinstalls are not
incorrectly described as a newer-version upgrade. Silent installations retain
the existing unattended overwrite behavior without displaying a dialog.
Directory reuse remains Inno's native matching-install behavior; this choice
does not migrate the installation scope or create an independent app identity.
Setup creates a Start menu shortcut and offers an optional desktop shortcut;
the final launch runs as the original user and is skipped for silent installs.
`.ipo` sidecars are not registered as shell-open documents because the GUI
entry point does not process a sidecar filename.

The installer copies the standalone tree without downloading or extracting
external tools. The project's Python `PyExifTool` dependency does not supply
`exiftool.exe`. Install **ExifTool** and **FFmpeg** separately and make them
available on the target user's `PATH` before using workflows that need them
(or configure `IPHOTO_EXIFTOOL_PATH` for ExifTool). Setup does not modify system
or user `PATH`, and it does not require the old `tools\*.zip` archives.

Setup offers optional Maps (~514 MB) and People & Pets v2 models (~96 MB)
downloads on the tasks page, with the map comparison preview. Both options are
unchecked by default and have English, Simplified Chinese and German text.
They can also be selected for unattended deployment with
`/TASKS="downloadmapextension,downloadrecognition"`.

Inno's native download/extraction workflow verifies the pinned archive SHA-256
and installs package-owned read-only fallbacks: models under
`{app}\extension\models`, and the map ZIP's `extension/` directory under
`{app}\maps\tiles`. They are readable by all Windows users, including when a
standard user supplied a different administrator's credentials to Setup.
Setup never writes recognition models into the administrator's LocalAppData.
It does not replace, delete or lock any user's managed extension directory.
The app's existing model/map lookup and recognition activation gate apply.
Changing a payload identity requires updating the installer constants and
passing the contract checks in `tests/test_windows_installer.py`.

Download/extraction errors use Inno's retry/cancel UI. After installation,
Setup verifies all five recognition files against their release hashes and
checks the map runtime's required paths. If a selected component is incomplete,
the completion page reports that failure, automatic launch is disabled, and
Setup returns exit code 1. Check `/LOG=setup.log`; a completed base application
install is not reported as a successful optional component install.

Settings retains the existing user-scoped verified extension installation,
browser download and offline import workflows. For a fully offline
distribution, build with staged Maps assets and verified recognition models
using the Nuitka flags described above. Setup preserves those bundled assets.
Uninstall removes tracked application/bundled files; it does not remove photo
libraries, settings or managed extensions in `%LOCALAPPDATA%\iPhoto`. Global
PATH changes and installer-owned per-user archive promotion remain retired.

Before release, use an isolated Windows account/library to check:

1. Fresh install: check all three language choices, translated license pages,
   optional shortcut, normal user launch, and silent install
   (`/VERYSILENT /SUPPRESSMSGBOXES /NORESTART /LOG=setup.log`).
   With a real full-size payload, measure language-dialog dismissal to the
   first visible wizard window; repeat for upgrade Yes and No from confirmation
   dismissal. Use cold/warm runs and check the preview-initialization log span.
   No payload-sized decompression may occur in that pre-visible interval.
2. Upgrade an installation with the same AppId; check directory reuse,
   application version, and preservation of library/settings/extension data.
   Verify detection for HKLM/HKCU registrations in both registry views, one
   confirmation in each selected language, and no confirmation on a fresh
   machine. Yes must retain the displayed folder; No must continue to the
   destination page and allow choosing another folder without exiting. Verify
   the Ready page shows the actual destination. Repeat a same-version reinstall
   and a silent upgrade; silent runs must not wait for a confirmation dialog.
3. Photo/video/Live Photo rendering, offline geocoding, translations, and
   ExifTool/FFmpeg discovery with the target user's tool installation.
4. Online and offline Maps/People & Pets installation using the
   [Maps matrix](../requirements/MAP_EXTENSION_INSTALL_VALIDATION.md) and
   [recognition matrix](../requirements/PEOPLE_PETS_EXTENSION_INSTALL_VALIDATION.md).
5. Uninstall: application files/shortcuts disappear and user data survives.
6. Select each optional download and both together. Verify hash/download errors
   can be retried/cancelled and incomplete components disable automatic launch
   and produce exit code 1. Repeat with an installation path containing spaces,
   Chinese text and an apostrophe; extraction must not invoke a shell.
7. Install from a standard account with another account's administrator
   credentials, then launch as the original account and a second standard
   account. Both must discover the bundled models/maps without downloading
   again or writing into another account's profile. An existing managed model
   installation or `.backup/models` must neither block Setup nor be modified.

Compiler checks and fixture installers do not establish installed GUI acceptance.

## Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| Packaged HEIC/HEIF files cannot be opened | The lazy `pillow_heif` import or its `_pillow_heif` native extension was omitted | Use the maintained Nuitka scripts, which explicitly include both modules, and install `pillow-heif` into the selected build interpreter |
| `AOT compiled module not found` in logs | `_jit_compiled` extension missing from distribution | Re-run Step 1 and rebuild; verify the `.so`/`.pyd` file is in `iPhoto/core/filters/` |
| `ImportError` referencing `numba` at runtime | A code path still has an unconditional numba import | All numba imports must use `try/except ImportError` guards |
| Image adjustments produce no visible effect | Kernel not loaded — check logs for error messages | Ensure the AOT module matches the current Python version and platform |
| `Undesirable import of 'pytest'` warning from Nuitka | `iPhoto.tests` sub-package is being compiled into the build | Add `--nofollow-import-to=pytest` and `--nofollow-import-to=iPhoto.tests` to the Nuitka command |
| `The native OsmAnd widget library is not available` | `src/maps/tiles/extension/bin` was not staged correctly, or the platform native runtime is missing | Rebuild the side-project runtime and resync `dist-msvc`/`dist-linux`/`dist-macosx`, or restage `src/maps/tiles/extension/bin` before packaging |
| `OsmAnd helper command not configured` | `osmand_render_helper(.exe)` is missing from the extension `bin/` directory | Ensure the helper exists in the side-project output and is copied into `src/maps/tiles/extension/bin` |
| Linux native maps fail with GLX/XCB startup errors | The session is Wayland-only or missing XWayland/XCB GL integration | Install/enable XWayland and rerun, or set `IPHOTO_PREFER_OSMAND_NATIVE_WIDGET=0` to force the helper-backed Python OBF path |
| macOS Location map tiles are transparent | The legacy map is running through `QOpenGLWidget` inside a transparent top-level window, or the GL surface is not repainting fully | Keep the macOS legacy path on `MapGLWindowWidget`/`QOpenGLWindow`, set `IPHOTO_MAP_GL_DEBUG=1`, and verify full-update repaint behavior |
| Packaged macOS media preview fails before first frame | QRhi shader `.qsb` files were not bundled, or `IPHOTO_RHI_BACKEND` forced an unavailable backend | Include the image/overlay/video `.qsb` files and test both default Metal and `IPHOTO_RHI_BACKEND=opengl` diagnostics |
| `Face scanning paused: name 'Literal' is not defined` | A third-party annotation was evaluated at runtime inside the packaged app | Rebuild with the current People pipeline, which installs runtime typing compatibility before importing InsightFace |
| `Face scanning paused: name 'NDArray' is not defined` | Same runtime annotation issue, usually from numpy typing annotations | Rebuild with the current People pipeline; do not remove the runtime typing compatibility helper |
| `Some assets could not be face scanned and will be retried after a rescan` | Asset-level face detection failed twice; check `%LOCALAPPDATA%\iPhoto\iPhoto.log` for the real traceback | Confirm the packaged build loads the detection and recognition ONNX models, then rescan. Full library rescan resets `retry`/`failed` face statuses |
| Packaged People scan downloads models but never clusters faces | The downloaded model cache is incomplete, unwritable, or an InsightFace dependency failed during scan | Ensure Nuitka includes `insightface` and `onnxruntime`; verify `%LOCALAPPDATA%\iPhoto\extensions\recognition\v2\models` is writable and complete, or rebuild with `-RecognitionModelDir`; exclude unused albumentations/pydantic packages and keep InsightFace limited to detection and recognition |
