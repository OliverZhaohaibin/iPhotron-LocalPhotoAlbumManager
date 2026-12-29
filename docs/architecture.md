# Architecture

This document owns iPhotron's current cross-module runtime and persistence
contracts. The codebase is a library-scoped modular desktop monolith:
one process-level `RuntimeContext` owns one active `LibrarySession`, and GUI,
CLI, watchers, and workers enter behavior through application surfaces rather
than legacy facades.

Use the [development guide](development.md) for environment and routine commands,
and the linked `misc/` references for subsystem rules. Completed migration
records live in the [vNext archive](finished/refactor/vnext-2026-06/README.md).

## Status

The production entry path is `RuntimeContext -> LibrarySession`.

- Production runtime code no longer imports `iPhoto.legacy` or `iPhoto.models.*`.
- The compatibility application tree and old domain-repository implementation
  under `src/iPhoto/legacy/` have been removed.
- `RuntimeContext -> LibrarySession` is the active library entry path.
- Application ports and services define the boundary used by GUI, CLI, workers,
  People, Maps, Edit, thumbnails, and lifecycle operations.
- Gallery-to-Detail rendering has converged on one GPU-first production path.
  Still and video opens share a generation-safe render transaction; static
  Detail/Edit share source surfaces, GPU residency, and immutable edit state.
- Architecture guardrails are enforced by `tools/check_architecture.py` and
  `tests/architecture`.

These contracts do not establish that every implementation boundary or packaged
platform has been verified. Known boundary/tooling gaps are tracked in the
[current contract debt](technical-debt/CURRENT_CONTRACT_GAPS.md); native
acceptance is recorded through the linked validation protocols for the tested
revision and artifact. Completed migration status is not release acceptance.

## Product Principles

- **Folder-native library.** The filesystem remains the user's album structure.
  A folder is an album, and browsing must not require import.
- **Local-first runtime.** Library state lives under `<LibraryRoot>/.iPhoto/`.
  Core workflows do not depend on cloud services.
- **Non-destructive editing.** Visual edits are persisted as `.ipo` sidecars.
  Original media is preserved.
- **Explicit metadata write-back.** Assign Location persists local state first,
  then best-effort writes GPS metadata to original media through ExifTool and
  reports warnings on failure.
- **Rebuildable facts vs durable choices.** Scan rows, thumbnails, Live Photo
  materialization, and People/Pets runtime snapshots can be rebuilt. Favorites,
  hidden/trash state, pinned items, covers, ordering, manual metadata, People
  names/groups/manual faces, and Pets names/covers/hidden/rejected decisions are
  durable user state.
- **Optional bounded contexts.** People AI, Pets AI, and Maps native/runtime
  extensions are optional and must degrade gracefully when missing.
- **Cross-platform desktop first.** macOS, Windows, and Linux are supported
  through runtime adapters and platform-specific rendering choices.

## Architecture Shape

```mermaid
graph TB
    subgraph Runtime["Runtime / Bootstrap"]
        RuntimeContext["RuntimeContext"]
        LibrarySession["LibrarySession"]
        SessionSurfaces["Session Services"]
    end

    subgraph GUI["GUI / PySide6 Presentation"]
        Views["Views / Widgets"]
        ViewModels["ViewModels"]
        Coordinators["Coordinators"]
        QtAdapters["Qt Workers / Signals"]
    end

    subgraph Application["Application"]
        Ports["application/ports"]
        UseCases["Use Cases"]
        AppServices["Application Services"]
        DTOs["DTOs / Queries / Events"]
    end

    subgraph Domain["Domain"]
        Models["Models / Value Objects"]
        PureServices["Pure Domain Services"]
    end

    subgraph Infrastructure["Infrastructure"]
        SQLite["SQLite / Index Store Adapters"]
        Manifest["Manifest / Sidecar Adapters"]
        Metadata["ExifTool / FFmpeg Adapters"]
        Scanner["Filesystem Scanner Adapter"]
        Thumbnails["Thumbnail Cache / Renderer"]
        PeopleInfra["People Runtime / State"]
        PetsInfra["Pets Runtime / State"]
        MapsInfra["Maps Runtime Adapter"]
    end

    RuntimeContext --> LibrarySession
    LibrarySession --> SessionSurfaces
    SessionSurfaces --> Ports
    SessionSurfaces --> UseCases
    SessionSurfaces --> AppServices

    Views --> ViewModels
    Coordinators --> ViewModels
    ViewModels --> SessionSurfaces
    QtAdapters --> SessionSurfaces

    UseCases --> Ports
    AppServices --> Ports
    UseCases --> Domain
    AppServices --> Domain
    Domain --> Models
    Domain --> PureServices

    SQLite -.implements.-> Ports
    Manifest -.implements.-> Ports
    Metadata -.implements.-> Ports
    Scanner -.implements.-> Ports
    Thumbnails -.implements.-> Ports
    PeopleInfra -.implements.-> Ports
    PetsInfra -.implements.-> Ports
    MapsInfra -.implements.-> Ports
```

Allowed dependency direction:

```text
gui -> bootstrap/runtime -> application -> domain
infrastructure -> application ports / domain values
bounded contexts -> application ports / domain values
```

Forbidden dependency direction:

```text
domain -> application/gui/infrastructure
application -> gui/concrete cache/concrete infrastructure
infrastructure/cache/core/io/library/people/pets/recognition -> gui
production runtime -> iPhoto.legacy
production runtime -> iPhoto.models.*
```

## Runtime Contract

`RuntimeContext` is the process composition root.

```text
RuntimeContext
  settings
  translation
  theme
  library
  facade
  event_bus
  asset_runtime
  recent_albums
  defer_startup_tasks
  container
  map_extensions
  recognition_extensions
  library_session: LibrarySession | None
  open_library(root)
  close_library()
  resume_startup_tasks(defer_scan=False)
  start_deferred_startup_scan()
  remember_album(root)
```

`LibrarySession` owns library-scoped adapters and exposes application-facing
surfaces.

```text
LibrarySession
  library_root
  state_repository
  assets
  state
  asset_queries
  asset_state
  album_metadata
  scans
  asset_lifecycle
  asset_operations
  thumbnails
  people
  pets
  recognition_mutations
  recognition_queries
  recognition_merges
  recognition_edits
  maps
  map_interactions
  edit
  media_preparation
  foreground_activity
  locations
  shutdown()
```

CLI and other non-GUI callers create the same session boundary through
`create_headless_library_session(root)`.

Production GUI and CLI do not create independently bound fallback services.
Widgets may receive an unbound `PeopleService()` or `PetService()` as a
presentation-safe empty object before a library session exists, but it must not
open repositories or become a second source of library truth. Session-bound
services fail explicitly or no-op safely according to their responsibility.

`TranslationManager` is created after settings and before theme initialization.
It reads `ui.language`, installs the active Qt translator, exposes
`languageChanged`, and falls back to English when the requested or system
language has no bundled resource. The active stored language values are
`system`, `de`, and `zh-CN`; the language menu presents `system` as `English`.

Desktop construction deliberately has two boundaries. The process first loads
settings, configures graphics caches, creates `QApplication`, `RuntimeContext`,
and the lightweight main-window shell. Before any widget that can force native
handle creation (notably `QMenuBar`) is constructed, the hidden Detail surface
shell and all three QRhi widgets are attached with their final parents. The
window then calls `show()`. Only after the shell emits `firstPainted` may startup
preload the post-paint modules, complete the Detail chrome/playback runtime,
construct and start `DesktopCoordinatorRuntime`, probe and commit the saved
library, select and warm the initial Gallery collection, and finally schedule
idle startup work such as the deferred metadata scan. This is an architecture
constraint rather than a timer-based optimization.
The first-paint watchdog requests one normal Qt update when paint is delayed.
If the next interval expires without a paint, startup records a terminal
failure and exits. The watchdog cannot activate post-paint work.

`Ui_MainWindow.ensure_feature()` owns the on-demand lifetime of the detail,
preview, Map, People, and Albums bundles. It caches each bundle and emits
`featureCreated` so the window manager and coordinator can attach behavior to
late-created widgets. Navigation may also call `ensure_feature()` if Map or the
Albums dashboard was not constructed during the post-paint warm-up. Windows,
macOS, and Linux share one QRhi lifecycle: the final native surface hierarchy is
prepared pre-show, while `ensure_feature("detail")` completes its non-native UI
and QtMultimedia runtime post-paint. Platform allowlists, post-show surface
creation, parentless surface warm-up, and hide/show workarounds are forbidden.
Windows OpenGL Python-module warm-up is enabled only after startup reaches its
terminal state and is triggered by a later Detail hover/click; it is never a
startup prerequisite. It uses a lazily created, isolated one-thread pool and
may retry one failed import on a later interaction without occupying still
preparation lanes. QRhi/context creation and GPU resource allocation remain on
the active Detail surface. Windows reveal waits for the additional QRhi
submission heuristic, but that wait is bounded and may fail open only after the
matching current-generation media content was already submitted.
Every still, native-video, and adjusted-video transition suppresses media draws
by generation before exposing its QRhi surface. Suppressed renders submit an
opaque clear frame while preserving still residency; only installation of
matching-generation content may resume media drawing. Media-specific overlays
remain suppressed until that generation reaches its reveal terminal.
When Live Motion ends, the still re-enters the image reveal path with the
owning Detail transaction's generation. A viewport LOD decoded during replay
may supply that still once its asset and source identity match the transaction.
The reveal waits for the matching frame submission and any platform barrier
before releasing the cover and restoring the overlays for that generation.
After `VideoArea.begin_load()` suppresses both video renderers, the active
surface is explicitly updated under the Detail cover so its retained backing
texture is replaced by the opaque clear frame before decode completes. Video
suppression is released only after the new frame's GPU upload and draw are
recorded successfully. Upload failure keeps the retryable CPU frame and submits
only the opaque clear surface.
If asynchronous presentation preparation switches native/adjusted renderers,
the newly active renderer submits its own suppressed clear frame before any new
content is installed.
The pre-show hierarchy is part of shell construction: failure is terminal and
non-recoverable for that process. Startup-generation retry applies only after a
valid visible shell exists; it must not claim to reconstruct the native
hierarchy after `QMenuBar` has already created the top-level handle.

