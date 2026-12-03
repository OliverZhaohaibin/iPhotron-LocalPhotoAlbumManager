# People & Pets extension packaged validation

Record the app version, source revision, OS and architecture, installation
root, model archive SHA-256, and pass or fail for each scenario.

| Scenario | Expected result |
| --- | --- |
| Windows standard user, app in `Program Files` | The Settings action is available without a bound library. The ZIP installs to the LocalAppData user directory without elevation. |
| Windows Setup optional models, standard user supplies another administrator's credentials | Setup verifies and installs models into `{app}/extension/models`. The original user and a second standard user discover this read-only fallback without another download. Neither administrator nor standard-user managed models/settings/libraries are changed. |
| Windows Setup, skipped/failed optional download or incomplete extraction | Inno offers retry/cancel. If installation reaches completion with an incomplete selected component, the translated final page reports it, automatic launch is disabled and the exit code is 1. A previously valid managed installation and its backup remain untouched. |
| Windows Setup, English/German/Simplified Chinese, high DPI and paths with spaces/Chinese/apostrophes | Optional selections, notices, map preview and failure summary fit. Native extraction requires neither PowerShell nor shell quoting. |
| Signed macOS app and Linux AppImage | A clean install can import the official ZIP offline. The user model directory receives both components. |
| First use on all three platforms, with the optional AI runtime and empty caches | Opening People & Pets with pending work silently downloads the official ZIP and installs both model sets. A failed install produces one app-themed prompt with browser download and file installation. Starting the app or rescanning metadata before People opens leaves recognition inactive. |
| First dashboard with models installed, indexing/projection recovery and model initialization still in progress | Waiting/preparing/recovering states are shown, never unavailable or manual installation instructions for normal progress. Recovery clears its status and recognition begins only after the viewport/quiet-delay gate. The empty message is shown once. |
| Model recovery while the other context is scanning or already has cards | Dashboard reports model preparation and keeps the unaffected context's progress/cards. On failure it presents a concise translated Settings action; runtime dependency failures stay distinct from model failures. Success cannot be overwritten by an older dashboard result or retired worker. |
| Recognition retry succeeds, all photos finish without visible cards, or identities are filtered from display | Earlier batch warnings clear; remaining failed/retry work is reported accurately. Empty results do not falsely request another scan. Existing favorites, hidden flags, identities and group choices are preserved. |
| Change English/German/Simplified Chinese while preparing, recovering, scanning, installing models or paused | Current text updates without rescanning or rebuilding cards. The state remains accurate, raw diagnostic paths stay unchanged in tooltips/logs, and one context's error does not hide the other's progress. |
| First use without the optional Face runtime, with empty or damaged model caches | Pending Face work reports unavailable Python/native dependencies without requesting a model download. Pending/retry rows remain unchanged. With no queued work, Face does not import the optional runtime or request model recovery. |
| Browser fallback | The default browser opens the official attachment. If it cannot open, the same URL can be copied. Returning to the app allows ZIP selection without network access. |
| Valid ZIP while one or both workers are paused | The same library resumes affected scans after installation. Check recognition on at least one photo containing a face and one photo containing a cat or dog. Existing recognition state stays available. |
| Nonempty but damaged Face ONNX file | The worker keeps pending photos and enters model recovery. A successful verified install resumes the Face worker. |
| Damaged/incomplete v2 People models with valid v1 or backup | Worker-time checksum verification skips the damaged pack and uses the intact fallback. Explicit custom overrides retain their existing precedence. |
| Existing People-only models, including v1, with empty recognition queues | Opening People and passing the first-viewport/quiet-delay gate silently installs v2 without needing a scan failure or initializing AI runtimes for the check. Success adds no notification. Failure shows the Settings popup with the new pet-recognition upgrade message and the same download, browser, file, and cancel actions. Manual retry works; existing People models and library state survive. |
| People-only upgrade with disabled Pet scanning/downloads, an explicit Pet model directory, a library switch, or quit during the check/install | Disabled/overridden Pets does not trigger the proactive upgrade. Late results from a superseded library/epoch or shutdown do not open upgrade prompts. Concurrent model failures share one automatic installation and prompt. |
| DINOv2 metadata contains valid JSON of the wrong type, invalid UTF-8, or a damaged ONNX file | A typed model failure triggers the existing recovery path, or lookup uses a valid backup/bundled directory. No asset is marked failed for a broken model cache. |
| Device inference failure, then CPU session creation or CPU retry inference failure | Only the affected worker stops. All unfinished pending/retry rows and the other worker's state survive. Reopen the library, restore a usable runtime and verify successful queue drain without a metadata rescan. |
| Invalid `IPHOTO_FACE_MODEL_DIR` | The app prompts the user to fix or unset the override without downloading the ZIP. Repairing the directory and rescanning resumes Face recognition. |
| Quit during a stalled silent download | The reply is cancelled and the app exits promptly. A subsequent install can retry without a leftover partial archive or held lock. |
| Offline import with a wrong or damaged ZIP | A themed error appears and the current model installation remains usable. |
| English, German, and Simplified Chinese with light and dark app themes | Menu labels and prompts are translated, buttons fit, and popups center over the main window. The visible pet-recognition upgrade prompt refreshes its message and existing buttons when the language changes. |

Use a fresh user profile or isolated model directories for the empty-cache
cases. The generated v2 ONNX ZIP is **100,318,770 bytes**, SHA-256
`a8ac03fb0b60b44c6187defadf3311c08440a7a306cc4b9bee10b0f1cb2b8d5c`.
Its release contract has `release_status: published` and the verified
[official v2 ZIP download](https://github.com/OliverZhaohaibin/iPhotron-LocalPhotoAlbumManager/releases/download/People%26Pets-models-v2/iphotron-recognition-models-v2.zip).
The actual HTTPS attachment matched the recorded byte size and SHA-256.
Packaged online/browser scenarios above still require target-OS validation.
Old v1 clients retain their original ZIP.

Add upgrade cases: install v2 beside v1, corrupt/cancel the v2 upgrade and verify
People still reads v1, reject a v1 ZIP as v2, and verify `.pt` alone cannot make
Pets ready. Preserve all library DBs, covers, redirects and pending journal work.
macOS real Nuitka, signed-app and release-size checks are
**Pending Manual Validation**, by maintainer instruction. Source and fixture
Packaging Contract Tests do not establish packaged acceptance. See the
[complete ONNX matrix and commands](UNIFIED_ONNX_RUNTIME_VALIDATION.md).

```bash
QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q \
  tests/infrastructure/test_recognition_extension_installer.py \
  tests/gui/ui/controllers/test_recognition_extension_controller.py \
  tests/test_library_manager.py tests/test_people_pipeline.py tests/test_information_popup.py \
  tests/test_people_service.py tests/test_pet_service.py \
  tests/test_recognition_runtime_recovery.py tests/test_dinov2_onnx.py \
  tests/application/test_runtime_context.py tests/architecture
.venv/bin/python tools/check_architecture.py
```

Run the [map extension regressions](MAP_EXTENSION_INSTALL_VALIDATION.md) whenever the shared archive code changes.

PR #953 failure injection and real CPU numeric results are recorded in the
[risk regression ledger](evidence/onnx-runtime/pr953-risk-regressions.md).