Keep imports above `firstPainted` narrow: importing `iPhoto.gui.main` or
`MainWindow` must not load NumPy, QtMultimedia, People/Pets AI, map rendering,
asset-import services, edit-session models, or `DesktopCoordinatorRuntime`.
Startup-reachable package convenience exports use lazy `__getattr__` where
needed; optional workflow imports belong at their use site. Preserve public
names and test patch targets when changing this loading boundary. The focused
contract is `tests/gui/test_startup_import_boundary.py`.

## Layer Boundaries

### Domain

`domain/` owns dataclasses, value objects, query models, and pure domain
services. It must not import Qt, SQLite, filesystem I/O adapters, ExifTool,
FFmpeg, GUI helpers, or runtime singletons.

### Application

`application/` owns workflow use cases, application services, DTOs, queries,
events, and port protocols. Application code depends on ports and domain values.
It must not import GUI modules, concrete persistence modules, Qt workers,
widgets, or process-wide repository singletons.

`LibrarySession.recognition_edits` owns explicit single-detection reassignment,
pending-candidate identity merge, and identity rename requests from Detail.
Requests capture the asset, native detection reference, and expected identity
state. Rename requests also carry the normalized name observed when the editor
opened. The service re-reads annotations under the shared recognition mutation
lease and uses that name as a compare-and-set guard before dispatching through
the existing People/Pets services and journal. Inline naming and Info Panel
share the same reassignment operation.

The inline selection policy lives in `domain/recognition_edits.py`. Only an
independent, non-manual `candidate` identity is merged as a whole. Manual,
unassigned, `eligible`, confirmed, redirected, and legacy annotations are edited
one detection at a time. Typed text remains an explicit identity rename, and
selecting the current identity is a no-op. Single-detection assignments override
identity redirects when reading both automatic and manual annotations; moving
back to the native kind clears that override as part of recoverable state sync.
Source display names may fill a missing canonical name only when source and
effective identity are the same. Move and delete runtime commits retain any
cleared assignment target so recovery can refresh only groups containing the
native identities or the previous target; legacy commits without this metadata
retain the full-refresh fallback.
Targeted group lookup expands every native or assignment identity through the
durable redirect map, so mutations of source detections also refresh groups that
were remapped to their canonical People/Pets identities.

Current public boundary names include:

| Port | Responsibility |
| --- | --- |
| `AlbumRepositoryPort` | Folder-local album manifest read/write without exposing legacy shims upstream. |
| `AssetRepositoryPort` | Asset query, count, scan merge, state update, and transaction semantics for the current library store. |
| `AssetFavoriteQueryPort` | Favorite-state reads through a session-owned query surface. |
| `AssetStateServicePort` | Durable asset-state commands such as favorite toggles. |
| `EditServicePort` | Session-scoped edit sidecar and render-state surface. |
| `EditSidecarPort` | `.ipo` read/write and edit state persistence. |
| `LibraryStateRepositoryPort` | Durable library user-state boundary for favorites, hidden/trash, pinned/order, and related state. |
| `LocationAssetServicePort` | Session-bound geotagged asset queries. |
| `LocationAssignmentRepositoryPort` | Atomic local location assignment and durable original-file write job creation. |
| `LocationMetadataPort` | Explicit location assignment metadata write/read-back boundary. |
| `MediaScannerPort` | Media discovery and normalized scan candidates without persistence ownership. |
| `MetadataReaderPort` | Image/video metadata reads. |
| `MetadataWriterPort` | Explicit best-effort metadata writes such as Assign Location GPS write-back. |
| `MapInteractionServicePort` | Marker-click and map interaction semantics. |
| `MapRuntimePort` | Maps extension availability and runtime adapter selection. |
| `PeopleAssetRepositoryPort` | Asset-index reads and face-status updates used by the People bounded context. |
| `PeopleIndexPort` | People scan candidate enqueue, snapshot commit, and People/group queries. |
| `PetAssetRepositoryPort` | Asset-index reads plus `pet_status` updates/counts used by the Pets bounded context. |
| `PetIndexPort` | Pets candidate enqueue and rebuildable snapshot commit boundary. |
| `PinnedStateRepositoryPort` | Pinned sidebar state persistence across libraries. |
| `TaskSchedulerPort` | Background task submission and cancellation boundary. |
| `ThumbnailRendererPort` | Thumbnail/preview generation without GUI ownership. |

### Recognition Coordination

People and Pets share the lazy, worker-owned policy in
`recognition/onnx_runtime.py`: capability candidates are confirmed by session
initialization, each model owns its own session, and recognized provider/device
failures receive at most one CPU recovery. Model/input failures never trigger
device recovery. Session pools use sequential execution, at most two intra-op
threads per worker (one on small CPUs), one inter-op thread, and no idle
spinning. Face/Pet workers retain their existing gate, priority, batches and
cancellation; each releases its runtime in `finally`, including failed scans
and library switching. No ONNX import or model initialization occurs on binding.

An exhausted provider recovery or native inference runtime failure terminates
only the owning scan worker. Explicit allocation exhaustion (`MemoryError`,
including subclasses, and `OSError` with `ENOMEM`) is a runtime failure, including
in inference preprocessing/postprocessing; it does not trigger a device retry.
Shared runtime/model errors must retain their
typed category through the People/Pets wrappers and pipelines; they must never
be returned as an individual asset's `error`. A model contract failure pauses
the worker and uses model recovery where repairable. Unfinished batches keep
their original `pending`/`retry` state and do not enter the IndexCoordinator's
failure journal or consume an asset retry. A fresh worker/session can resume
that persisted work. Image/path/decode failures retain the existing individual
asset retry policy.

Default distributions use one CPU `onnxruntime` wheel. Separate CUDA, DirectML
and OpenVINO extras/build profiles replace that wheel in isolated environments;
they are never installed alongside it. macOS defaults to CPU because the tested
DINOv2 CoreML partition path was slower. CoreML remains explicitly selectable
through `IPHOTO_RECOGNITION_PROVIDERS` and is used only when its wheel
advertises it and initialization succeeds. Intel Mac uses the 1.23 wheel
series. See the [ONNX validation and release protocol](requirements/UNIFIED_ONNX_RUNTIME_VALIDATION.md).

`LibrarySession.recognition_queries`, `recognition_merges`, and
`recognition_edits` compose reads and identity workflows across People and Pets.
Each context retains ownership of its own detections, embeddings, canonical
records, and runtime snapshot. Mixed groups and cross-kind redirects are durable
coordination state in the People state repository, not shared detection tables.
People, Pets, and cross-kind merge/redirect services must reject identities
whose hidden states differ, even when a caller bypasses the UI guard.

Users control identity membership. Species is internal recognition metadata,
not a user-facing identity category, control, or confirmation requirement. It
must not restrict merging, assigning or moving detections, or naming identities.
Species, similarity, embedding model/version/dimension,
and generation may guide automatic inference; they must never reject or undo a
saved user assignment. Identity record construction accepts mixed members by
default. Exact durable keys and merge redirects take precedence over automatic
compatibility checks during consolidation, rescans, snapshot rebuilds, and
recovery. Profile arithmetic uses a comparable vector subset without dropping
other members from identity counts or cover selection. Mixed composition is
normal and produces no warning or routine preservation notice. Same-asset
conflicts, hidden-state protection, reference integrity, and transaction/recovery
guards remain binding; malformed model inputs and persistence failures retain
their error handling.

Manual face submissions preserve the current media and its Detail render
transaction. Annotation-only events update Info avatars and face overlays by
detection identity without reloading an unchanged identity gallery. Membership
refreshes preserve the path/asset selection anchor through asynchronous window
loading. GUI submission callbacks are bound to their library generation and
source media; a late completion cannot replace a newer media's presentation.
A manual annotation can keep its circle and name visible on the current media
without changing the global face-name preference. Leaving that media clears
this temporary display state.

The dashboard stores one shared card order in `face_state.db` in
`identity_card_orders`, keyed by identity kind and ID. The default layout
interleaves cards by photo count while preserving the relative People order from
existing libraries. The first shared save incorporates ranks from
`person_card_orders` for people outside the current view, including hidden people.
Reads of a partially saved shared order recover omitted People ranks from the
same legacy table. A reorder updates the visible order atomically and retains
slots already saved for identities outside the view. An identity merge keeps the
target's saved slot or transfers the source's slot when the target has no saved
position.

Pinned People, Pets and groups resolve membership through the active session.
Empty media and missing runtime projections never automatically revoke a pin.
Clicking a pin validates its media on a worker against current index revisions
and actual files, including all paths sharing a content-derived asset ID. A
confirmed empty result asks whether to keep or remove the pin, with Keep as the
default. Keeping it opens an empty selection and asks again on the next empty
click. Removal is revalidated after confirmation and only unpins the entry.
Unavailable libraries, incomplete index moves and read errors are unknown, not
empty; they preserve pins and the last confirmed dashboard. Merge redirects and
explicit group disbanding retain their existing semantics.
Pin availability and its post-confirmation recheck require complete People and
Pets projections and no unfinished recognition journal head. Membership and
source completeness are read under the shared lease; incomplete or busy reads
return `unknown`. Filesystem presence checks run outside that lease, followed by
a fresh completeness/membership check so edits and shutdown do not wait on IO.
A restore table's existence, nonempty runtime or cached empty
group is not completeness evidence. Group availability computes current member
intersection rather than trusting a cache produced during partial recovery.
Historical fallback data remains usable for presentation, and an empty unfilled
restore table cannot obscure existing native observations. Partial group reads
do not replace caches containing durable cover choices. Background projection
preparation stays outside the authoritative read scope; interactive writes
receive busy while membership SQL holds the lease.

People, Pets and group dashboard cards require at least one active indexed media
asset; group cards require a common active asset. This presentation filter never
sets a user's hidden flag or removes identities from naming/assignment choices.
People card and group covers exclude missing or Recently Deleted source assets,
even when their cached crops remain available. A person uses another active face
crop from the same identity, or an empty cover when none remains. This read-time
fallback preserves durable cover choices and identity membership for restore and
snapshot rebuilds. Cover candidates and asset counts share effective annotation
membership, including durable assignments and cross-kind redirects; a source
record's original person ID does not restrict its target identity's covers.
Asset IDs derived from media content can be shared by multiple paths. Lookups
by ID prefer an active copy over a deleted duplicate, retaining deleted-only IDs
for restore and status bookkeeping.
Completed asset moves invalidate dashboard snapshots and refresh existing cards
without activating recognition scans. Queued dashboard results and failures from
older index versions cannot replace cards or consume pending refreshes.

Each context's state database also stores indexed `restore_*` projections of
its last committed native records, `recognition_restore_assets` completion
markers (including successful empty detections), and referenced crop geometry.
Fact replacement scopes, successful automatic completion, and completion
revocation are independent inputs. Empty replacement scopes do not mean a full
backfill. Manual annotations, identity changes, existing detections and stale
observations never establish automatic completion. Completion records carry an
explicit evidence version; ambiguous pre-version records retain their facts but
cannot bypass recognition. Pets completion also records the detector pipeline
target, so a detector migration invalidates reuse without erasing identities.
Retry/failed batches and embedding retirement revoke affected completion while
preserving valid historical user membership and covers. An explicit retirement
scope removes saved facts even when the native asset now has zero detections.
Pets retains detector/clustering metadata, embedding generations and unfinished
consolidation/migration metadata as well. These are native People/Pets facts,
not shared detection tables. Initial migration reads assets in bounded batches;
incremental Pet commits only copy affected asset scopes using the existing
runtime/state connections. Bulk backfill and projection replay run on the feature
reader rather than GUI binding, yield busy to interactive admission, and check
library cancellation between batches. Closing a session cancels both contexts
before waiting for the shared lease; interrupted preparation remains journaled
for the next session. The shared mutation lease and recovery journal guard
native projection reconstruction; state synchronization persists restore facts
before marking the original mutation synced. Rejected detections and current
assignment/redirect state remain authoritative. Crops referenced by restore
records or durable covers remain protected by candidate-based cleanup.

Returning unchanged media reuses the saved completion and original identities,
including after restart or runtime snapshot removal. In-app Restore and external
reappearance use the same content-ID rule; a filename alone cannot restore an
identity. Recognition scan replacement is scoped to content IDs: reusing a path
for different media preserves the former content's native facts and completion
for a later return. A returning ID can reuse its saved completion even when the
destination path still indexes another ID. Scan merge preserves a now-active
copy's committed recognition status rather than applying an earlier restore
marker over a concurrent retry or reset. Dashboard refresh is requested
immediately after committed asset availability changes, without the regular
500 ms debounce, recognition models, or a whole-library scan. Missing crops
initially use placeholders and are rebuilt on the cover worker from saved
geometry. Crop repair verifies the source content ID and rejects source changes
during decode or crop publication, trying another indexed copy when available.
A restored active pinned gallery also refreshes without reopening its entry.
Navigation subscribes to asset availability as soon as a pin opens, independently
of the lazy People/Info surfaces, and detaches on session changes and shutdown.
Legacy assets lacking trusted automatic completion evidence retain the existing
pending/worker activation policy.

Runtime projection readiness is an explicit versioned marker written only after
complete replay/backfill. Neither a detection nor an ordinary runtime commit
marker proves readiness. Recognition mutation admission and journal recovery
check both contexts, including a context not yet bound by the session. A pending
projection journal head must also finalize on the background reader, even if its
native replay has already committed. Desktop foreground reads use the durable
fallback; they cannot perform bulk replay. The same cached repository may retry
preparation on a background reader. Headless sessions explicitly allow foreground
preparation. Unbound helpers may read fallback rows but cannot replay a nonempty
projection outside the session lease/journal.
Public Pet metadata and consolidation-preparation writers use the same lease
and readiness gate, preventing an empty native cache from replacing saved model
metadata. A scan worker waits off the GUI thread before detector migration when
projection preparation is still pending, and can cancel without resetting rows.

Durable, bounded operation receipts commit with facts and completion before the
native sync acknowledgment. They reconstruct native commit bookkeeping after
cache loss, allowing unfinished journal operations to recover forward. If both
an unsynced native commit and its unpersisted batch are lost, the journal retains
explicit retirement and revokes completion; only the affected assets return to
pending/retry. Initial upgrade also reconciles retained explicit native mutation
scopes before replay, repairing v1 snapshots with acknowledged retirements.

Restore history is library-scoped and does not expire merely because media is
deleted, removed from the library or missing from a runtime snapshot.
Index-update failures retain uncertainty for the affected asset IDs without
freezing unrelated identities' successful restores. Availability observers are
library-scoped across repository reopenings. If an original file has returned
before its index row is committed, advisory native/restore paths yield unknown
rather than an empty-pin confirmation.

Recognition writes use the session's shared `recognition_mutations` coordinator.
Its library-wide mutation lease covers admission through apply/finalize; existing
state guards and recovery handlers must not be bypassed. The coordinator owns
`.iPhoto/recognition/operations.db`, a durable operation journal and event outbox.
Unfinished operations and pending event dispatch survive session restarts and
snapshot rebuilds. Delivery is at-least-once, using stable event ids; recovery
must retain this behavior rather than assuming a published event cannot replay.
People scan commits persist the affected asset and identity IDs with the
runtime snapshot, including assignments changed outside the current batch.
Live delivery and recovery replay use the same change set.
Writers and recovery handlers acquire the same cross-process lease before
inspecting unfinished work. A second process can retry after the owner exits
or finishes the operation. Background People scans retain detected batches
while waiting for the lease, and skip assets that another owner already finished.
Asset-level failures use the same lease and journal. The asset index accepts a
failure transition only from its expected pending or retry state. Cancelling
or aborting the batch leaves individual assets eligible for a later scan.

### Large Library Query And Scan Contracts

Large-library browsing is part of the current production architecture, not a
future side design. The active query path is SQL-first and windowed:

- `CollectionQuery`, `PageCursor`, `PageResult`, and `WindowResult` describe
  collection intent, keyset pages, and bounded viewport windows.
- `LibraryAssetQueryService` converts supported `AssetQuery` reads to
  repository-backed collection SQL for All Photos, albums, favorites, videos,
  maps/GPS, media type, and date filters.
- `GalleryCollectionStore` treats `asset_at()` as cache-only and loads bounded
  windows asynchronously through `GalleryWindowLoader` and
  `read_gallery_asset_window()`; direct row lookup uses `find_row_by_path()`
  rather than scanning the model. Loaded chunks are merged into a bounded
  sparse cache, and stale generation/revision results are discarded.
- SQL windows read rows, count, and both revisions from one SQLite read
  transaction. `collection_revision` orders asynchronous results.
  `order_revision` tracks changes that can affect membership, ordering, or
  identity. Counts and keyset anchors can be reused across content-only writes.
- Gallery SQL has two narrow projections in addition to the general collection
  window. `read_gallery_collection_windows()` returns tile-rendering fields
  for disjoint ranges in one snapshot. The count-free
  `read_thumbnail_hint_window()` returns paths, existing full-thumbnail keys,
  and thumbnail readiness and revision fields.
- The loader resolves offscreen asset positions and pending move offsets
  against the window's order revision on a worker. Position lookups return
  identities for requested paths. A revision mismatch requires a fresh
  snapshot before those positions can be applied.
- `AssetViewportDemand` is the per-surface contract between scrolling, sparse row
  loading, and thumbnail scheduling. Gallery and Filmstrip keep independent
  generations, visible rows, full-thumbnail guards, speculative work, display
  buckets, and micro-thumbnail warm ranges.
- Active surface demands are leases. Sparse row windows may be disjoint, while
  the global micro cache remains bounded. Gallery and Filmstrip both resolve to
  one canonical 512px full-thumbnail key, so their independent leases share the
  same L1 QPixmap and L2 artifact. Hiding a surface suspends its viewport publishers
  and releases only its exclusive pins and queued work. Late viewport query results
  for a released surface are discarded.
- Filmstrip keeps visible and two-screen full-thumbnail guard demand at 512px,
  but does not add far-speculative full work. Gallery retains its wider
  full-prefetch policy, and Filmstrip micro warm-up remains unchanged.
- Delegates consume one `GalleryTileSnapshot` through `TILE_SNAPSHOT`. A paint
  miss must remain memory-only; it schedules bounded background work and paints
  an available micro thumbnail or placeholder instead of reading SQLite or L2.
- Normal gallery collections default to `thumbnail_state='ready'` and require a
  non-empty `thumb_cache_key`; stale, pending, failed, or old no-key rows are
  repair/backfill candidates, not visible media grid rows.
- A verified ready thumbnail can stay drawable during replacement. The index
  keeps its key and preview and records `thumb_refresh_pending` until a render
  for the desired revision succeeds. A row without a usable thumbnail follows
  the normal repair path.
- Scan publishing uses `ScanBatchCommitted`, split into small ready-row batches
  after DB commit. Production code must not restore the old `scanChunkReady`
  transport for real-time UI updates.
- `scan_jobs` and `scan_events` persist job state, stage changes, batch commit
  metadata, and stage timing for scan observability.

### Infrastructure

`infrastructure/` owns concrete adapters: SQLite-backed state, manifest and
sidecar persistence, ExifTool/FFmpeg wrappers, filesystem scanners, thumbnail
caches/renderers, maps runtime discovery, and supporting runtime services. It
implements application ports and may depend on domain values. It must not import
GUI modules or own product workflow decisions.

Map component installation is process-scoped: `RuntimeContext.map_extensions`
lazily composes `MapExtensionService` with `MapExtensionPort`. The infrastructure
installer owns network/archive/filesystem operations; the Qt worker transports
progress, typed errors and results. Map pages defer surface construction and
InfoPanel waits for the same background preparation before probing session map
capabilities. An installation that is only staged returns `pending_restart`;
it is never presented as already activated. The package directory remains a
read-only fallback, separate from the managed write target.

Both map and recognition installation are process-scoped and available without
an active library. Infrastructure owns archive verification, private staging,
extraction, promotion, and locking; Qt adapters transport cancellation, progress,
and typed results. Shutdown cancels active acquisition and suppresses late UI
and recognition-resume callbacks. A successful process-wide installation may
serve the current library, but worker resumption must recheck the current
binding and its recognition activation gate. Stale model-failure notifications
must not open recovery UI for a superseded library.
See the [shared recognition installation contract](#recognition-extension-installation)
and the [map installation guide](misc/MAP_EXTENSION_INSTALLATION.md).

### GUI

`gui/` owns PySide6 presentation: views, widgets, controllers, viewmodels,
coordinators, menus, shortcuts, Qt workers, and signal adapters. GUI code calls
session/application surfaces and does not directly write durable state or call
concrete repository singletons.

The static media pipeline is a GUI/rendering boundary rather than an application
workflow service. `DetailRenderCoordinator` owns the active still/video
transaction and its single terminal state. `DetailStillRequestScheduler`
deduplicates one source revision and decode level, while platform decoders
produce detached neutral RGBA8888/sRGB surfaces. `PhotoRenderSessionHandle`
shares the current source texture, available LODs, `ColorStats`, and immutable
`EditRenderState` between Detail and Edit. Sidecar persistence still enters
through the session edit surface; it does not become part of the neutral source
cache key.

User-visible GUI text goes through the Qt translation boundary. New strings
should use `iPhoto.gui.i18n.tr(context, source_text)` or
`QCoreApplication.translate(...)` with a stable context. Long-lived widgets
refresh translated labels through `retranslate_ui()`; the main window wires
`TranslationManager.languageChanged` to `retranslate_ui_tree()` so runtime
language switches update menus, tooltips, pages, and status text without
rebuilding the active library session. Business logic must use stable command
ids, node types, callbacks, or `QAction.data()` rather than translated labels.

Bundled i18n resources live in `src/iPhoto/resources/i18n/`:

| Resource | Responsibility |
| --- | --- |
| `languages.json` | Advertises supported UI language choices and Qt locales. |
| `iPhoto_de.ts` / `iPhoto_zh_CN.ts` | Qt Linguist source translations. |
| `iPhoto_de.qm` / `iPhoto_zh_CN.qm` | Compiled translators loaded at runtime. |

Package data includes `.ts` and `.qm` files so editable installs and packaged
builds can load the same resources.

### Library Runtime

`library/` contains the production runtime controller, album tree/watch shells,
scan coordination, and trash/filesystem orchestration bound to session services.
It is not a legacy manager facade.

### Bounded Contexts

- `people/`: optional face detection/clustering runtime, People repositories,
  stable People state, manual faces, groups, covers, and People service API.
  See the [People runtime](misc/PEOPLE_RECOGNITION_RUNTIME.md).
- `pets/`: optional YOLOX/DINOv2 detection and identity clustering runtime,
  rebuildable pet repository, durable pet state, and session-bound Pet service.
  The People & Pets dashboard composes both services without merging their
  runtime tables. See [`docs/misc/PETS_RECOGNITION_RUNTIME.md`](misc/PETS_RECOGNITION_RUNTIME.md).
- `src/maps`: optional offline map runtime, tile parsing, OBF/native
  widget/helper integration, search, and map rendering internals. GUI map
  views construct concrete map widgets through `map_widget_factory`.
- `core/`: editing math, filters, geometry, export transforms, raw loading, and
  Live Photo pairing rules.
- `cache/index_store/`: current global SQLite index implementation used behind
  repository/session surfaces, not a public GUI/application shortcut.

## Persistence Model

Each library root owns a `.iPhoto/` workspace.

| Path | Ownership |
| --- | --- |
| `.iPhoto/global_index.db` | Authoritative SQLite asset rows and repository-backed user state; also owns pagination, Live Photo roles, independent `face_status`/`pet_status`, scan jobs/events, and durable `metadata_write_jobs`. |
| `.iPhoto/startup-migration.json` / `.iPhoto/global_index.db.migration-*.bak` | Interrupted schema-upgrade state and validated safety backup; retain recovery evidence until successful migration/cleanup. |
| `.iPhoto/links.json` | Derived Live Photo compatibility materialization; repository/session Live Photo role state remains authoritative for runtime behavior. |
| `.iPhoto/cache/thumbs/` | Rebuildable thumbnail cache. |
| `.iPhoto/cache/detail-surfaces/v3/` | SQLite-indexed, rebuildable neutral RGBA8/sRGB Detail surfaces keyed by source identity, decoder contract, orientation, and LOD; trusted hits validate indexed header/stat metadata without scanning the full payload, and sidecar revision is excluded. |
| `.iPhoto/faces/face_index.db` | Rebuildable People runtime snapshot. |
| `.iPhoto/faces/face_state.db` | Durable People names, covers, hidden flags, manual faces, groups and their order, and group asset caches with custom covers. Also stores shared identity card order, cross-kind identity coordination, and native restore facts/completion/crop geometry. |
| `.iPhoto/faces/thumbnails/` | Cropped face thumbnails; preserve durable cover and manual-face references when rebuilding or cleaning up. |
| `.iPhoto/pets/pet_index.db` | Rebuildable Pets detections and clustered pet records. |
| `.iPhoto/pets/pet_state.db` | Durable Pets profiles, names, covers, hidden flags, rejected keys, merge redirects, native restore facts/completion/crop geometry, and recognition pipeline/migration metadata. |
| `.iPhoto/pets/thumbnails/` | Cropped pet thumbnails; after a successful commit, prune only displaced candidates unreferenced by runtime detections or durable covers. Never sweep in-flight crops. |
| `.iPhoto/recognition/operations.db` | Durable recognition mutation journal and event outbox; unfinished recovery and pending dispatch must survive restarts and runtime snapshot rebuilds. |
| `.iPhoto/recognition/operations.lock` | Writers and recovery handlers hold an operating-system file lock for the duration of a recognition mutation. Process exit releases the lock. |
| `.ipo` sidecars | Durable non-destructive edit instructions next to source media. |
| `.iphoto.album.json` / `.iPhoto/manifest.json` | Folder-local album metadata formats. |
| `.iphoto.album` | Legacy album marker compatibility file. |
| `.iPhoto/manifest.bak/` | Manifest/links backup area. |
| `.iPhoto/locks/` | File-level locks for JSON sidecars. |

Sidebar pins for albums, people, pets, and groups live in `settings.json` under
`pinned_items_by_library`, keyed by resolved library root. Sidebar aliases are
stored with the pin.

Scan facts and some user state share the same SQLite file, but repository APIs
and merge behavior must maintain the logical boundary: scans may rebuild facts
and must not implicitly delete durable choices.

### Album Names And Compatibility

Album naming is part of folder discovery and persistence, independent of the
presentation entry point.

#### Filesystem case stability

`.iPhoto` (`WORK_DIR_NAME`) is the canonical runtime work-directory spelling for
new libraries on every platform.

Linux filesystems are case-sensitive, so a directory rename that only changes
letter case is a real path migration, not a harmless spelling cleanup. Treat
lowercase `.iphoto` as a legacy-compatible alias only: code may read and exclude
it when it already exists, but new libraries must create `.iPhoto`.

Do not change managed library names such as `.iPhoto`, `.iphoto`,
`.iphoto.album.json`, or `.iPhoto/manifest.json` by case alone unless the
change includes an explicit migration plan, compatibility reads for existing
libraries, and focused tests on a case-sensitive filesystem.

#### Reserved album directories

Album creation and rename flows must reject directory names reserved for
internal library infrastructure. Today the reserved names are:

- `.iPhoto` and legacy `.iphoto` case variants
- `.Trash`
- `exported`

These names are intentionally hidden by the library scan layer and therefore
must never be accepted as user album names. If a create/rename flow allows one
of them, the album can appear to "disappear" because the directory still exists
on disk but is filtered out of the visible album tree/dashboard.

Implementation rules:

- Keep the validation in the library layer so every entry point stays aligned
  (`album dashboard`, sidebar menus, and any future CLI/API path).
- Keep the reserved-name list in a single shared source of truth used by both
  name validation and album discovery.
- Raise a normal `LibraryError` path such as `AlbumOperationError` with a clear
  user-facing message; UI surfaces should only display the warning and should
  not duplicate the rule locally.
- Add regression coverage when touching album naming logic:
  library tests should verify reserved names are rejected and existing albums
  remain listed, while UI tests should verify reserved-name rename attempts show
  a warning instead of removing the album from the dashboard.

## Core Flows

### Library Startup

```mermaid
sequenceDiagram
    participant UI as GUI Shell
    participant Paint as First Paint
    participant Runtime as RuntimeContext
    participant Feature as Feature Bundles
    participant Coordinator as DesktopCoordinatorRuntime
    participant Probe as Library Probe Helper
    participant Session as LibrarySession
    participant Infra as Infrastructure

    UI->>Runtime: create(defer_startup=True)
    UI->>UI: prepare final-parent native QRhi hierarchy
    UI->>UI: show lightweight window shell
    UI-->>Paint: firstPainted
    Paint->>Feature: preload modules and complete non-native Detail features
    Feature->>Coordinator: construct, bind, and start
    Coordinator->>Probe: request saved-library preparation
    Probe->>Infra: prepare/recover schema off the GUI thread
    Probe-->>Coordinator: prepared library + identity credential
    Coordinator->>Runtime: commit current validated preparation
    Runtime->>Session: consume credential and create library-scoped session
    Session->>Infra: bind SQLite/cache/people/pets/maps/edit adapters
    Runtime-->>Coordinator: commit validated library and bind session surfaces
    Coordinator->>Coordinator: select and warm first Gallery window
    Coordinator->>Runtime: schedule deferred metadata scan as idle work
```

Headless callers do not use the paint boundary; they create the same
library-scoped session directly. Scan workers, geocoding, People/Pets AI, Qt
Multimedia, and Maps rendering remain demand-loaded by their owning workflow.
The GUI delays the saved-library metadata scan until the first gallery warm-up
signals readiness, with a bounded timer fallback so an empty or failed gallery
cannot suppress scanning indefinitely.

### Library Preparation And Schema Recovery

Desktop library preparation uses the killable helper in
`bootstrap/library_probe.py`; schema creation, versioned migration, and bounded
album discovery must not block the GUI thread. The controller has separate
probe and migration timeouts and rejects cancelled or superseded results.
Headless entry points may prepare synchronously outside the GUI.
Direct repository opens share the helper's backup and recovery workflow.
Schema preparation serializes upgrades and recovery through an operating-system
lock on `.iPhoto/startup-migration.lock`.

The helper selects the library's existing work directory, including the legacy
`.iphoto` spelling, and checks the latest full-library scan for completion.
Manual library selection and opening an album outside the active library use
the same helper as startup. Each selection supersedes the earlier request and
waits for a retired child to release its migration lock. The existing session
stays active during preparation. The commit checks the request, library epoch,
and database credential before unbinding the active library.

- Opening a current schema must not repeat full-table repair/backfill. Schema
  changes use versioned migrations and explicit upgrade tests.
- Versioned upgrades of an existing older index create an online SQLite backup
  and atomic migration-state record before migration. Use the SQLite backup API
  so committed WAL content is included; copying the main DB file is insufficient.
- The tested compatible, complete unversioned-schema adoption path is a
  transactionally revalidated fast path without a new backup. Do not extend it
  to unrecognized schemas or use it to bypass migration recovery.
- Interrupted upgrades resume or restore a validated backup. Failed recovery
  preserves evidence; a newer schema is rejected with `future_schema`, never
  reset or downgraded. Cleanup failure remains a warning with recoverable state.
- Prepared-library credentials capture root, database identity, and schema
  version. Validate them at commit and consume the validated capability once;
  reject replaced/changed databases, including schema changes still in WAL.

The implementation contracts are covered by
`tests/application/test_library_probe.py` and
`tests/application/test_runtime_context.py`. Native retries, switching libraries,
and shutdown also follow the
[startup manual matrix](requirements/STARTUP_MANUAL_VALIDATION_MATRIX.md).

### Open Collection

```mermaid
sequenceDiagram
    participant Grid as Gallery Grid
    participant Demand as Demand Coordinator
    participant Store as Sparse Collection Store
    participant Loader as Window/Hint Loaders
    participant Query as Asset Query Surface
    participant Repo as AssetRepositoryPort

    Grid->>Demand: surface + viewport + intent + generation
    Demand->>Store: disjoint visible and micro-warm ranges
    Store->>Loader: bounded async requests
    Loader->>Query: gallery window / thumbnail hints
    Query->>Repo: narrow SQL projections
    Repo-->>Loader: rows + count + collection/order revisions
    Loader-->>Store: generation-tagged results
    Store-->>Grid: merged snapshots + local row updates
```

GUI viewmodels may cache window/selection state, but repository/session surfaces
remain the source of truth for persisted asset state. Explicit detail-view row
loads are retained independently from newer viewport generations so navigation
does not lose an in-flight target.

### Gallery To Detail/Edit Rendering

```mermaid
sequenceDiagram
    participant Gallery as Gallery
    participant Tx as DetailRenderCoordinator
    participant Scheduler as Still Request Scheduler
    participant Cache as Surface Cache
    participant Decoder as Platform Decoder
    participant GPU as Texture Residency
    participant Edit as Detail/Edit Session

    Gallery->>Tx: begin immutable transaction
    Tx->>Scheduler: viewport/DPR/geometry request
    Scheduler->>Scheduler: deduplicate or promote same key
    Scheduler->>Cache: memory then disk lookup
    alt cache miss
        Cache->>Decoder: viewport-aware decode
        Decoder-->>Cache: detached neutral surface
        Cache->>Cache: async versioned write
    end
    Cache-->>GPU: decoded or cached surface
    GPU->>GPU: reuse key or upload without initial mipmaps
    GPU-->>Tx: actual draw presented
    Tx-->>Edit: shared PhotoRenderSessionHandle
    Edit->>GPU: immutable shader-state updates
```

`DetailDecodeKey` contains asset/source revision, orientation, and decode level;
it intentionally excludes `.ipo` revision. Initial quality is selected from
physical viewport demand rather than full sensor dimensions. Zoom, crop,
rotation, or perspective may request a higher LOD, but the prior texture stays
visible until the replacement is drawn. Current/previous/next GPU residency is
bounded by both three textures and 192MB. Initial uploads do not generate
mipmaps. Source changes invalidate neutral surfaces and textures; sidecar changes
replace render state only.
The GPU still-residency limit is not a total process RSS bound: CPU/mmap,
RenderSession references, upload staging, and RAW intermediate allocations have
separate ownership. Unified accounting remains tracked in
[TD-890-02](technical-debt/PR_890.md).

Media preview defaults to QRhi/Metal on macOS and QRhi/OpenGL on Windows and
Linux. Windows D3D11 remains an explicit Detail-only experiment with unsupported
GPU Maps combinations; follow the
[Windows QRhi support matrix](misc/WINDOWS_D3D11_QRHI_STATUS.md) before changing
backend support. OpenGL Maps retain the `QOpenGLWindow + createWindowContainer()`
surface where required to avoid transparent-window composition issues; native
OsmAnd widget/helper selection stays in runtime adapters and widget factories.

Long-press video and Live Photo preview uses a separate player/window and the
same video presentation transaction values as Detail. Gallery snapshots only
cached row data; session `media_preparation` resolves motion pairing, versioned
container facts and the still-associated edit sidecar on workers. Source cache
keys include file size, mtime/ctime and device/inode identity. Edit versions never invalidate neutral source facts.
Live Photo lookups match the still's library-relative path and asset ID together
so identical stills in separate albums retain their own motion partners.
All preparation routes recheck the full source identity, current motion pairing
and edit sidecar revision after the edit read and before delivery.
Probing, PyAV frame extraction and edited video export prefer the default
playable video track and skip attached cover art.
The opening animation uses cached video dimensions and rotation when available.
Square Gallery thumbnails supply the placeholder pixels independently of its size.
The first eligible decoder frame confirms the popup's display size.
When ffprobe cannot inspect the source, bundled PyAV can read the track and its
display matrix from the first decoded frame on the same worker. Preview still
requires verified orientation. Detail retains its Qt-frame fallback if both
probes fail.
Windows scan workers can publish facts from their existing FFprobe result into a
bounded process-local cache. The normal preview probe consumes these facts only
after matching the canonical path and full file identity. Older index rows still
provide layout hints and receive on-demand metadata preparation. The scan does
not publish new media payloads or widen Gallery projections.

The preview chooses GPU first, with native-video rendering for simple media and
adjusted rendering where edits require it. macOS retains its single adjusted
surface and rebuilds an independent popup shell for profile transitions. Each
popup prepares final QRhi parents before its own native show; MainWindow's
pre-show contract is unchanged. Mouse press creates the preview transaction and
starts a worker residency check. Network volumes, recall entries and dataless
files defer probing and player creation until the gesture is confirmed.
Confirmed previews and Detail use ordinary probing for these sources. Both
the original path and its resolved target must qualify for local fast opening.
Cancellation drops deferred work. On native Windows OpenGL, a resolved local
file identity can open the same hidden Qt Multimedia session while the worker
continues probing and loading edits. Live Photo resolves the motion asset through
the session and keeps the still's edit sidecar. Both `LoadedMedia` and prepared
state must arrive before a worker rechecks the file, pairing and sidecar versions.
The widget commits state after this recheck and positions a trimmed source once.
A verified natural zero start can omit the initial seek. Frames wholly outside
the trim range are rejected, and the first eligible frame pauses speculative playback.
Confirmation promotes that same source/sink generation rather than
loading it again. The retained frame stays paused through the thumbnail animation
and resumes when the GPU handoff reveals it. Raster compatibility waits until
the animation ends to start its playback. Speculative cancellation retires
delivery immediately. On a short click, a stopped Qt player still loading its
source keeps its sink until loading finishes or fails. The controller admits
no further speculative player while this pair drains. A confirmed hold can
still start normally. Library changes, file mutations and shutdown drain the
pair synchronously. Confirmed
release retains the existing 150 ms close delay. Cached source-revision changes,
invalidation of the pressed row, model resets, library epochs and session
replacement retire the request.

For local standalone MOV/MP4 on macOS and Windows with Qt FFmpeg, preview and
Detail share the session's original-video opening policy. A worker walks at most
256 ISO BMFF box headers and seeks over media data, including for a tail index.
A first audio chunk more than 64 KiB beyond the video start and beyond its first
sample qualifies for further validation. The versioned header cache keeps this
decision separate from full stream probes. Indexed facts or an FFprobe header
must establish a single self-describing SDR AVC/HEVC track, PCM/AAC audio,
orientation, a zero origin and consistent movie and track durations.
Ordinary files, ambiguous layouts, Live Photo and Linux retain normal probing.
The older Windows front-index AVC experiment remains opt-in and independent.

Detail suppresses both surfaces immediately. A worker can overlap normal Qt
opening with metadata preparation. The coordinator retains up to 128 ordinary
open hints for its library. A matching Gallery revision may start Qt with
default options immediately. Only the worker's full identity check can authorize
reduced probing. For a verified late audio layout, the same
player receives a 64 KiB probe budget before opening the original file URL.
This is a stream-analysis budget, not a byte limit on individual packets.
The budget never changes the render format, edit sidecar or trim. Muted
previews disable audio after track verification. Detail keeps the audio track
and prerolls paused until the first eligible frame so a retry cannot replay audio.
On a load, track or timeline failure, or one second without an eligible frame,
retire the source, recheck file and edit versions on a worker and retry once
with normal options in the same transaction. Cancellation invalidates retries.
Both players share a 128-entry process-local failure history keyed by full
file identity, Qt version and backend. `IPHOTO_VIDEO_FAST_OPEN=0` disables the
automatic route for diagnostics. No derivative media or persistent index is created.

On Windows, `IPHOTO_WINDOWS_VIDEO_PRELOAD=1` opts into a single speculative
source owned by the desktop coordinator. It requires Qt FFmpeg, OpenGL, the
early-source path and the ordinary preview decoder. The default is off until
the [Windows handoff measurements](finished/performance/WINDOWS_VIDEO_PRELOAD.md)
pass the release gates. Setting the switch to `0` preserves automatic fast open.

The Gallery viewport starts a 200 ms dwell timer on a stationary tile. Photo
prefetch retains its independent 150 ms timer. A worker calls
`VideoPreparationPort.resolve_fast_source` with the in-memory video descriptor.
It checks the fixed drive and directory-entry residency before file access,
then verifies full file identity around the shared layout and track probe.
Offline and recall entries, remote drives and Live Photos cannot create a
speculative player. A press reuses the pending check or starts one immediately.
Preview and Playback workers share the existing versioned probe lease.

Only a qualifying result creates a stopped Qt player and sink. Hover owns no
audio output, preview window, decoder playback or texture upload. Idle sources
expire after two seconds. Gallery reserves a normal click before cancelling
preview preparation. The matching Detail transaction or confirmed hold can
consume the pair once. VideoArea keeps its own audio output, surfaces and
generation checks. It handles an already loaded source immediately and checks
tracks, timeline and the current original and sidecar versions before seeking,
decoding or accepting frames. The existing first-frame watchdog starts at
handoff. A cancelled loading pair loses presentation rights immediately. It
occupies the slot until Qt finishes loading or fails, preventing overlapping
hover players. File mutations and shutdown synchronously drain outstanding
handles. No QRhi widget is reparented.

While the left button is held, Windows hover changes from the preview tools
keep the confirmed gesture active. Dragging off the tile still cancels it.
During a video or Live Photo press, Gallery keeps the tile in place when Qt
requests delayed alignment. Moving the viewport with the scrollbar or wheel
cancels the preview.

Confirmation shows the cached thumbnail with a 120 ms target for its opening
animation. Windows uses a lightweight thumbnail tool and a stable-size GPU tool.
Linux shows its separate GPU tool after the thumbnail animation finishes.
macOS uses one popup shell with its QRhi children hidden during the thumbnail
animation. If metadata is late, macOS retires any previously bound hidden shell
before showing a fresh, unbound shell, so later metadata does not replace a
visible native host. macOS still uses only the adjusted child and isolates raw
and edited profiles. A speculative shell without an activated GPU surface may
rebind its prepared profile; once activated its native profile remains isolated.
Neither animation reparents QRhi widgets or resizes an
active GPU surface each tick. Video handoff waits for animation completion and
matching content submission. Thumbnail paint is never a video presentation.

On Windows the thumbnail starts at the pressed tile using the tool's logical
geometry. The native tool opens at zero opacity. The current thumbnail paint
queues the reveal for the next event-loop turn so Qt can flush its backing store.
The animation clock starts at that reveal and limits the progress of a delayed
tick. Each tick waits for the preceding paint and invalidates the combined old
and new shadow bounds. The shadow cache reuses native-resolution corners when
the display scale and size allow it.
Late media preparation may prime the decoder during the animation. The thumbnail
keeps its layout through the motion, and a cold GPU tool starts after it ends.
The Windows OpenGL warm handoff can keep one exposed tool at zero
opacity for up to two seconds after a completed release. Media sources, sink
frames and source-sized textures are released immediately at close. The layered
window permits input through it while parked. A matching request primes the
decoder without uploading during the press. After confirmation it may submit
the retained frame during the animation if the same native window, renderer,
screen, DPR and target size are still usable. Geometry or resource changes and
cancellation retire the parked window. Both handoff paths wait for the full
reveal barrier and the end of the animation.

The opt-in Windows OpenGL preview decoder runs in a dedicated Qt thread for
unedited standalone SDR video at 4K or higher. That thread owns the player and
sink and copies NV12 at source size and timestamps. A bounded handoff keeps the
first frame until reveal and coalesces later frames. The widget thread submits
the owned planes through the existing video renderer. Cancellation invalidates
delivery immediately. Native window reuse and the next decoder load wait for
source retirement. An incompatible frame or a failed copy returns to the
ordinary original-source player after retirement. The threaded path is disabled
by default pending the native frame cadence and GUI latency gates in the runbook.

The Windows GPU tool also opens at zero window opacity. Current-generation
content submission arms a reveal only in the next event-loop turn; a further
active-surface composition must complete before opacity becomes one. Request,
popup and surface identities and transition epochs reject stale callbacks,
including resource-loss recovery. Transparent rounded surfaces retain
`WA_AlwaysStackOnTop`; ordinary QWidget covers do not replace the reveal gate.
The thumbnail layer remains available while that gate is pending and shares the
same final geometry, DPR, rounded shape and static shadow parameters.
Raster compatibility is lazy, file-URL-only and restricted to presentations it
can preserve. GPU failure never silently drops edits or changes the global QRhi
API. Close invalidates delivery, drops frame/sink references, clears the source,
and releases source-sized preview textures while retaining reusable pipelines.

A library-owned foreground lease is acquired only on confirmation and pauses admission of new far speculation and
background scan/recognition batches. Visible/guard thumbnail leases and running
transactions remain independent. Release does not activate recognition or bypass
its People-view/viewport/quiet gate. Preview shadow blur is rasterized once per size/DPR/style version on both
GPU and raster routes; video paints only blit the cached shadow. Shader bytes
are warmed on the preparation worker, while QShader/GPU construction remains
on the widget thread. Raw OpenGL main/overlay programs use Qt cacheable shader
registration with diagnosed source-compilation fallback; crop-only GL resources
are lazy. Qt program binaries use QStandardPaths (separate from managed driver,
Qt3D and QSG RHI paths). Benchmark children use Qt test paths and per-suite
source namespaces; production does not change global standard-path settings.
After the Windows OpenGL Gallery is ready and input settles, a one-shot helper
uses its own offscreen context to populate Qt's adjusted preview program cache.
The separate process isolates cold driver linking from Python GUI callbacks.
The renderer loads through Qt's regular cache validation and can compile through
its existing path whenever the cache is absent. Preview tracing uses its own
workflow prefix on the existing async writer. Use the
[long-press benchmark runbook](requirements/LONG_PRESS_PREVIEW_BENCHMARK_RUNBOOK.md)
for isolated collection, baseline comparison and native validation gaps.

Non-RAW platform selection is ImageIO on macOS, WIC on Windows, and Qt on Linux,
with Qt fallback inside the same worker lane. WIC/COM declarations must use
fixed-width Windows ABI types. RAW uses rawpy and its embedded, half-size, then
full fallback sequence. All stale generations are rejected at
thread/render boundaries. Static Edit no longer creates a second full-image
loader or CPU preview session; Done/Cancel and fullscreen retain the same render
session. While Edit owns the still viewport, Playback suppresses media
navigation and defers new Detail render requests. If the preview is invalidated,
Done saves the draft to its bound source and releases the old session. Viewport
updates require the current session. LOD upgrades preserve the editing baseline until
Done commits it. Cancel restores that baseline even when an upgrade completes
later. Original comparison is transient presentation state on the shared
session, so resident activation and asynchronous surface delivery preserve it
without changing edit values or source texture identity. Export remains an
independent full-resolution path.

Edit entry and exit preserve the top-level window geometry. The transition
relaxes the navigation sidebar's minimum width and size hint so the
splitter can collapse it in a narrow window. Exit swaps the Edit and Detail
headers between fades, then restores the saved splitter sizes within the
available pane width and shows the Filmstrip according to the user's setting.
Crop controls scroll in short windows. The wheel scrolls the panel over an
unfocused perspective slider and adjusts the slider once it has focus.

Video Edit reads timeline geometry, frame rate and full duration from the
matching Detail player before reloading. Late player data can refine the
timeline. File probes and trim thumbnail decoding stay on workers.
Video Edit returns through a source-bound `MediaRestoreRequest`. A refresh of
indexed Gallery metadata during restore must retain the restore's duration
hint for the same video. Playback re-resolves sidecar adjustments and trim
against that duration.

Windows OpenGL defaults to windowed fullscreen on the existing native window,
covering the screen plus one logical pixel of height. This strategy is shared
by ordinary IDE/terminal/packaged entry points and retains the QRhi session;
`IPHOTO_WINDOWS_FULLSCREEN_OVERSCAN=0` selects native fullscreen for comparisons.
Other platforms and non-OpenGL surfaces retain their native fullscreen policy.
Overscan geometry has bounded, generation-checked retries and a single native
fullscreen fallback. Failed native entry restores the saved window; Playback
and Edit reconcile native/logical exits without overriding system-selected
maximization. Native fallback retains the existing HWND and render session.

### Scan And Index

```mermaid
sequenceDiagram
    participant Trigger as Desktop or CLI
    participant Session as LibrarySession
    participant Service as LibraryScanService
    participant Scan as ScanLibraryUseCase
    participant Scanner as FilesystemMediaScanner
    participant Repo as AssetRepositoryPort
    participant Gallery as Gallery and Filmstrip

    Trigger->>Session: scan library, album, or root media
    Session->>Service: scans.scan_album with scoped filters
    Service->>Repo: open job and load incremental facts
    Service->>Scan: request with cached rows
    Scan->>Scanner: discover and inspect media
    loop Desktop progressive scan
        Scanner-->>Scan: reusable or newly prepared asset rows
        Scan->>Repo: commit row merge
        Scan-->>Gallery: ScanBatchCommitted via Qt
        Gallery->>Repo: refresh bounded windows via session queries
    end
    Scan-->>Service: scan result
    opt Successful desktop finalization
        Service->>Repo: reconcile scope and persist Live Photo roles
        Service-->>Trigger: finalized result
        Trigger-->>Gallery: scan completion
    end
```

1. **Choose the scope.** Desktop scans use the active session, including work
   queued by the watcher. A library or album scan can recurse. A root-media
   scan covers files directly under the library root and leaves child album
   rows in place. The CLI opens a headless session and uses the same scan use
   case, then persists and reconciles the result without a Qt publish loop.
   Imports with known paths use the same service's `scan_specific_files()`
   entry point and reuse media row preparation.
2. **Find and prepare rows.** `FilesystemMediaScanner` implements
   `MediaScannerPort` through `io/scanner_adapter.py`. A discovery thread
   applies the scope's include/exclude filters and feeds paths into a bounded
   queue. The scanner processes paths in batches and reuses indexed facts when
   file size and source mtime still match, with targeted backfill for missing
   metadata or thumbnail data. New or changed media goes through metadata
   extraction, content identification, and full and micro thumbnail
   preparation before the use case receives the row.
3. **Commit and publish.** The desktop `ScannerWorker` flushes at 100 rows, when
   a row arrives at least 250 ms after the previous flush, or at the end of
   the scan. Commit and publication are guarded against cancellation and
   album path changes. The repository transaction merges facts with persisted
   choices and clears both ends of an old Live Photo pair if the indexed
   asset is replaced.
   After the commit, `ScanBatchCommitted` carries only ready rows with a full
   thumbnail key. The batch prompts a fresh query for the relevant Gallery
   windows. `scan_jobs` and `scan_events` record progress, commit counts, and
   timing.
4. **Finalize the scope.** A cancelled scan sets `ScanLibraryResult.cancelled`,
   including when session shutdown interrupts background admission. Committed
   batches remain available. Callers skip reconciliation, pairing, and favorite
   synchronization for partial results. Desktop finalization reconciles missing rows within
   the requested scope. It protects newer writes from other jobs, preserves
   Recently Deleted restore metadata, and leaves missing watched albums for
   relocation reconciliation. Live Photo roles and the derived `links.json`
   are refreshed before the job is marked complete and Gallery requests its
   final snapshot. Scans that skip pairing retain unaffected pairs and leave
   the compatibility snapshot to the next pairing pass.

Scan commits maintain Face and Pet eligibility and status. Model activation
follows the desktop recognition gate, including for rows that are already
pending or scheduled for retry.

The desktop recognition activation contract is:

```text
People view shown
    +
People first viewport ready
    +
350 ms quiet delay
    -> LibraryRuntimeController.activate_recognition_scans()
```

Recognition services and cached dashboard summaries may be bound or warmed
without importing or initializing AI models. Once the gate has activated the
workers for the current library, they may drain persisted eligible rows and
consume rows committed by later metadata scans. The Face and Pet workers and
their databases remain independent; failure or a missing optional runtime in
one must not block the other.

Model availability failures preserve pending work and use the shared
installation workflow below. Context-specific loading and status rules live in
the [People](misc/PEOPLE_RECOGNITION_RUNTIME.md) and
[Pets](misc/PETS_RECOGNITION_RUNTIME.md) runtime references.

See the [scan publishing guardrails](misc/SCAN_VISIBLE_PUBLISH_GUARDRAILS.md)
for batch coalescing, viewport refresh, and selection behavior.

### Recognition Dashboard Status

People and Pets publish immutable `RecognitionScanStatus` values independently.
Worker progress distinguishes preparing, waiting for indexed photos, recovering
saved projections, scanning and completion. A projection wait is recoverable
progress, not library unavailability; successful recovery clears it. Completed
workers report the remaining asset retry/failure counts rather than retaining
an earlier batch's warning. A worker that exits without a terminal result is
reported as paused, never left appearing to scan indefinitely.

The dashboard translates these states at presentation time. Runtime/model
diagnostics stay in logs and tooltips, not the primary empty-state message.
Invalid explicit model overrides are configuration issues; a shared package
download must not be presented as a repair for an unusable override artifact.
Pending asset counts alone mean queued work, not an active worker. Silent and
manual model installation publish a process-scoped progress flag without
activating recognition or binding a library. Model-install advice is replaced
by recovery progress while that installation is running. People and Pets states
remain independently visible, including when the other context already has
cards. Empty results use neutral wording instead of requesting another scan.

Scan state comes from live generation/worker-checked signals, never a cached
dashboard snapshot. Superseded workers and model revisions cannot restore old
model warnings. The empty surface shows one copy of its message; populated
dashboards use the header without rebuilding their cards. Language changes
retranslate every state without restarting workers or reloading the library.

### Recognition Extension Installation

`RuntimeContext.recognition_extensions` lazily composes the process-scoped
installer for the official combined People & Pets ZIP. Settings can download,
open the browser, or import the verified ZIP offline without a bound library.
It installs both model sets, not Python dependencies, into the user-writable
root selected by `utils/recognition_model_paths.py`:

| Platform | Combined model root |
| --- | --- |
| macOS | `~/Library/Application Support/iPhoto/extensions/recognition/v2/models` |
| Windows | `%LOCALAPPDATA%/iPhoto/extensions/recognition/v2/models` |
| Linux | `${XDG_DATA_HOME:-~/.local/share}/iPhoto/extensions/recognition/v2/models` |

Windows Setup also offers an optional download of the same pinned v2 ZIP into
the application's read-only `extension/models/` fallback. This is package data
available to all Windows users, not a managed installation into the elevated
Setup account's LocalAppData. Inno verifies and extracts the selected archive
as part of its native file installation; Setup checks all five model/metadata
hashes before allowing automatic launch. An incomplete selected component is
reported on the translated completion page and returns a nonzero exit code.
Uninstall tracks these package files while preserving every user's managed
models, settings and libraries. Model lookup precedence and the desktop
recognition activation gate are unchanged.

People reads `buffalo_s/` and Pets reads `pets/`. Explicit model overrides take
precedence; existing context-specific caches and bundled models remain readable.
Local lookup also retains the previous installation under `.backup/models`
while an interrupted promotion is recoverable. Bundled model data is a read-only
fallback, not the installer target.
People also reuses intact v1 `buffalo_s/` models and its recovery backup.
Official People lookup returns only size/SHA-256-verified packs. If none is
usable, queued work first checks optional Face runtime imports before entering
the existing model recovery flow. Missing Python or native dependencies pause
Face scanning without requesting a model download. An empty queue performs no
runtime import or model recovery; an invalid cache is never returned as a
fallback. Explicit custom Face overrides remain separate from official release
identity verification.
The installer never modifies v1; old clients retain their v1 archive and root.
Pets only accepts the verified ONNX contract, so an old `.pt` never makes Pets
ready. Upgrading models does not clear or migrate library databases.

The desktop controller permits one automatic ZIP installation attempt per app
run, shared by both workers and triggered only after the recognition activation
gate. Failure offers one browser/file recovery prompt. An invalid Face override
has a separate fix/unset warning and does not consume that download attempt.
After the same gate, a background model check also requests the silent v2
upgrade when usable People models exist without usable Pets models, even if
both scan queues are empty. It discovers local models without initializing AI
runtimes. Upgrade failure reuses the Settings installation popup and its direct
download, browser download, file installation, and cancel actions, with a
translated invitation to enable the new pet recognition feature. This check
shares the automatic attempt and recovery-prompt limit with worker failures;
stale library/epoch results and shutdown callbacks cannot open an upgrade prompt.
`IPHOTO_PET_MODEL_AUTO_DOWNLOAD=0` suppresses automatic installation triggered
by Pets or the People-only upgrade check; it does not disable installation
through People model recovery or Settings. The upgrade check also respects
`IPHOTO_PET_SCAN_DISABLED=1` and explicit `IPHOTO_PET_MODEL_DIR` overrides.

Workers load local models; the People pipeline disables InsightFace downloads.
The v2 ZIP supplies YOLOX and verified FP32 DINOv2 ONNX (opset 17) plus its
metadata. Its measured release identity lives in `recognition_package.json`.
The published [v2 ZIP](https://github.com/OliverZhaohaibin/iPhotron-LocalPhotoAlbumManager/releases/download/People%26Pets-models-v2/iphotron-recognition-models-v2.zip)
was downloaded over HTTPS and matched the recorded size and SHA-256.
Settings/recovery supports direct download, browser download and offline import.
The individual DINOv2 `onnx_url` remains null; the combined ZIP supplies it.
Promotion verifies archive and model contents under the shared installer lock.
Keep the previous usable installation recoverable on failure. On shutdown,
cancel acquisition and suppress late callbacks; after success, resume only
affected workers for the current library after its activation gate and worker
exit. Manual success uses the shared installed toast; silent success does not
open an extra notification.

Installer/controller checks and real packaged scenarios are owned by the
[People & Pets validation matrix](requirements/PEOPLE_PETS_EXTENSION_INSTALL_VALIDATION.md).
Shared archive/locking changes also require
[Map regressions](requirements/MAP_EXTENSION_INSTALL_VALIDATION.md).

### Assign Location

```mermaid
sequenceDiagram
    participant UI as Info Panel
    participant Coordinator as PlaybackCoordinator
    participant Service as LocationAssignmentService
    participant Repository as LocationAssignmentRepositoryPort
    participant Queue as LocationFileWriteQueue
    participant Writer as MetadataWriterPort

    UI->>Coordinator: confirm(asset, lat, lon, name)
    Coordinator->>Service: assign(...)
    Service->>Repository: atomic local state + durable write job
    Repository-->>Service: persisted job
    Service-->>Coordinator: assignment + job
    Coordinator->>Queue: enqueue(job)
    Queue->>Writer: write GPS
    alt write fails
        Writer-->>Queue: recoverable warning
        Queue-->>Coordinator: warning event
    end
    Coordinator-->>UI: refresh local location state
```

The local assignment is authoritative. The asset update and
`metadata_write_jobs` insertion share a transaction before enqueueing or file
I/O. A newer assignment supersedes older queued/failed jobs for that asset;
already-superseded jobs must not be submitted as fresh writes. This is not a
cancellation guarantee for a write already in progress.

Queue binding recovers `queued`/`writing` jobs; an interrupted `writing` job is
verified before retrying the file write. Failed jobs retain their diagnostic
state for explicit retry. Enqueueing or ExifTool failure produces a warning and
must not roll back the local assignment. Library relocation/rename must retarget
unfinished jobs alongside indexed assets. See the
[trash/rename guardrail](misc/TRASH_RESTORE_STATE_GUARDRAILS.md).

The current GUI coordinator/queue still compose concrete assignment/job
repositories and the writer. This is an existing boundary gap tracked in
[location write-back debt](technical-debt/CURRENT_CONTRACT_GAPS.md#cg-02-location-write-back-composition),
not a pattern for new GUI persistence. Regression coverage includes
`tests/gui/services/test_location_file_write_queue.py` and
`tests/gui/coordinators/test_playback_coordinator.py`.

### Thumbnail Rendering

```mermaid
sequenceDiagram
    participant Paint as Delegate Paint
    participant Demand as Surface Demands
    participant Thumb as Thumbnail Cache Service
    participant Worker as Visible/Guard/Far Workers
    participant L2 as Disk Cache
    participant GUI as GUI Publish Queue

    Paint->>Thumb: peek_full_thumbnail()
    Thumb-->>Paint: memory pixmap or miss
    Demand->>Thumb: upsert/release surface lease
    Thumb->>Worker: deduplicate/promote/schedule
    Worker->>L2: decode existing thumbnail to QImage
    Worker-->>GUI: bounded staging result
    GUI->>GUI: QImage to QPixmap within frame budget
    GUI-->>Paint: coalesced exact-row update
    alt surface key is no longer leased or revision is superseded
        Thumb->>Worker: cancel, back off, or discard result
    end
```

Visible recovery, near guard, and far speculation use separate scheduling lanes;
far work must not consume workers reserved for urgent visible/guard requests.
`ThumbnailRuntimePolicy` derives worker, staging, publish, and byte-budget limits
from platform and physical memory. L1 eviction accounts for actual image bytes,
pins the union of active visible surface demand, and prefers old/far speculative
entries. Gallery and Filmstrip naturally deduplicate at the same 512px key; the
size-qualified key remains available to other future surfaces. Disk access
and image decoding stay off the GUI thread; only bounded `QPixmap` publication
runs there. Thumbnail infrastructure may apply edit state, but edit persistence
remains behind session/edit sidecar services.

Thumbnail refreshes can keep a verified, ready artifact drawable under its
existing cache key. `thumb_refresh_pending` records that the indexed
`thumb_revision` describes the desired render while the current artifact is
still available. The renderer captures the requested sidecar inputs and checks
the revision again before atomic replacement. Index publication also checks
the expected revision so a late scan or backfill cannot overwrite a newer
result. Rows without a usable ready artifact enter the repair path.

## Removed Legacy Application Tree

The former `src/iPhoto/legacy/` compatibility tree, including app/appctx
wrappers, bootstrap shims, domain-repository use cases, repository adapters,
and model shims, has been removed.

Rules:

- Production runtime must not import `iPhoto.legacy`.
- Production runtime must not import `iPhoto.models.*`.
- Do not restore compatibility modules or tests that target removed interfaces.
- Historical behavior that remains a product requirement must be covered
  through current application, session, domain, or infrastructure surfaces.

## Architecture Guardrails

Run:

```bash
python3 tools/check_architecture.py
python tools/check_i18n_strings.py src/iPhoto/gui src/maps
.venv/bin/python -m pytest tests/architecture -q
```

The guardrails enforce:

- runtime `AppContext` imports are not reintroduced;
- coordinators do not import collection-store implementation types directly;
- runtime layer boundaries are respected;
- `application/` does not import GUI or concrete persistence;
- `infrastructure/` does not import GUI;
- production runtime does not import quarantined legacy paths or old model
  shims.
- high-risk GUI APIs do not receive direct English literals that bypass the
  translation boundary.

The GitHub Actions workflow also runs `python tools/check_architecture.py`
before the broader test suite.

Static coverage is partial: the lower-layer GUI import check currently omits
`pets/` and `recognition/`, and the import checker's `src/iPhoto` root excludes
`src/maps/`. Coverage work is tracked in
[CG-01](technical-debt/CURRENT_CONTRACT_GAPS.md#cg-01-architecture-checker-coverage);
passing the current checks does not waive the documented dependency rules.

## Decision Log

### ADR-1: Folder-Native Albums

Folders remain albums. Manifests store folder-local metadata, while global
browsing/indexing state lives in the library database and session surfaces.

### ADR-2: Library-Scoped Runtime

One active library root owns one runtime session, one asset index, one thumbnail
cache root, separate People and Pets state roots, and one Maps runtime context.

### ADR-3: Application Ports Over Concrete Singletons

Use cases and application services depend on ports. Concrete SQLite, ExifTool,
FFmpeg, thumbnail, People, Pets, edit, and Maps implementations are bound through
runtime/session composition.

### ADR-4: Single Asset Repository Boundary

Asset persistence is exposed through one public application port. The current
SQLite global index implementation is used behind that boundary; GUI and
application code must not bypass it.

### ADR-5: Single Scan Use Case

Scanning is an application workflow. GUI workers, CLI commands, watchers, and
runtime refreshes adapt the same scan/session surface so progress, cache checks,
metadata fallback, People/Pets enqueueing, and Live Photo pairing stay consistent.

### ADR-6: Durable Recognition State Split

People runtime scan output is rebuildable. Human-authored People state is
durable and survives rescans, reclustering, app restarts, and model changes.
Pets follows the same split through separate `pet_index.db` and `pet_state.db`;
the contexts share orchestration patterns but never share detection tables or
identity record types.

### ADR-7: Platform Rendering Behind Adapters

OpenGL, QRhi/Metal, native OsmAnd widgets, helper-backed map renderers, and CPU
fallbacks are runtime-selected adapters. Product workflows must not depend on a
specific rendering backend. Detail still decode follows the same rule through
ImageIO, WIC, Qt, and rawpy adapters; native failure may fall back to Qt without
creating a second scheduler or presentation path.

### ADR-8: GPU-First Detail With Shared Edit Sessions

The current viewport, not full sensor dimensions, defines initial still-image
quality. Neutral source surfaces, edit state, and GPU residency have separate
identities and invalidation rules. Detail and static Edit share one GUI-owned
render session; shader updates do not reload source pixels. The legacy Detail
v2 full-frame cache and still Edit CPU-preview chain must not be restored.

### ADR-9: Composed People And Pets Identities

The dashboard, pinned sidebar, annotations, and identity groups may compose
person and pet summaries. Canonical records remain owned by their bounded
contexts, while cross-kind redirects and mixed identity-group membership are
durable coordination state in the People state repository.

## Acceptance Criteria

Changes are assessed against these architecture criteria:

- GUI, CLI, watchers, and workers enter through `RuntimeContext`,
  `LibrarySession`, and application/session surfaces.
- Asset persistence is exposed through `AssetRepositoryPort` and state-specific
  application ports.
- Scanning is owned by `ScanLibraryUseCase`, with Qt and non-Qt adapters around
  it.
- `application/` has no direct concrete persistence or GUI imports.
- `infrastructure/` has no GUI imports.
- production runtime has no `iPhoto.legacy` or `iPhoto.models.*` imports.
- architecture checks are in CI.
- Detail still opens use the generation-safe scheduler/cache/session path;
  static Edit does not re-decode or re-upload the current source.
- key product behavior remains covered: folder browsing, global indexing, Live
  Photos, People, Pets, Maps fallback, editing, location assignment, trash,
  import/move/delete/restore, and export.

## Verification By Change Type

Read the matching [task references](../AGENTS.md#6-required-task-references-and-verification)
before changing a protected workflow, then run its regression checks. Use the
groups below for the affected behavior; boundary changes also require the
[architecture checks](#architecture-guardrails). Combine groups when a change
crosses boundaries.

Use temporary libraries/settings or isolated copies for tests and manual
validation. Performance runs use dedicated benchmark libraries. Never prepare a
test by clearing or mutating a user's production library. Report executed
commands, results, and remaining validation gaps. Native backend changes require
packaged validation on the target OS; source/offscreen results are not native
decode, graphics, or compositor evidence.

### Runtime, Session, And Scan

```bash
.venv/bin/python -m pytest -q tests/application/test_runtime_context.py \
  tests/application/test_library_session.py tests/application/test_library_probe.py
.venv/bin/python -m pytest -q tests/application/test_scan_library_use_case.py \
  tests/application/test_library_scan_service.py tests/application/test_cli_session_scan.py \
  tests/test_scanner_adapter.py tests/test_library_watch_service.py
```

Scan publishing and query changes also follow the
[scan publishing](misc/SCAN_VISIBLE_PUBLISH_GUARDRAILS.md) and
[large-library query](misc/LARGE_LIBRARY_QUERY_GUARDRAILS.md) checks.

### Asset Lifecycle, Move, Restore, And Album Rename

```bash
.venv/bin/python -m pytest tests/application/test_temp_library_end_to_end.py tests/application/test_library_asset_lifecycle_service.py tests/services/test_asset_move_service.py tests/services/test_restoration_service.py -q
.venv/bin/python -m pytest tests/application/test_album_rename_cache_and_scan.py -q
```

Select additional UI regressions from the
[move/restore](misc/MOVE_RESTORE_OPTIMISTIC_UI_GUARDRAILS.md),
[trash state](misc/TRASH_RESTORE_STATE_GUARDRAILS.md), and
[Gallery cache](misc/GALLERY_SCROLL_PIPELINE_GUARDRAILS.md) guardrails.

### Detail Rendering, Decoders, Caches, And Edit

```bash
.venv/bin/python -m pytest -q tests/gui/test_detail_pipeline.py tests/gui/test_detail_render_coordinator.py tests/gui/test_detail_decode_backend.py tests/gui/test_detail_request_scheduler.py tests/gui/test_detail_surface_cache.py tests/gui/test_detail_render_session.py tests/ui/controllers/test_player_view_controller_adjustments.py tests/ui/widgets/test_still_texture_residency.py tests/test_detail_benchmark.py
.venv/bin/python -m pytest -q tests/gui/coordinators/test_edit_coordinator.py \
  tests/gui/coordinators/test_playback_coordinator.py tests/ui/controllers/test_edit_done_integration.py \
  tests/ui/controllers/test_edit_view_transition.py tests/ui/controllers/test_player_view_init_cover.py \
  tests/ui/widgets/test_edit_sidebar.py
.venv/bin/python tools/check_architecture.py
.venv/bin/python -m compileall -q src tools
```

Use the [Detail benchmark runbook](requirements/DETAIL_OPEN_BENCHMARK_RUNBOOK.md)
for transaction stages, cache/decoder fields, SLO checks, and platform evidence.

### Startup And Shutdown

```bash
.venv/bin/python -m pytest -q tests/gui/test_startup_import_boundary.py tests/gui/test_startup_orchestrator.py tests/gui/test_gui_startup_job_queue.py tests/gui/test_startup_shutdown_smoke.py tests/test_startup_profile.py tests/test_startup_benchmark.py
```

Milestone, scheduling, or native hierarchy changes also require the
[startup runbook](requirements/STARTUP_BENCHMARK_RUNBOOK.md) and
[manual matrix](requirements/STARTUP_MANUAL_VALIDATION_MATRIX.md).

### Recognition Coordination And State

```bash
.venv/bin/python -m pytest -q tests/test_recognition_operation_journal.py tests/test_recognition_merge_service.py tests/application/test_recognition_query_service.py tests/application/test_recognition_batch_queries.py tests/application/test_recognition_edit_service.py
```

People/Pets snapshot, cover, group, visibility, and crop changes also use the
[Pets runtime regressions](misc/PETS_RECOGNITION_RUNTIME.md#focused-verification)
and [dashboard/popup checks](misc/PROJECT_POPUP_GUARDRAILS.md#regression-tests-to-keep).

### UI Text, Popups, And Extension Installation

Use the extraction/compilation workflow and tests in the
[i18n guardrail](misc/I18N_UI_TEXT_GUARDRAILS.md), and the relevant widget and
theme checks in the [popup guardrail](misc/PROJECT_POPUP_GUARDRAILS.md).

Map and recognition installers have their own
[Map](requirements/MAP_EXTENSION_INSTALL_VALIDATION.md) and
[People/Pets](requirements/PEOPLE_PETS_EXTENSION_INSTALL_VALIDATION.md) regression
and packaged validation matrices. Shared installer changes require both suites.
Include required QSB shaders, translations, and enabled Maps runtime assets in
packaged checks.

### Gallery And Performance

Run relevant performance regressions for query, scan, and scheduling changes;
the broader suite is:

```bash
.venv/bin/python -m pytest tests/performance -q
```

Gallery demand, lane capacity, publish budgets, or cache policy changes also
follow the real-Qt benchmark requirements in the
[Gallery scroll guardrail](misc/GALLERY_SCROLL_PIPELINE_GUARDRAILS.md).
