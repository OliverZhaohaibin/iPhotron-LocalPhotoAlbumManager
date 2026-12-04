# Pets Recognition Runtime

This note records the production contract for pet detection, clustering,
persistence, and People & Pets UI integration. It supplements
[`architecture.md`](../architecture.md); the older documents under
`docs/finished/requirements/pets-cluster/` are historical design inputs.

## Runtime Ownership

Pets is an independent bounded context under `src/iPhoto/pets/`.

| Component | Responsibility |
| --- | --- |
| `PetClusterPipeline` | YOLOX detection, DINOv2 embeddings, species-aware clustering, and stable identity canonicalization. |
| `PetScanWorker` | Low-pressure background batches, status transitions, model-version upgrades, and cancellation. |
| `PetIndexCoordinator` | Serializes snapshot mutations, updates asset bookkeeping, and publishes committed revisions. |
| `PetRepository` | Rebuildable detections and clustered pet records in `pet_index.db`. |
| `PetStateRepository` | Durable profiles, names, covers, hidden flags, rejected keys, and redirects in `pet_state.db`. |
| `PetService` | Library-bound dashboard, query, annotation, and mutation API. |
| `LibrarySession.pets` | Composition boundary used by GUI and headless callers. |

People and Pets use the same orchestration pattern but do not share detection,
embedding, profile, or runtime snapshot tables. The combined dashboard composes
`PeopleService` and `PetService` summaries at presentation time.

Face and pet workers may commit in either order. Each pet batch uses the People
boxes currently available and revalidates them inside the serialized Pets
commit. A later People snapshot triggers Pets reconciliation for its changed
assets. Reconciliation atomically removes any already-committed conflicts and
rebuilds the Pets snapshot through the normal clustering, canonicalization,
durable-state synchronization, and thumbnail cleanup path.

## Models And Optional Dependencies

Install the optional runtime with:

```bash
pip install -e ".[recognition]"
```

The shared extra provides InsightFace, ONNX Runtime and USearch. `pets-ai` and
`ai-demo` remain compatible narrower entry points. Production never executes
PyTorch, TorchVision or TorchScript. Export dependencies live only in
`tools/model-dev/requirements.txt`, outside application/build environments.
Model lookup follows this order:

```text
IPHOTO_PET_MODEL_DIR override
-> installed People & Pets extension
-> platform user cache
-> optional bundled extension/models/pets fallback
```

The [shared recognition installation contract](../architecture.md#recognition-extension-installation)
owns combined model roots, previous-installation recovery, process-wide silent
attempts, and the Settings/browser/offline ZIP workflow. Pets reads `pets/`
under that installed root. The same verified ZIP provides both model sets,
including DINOv2 metadata; it does not install the optional Python runtime.

Existing Pets caches are still discovered at:

```text
macOS:  ~/Library/Caches/iPhoto/models/pets
Windows: %LOCALAPPDATA%/iPhoto/models/pets
Linux:  ${XDG_CACHE_HOME:-~/.cache}/iPhoto/models/pets
```

`src/extension/models/pets/` is ignored by Git and is only an optional local or
release-staging input. When included in a package, it becomes the read-only
fallback with this layout:

```text
extension/models/pets/
├── detector/yolox_nano_coco.onnx
└── embedding/dinov2_vits14/
    ├── dinov2_vits14.onnx
    └── dinov2_vits14.onnx.metadata.json
```

Desktop workers load local models. InsightFace uses local ONNX sessions, and
the Pets worker obtains model files through the shared extension installation.
DINOv2 stays bound to the size, checksum, and metadata declared in
`iPhoto/pets/model_manifest.json` (schema 2). The fixed source revision, opset 17,
FP32 RGB/ImageNet input `[1,3,224,224]`, output `[1,384]`, names, metadata,
SHA-256 and byte size are checked. `image_to_chw_float()` and final L2
normalization retain the original behavior. The model ZIP uses extension v2;
legacy `.pt` files are ignored and never converted on a user's computer.
The verified [v2 ZIP](https://github.com/OliverZhaohaibin/iPhotron-LocalPhotoAlbumManager/releases/download/People%26Pets-models-v2/iphotron-recognition-models-v2.zip)
is published for direct/browser download and offline installation. The individual
DINOv2 `onnx_url` is null because the combined ZIP provisions it. See the
[release and validation protocol](../requirements/UNIFIED_ONNX_RUNTIME_VALIDATION.md).
`IPHOTO_PET_MODEL_AUTO_DOWNLOAD=0`
suppresses silent installation triggered by the Pets worker. The combined
package installs both model sets whenever installed through People or Settings.
`IPHOTO_PET_SCAN_DISABLED=1` disables the Pet worker.

Offline packages that promise out-of-box Pets support must include the Python
AI runtime, both model files, and DINOv2 metadata under `extension/models/pets`.
Other packages can provision models through the extension or a user-managed
directory. A build that omits the runtime or models must
preserve graceful degradation: core browsing, People, Maps, editing, and
library state remain usable.

## Detection And Clustering Contract

The first production pipeline supports cats and dogs. YOLOX runs through the
shared ONNX Runtime policy and uses full-image detection with tiled
fallback for small subjects. Accepted boxes must meet the configured confidence
and minimum-size thresholds.

Cat/dog alternatives for the same region are deduplicated when both boxes are
at least `90%` covered, or when at least `95%` of the smaller box and `85%` of
the larger box are covered and their center distance, normalized by the square
root of the smaller area, is at most `0.10`. This catches nearly identical
full-body boxes whose inferred species differs without suppressing a distinct
offset or much smaller pet solely because its box is contained.

For geometrically duplicate candidates, an absolute confidence gap strictly
greater than `0.20` (20 percentage points) keeps the higher-confidence box,
including when a lower-confidence box has a higher quality rank. Smaller gaps,
including exactly `0.20`, retain quality-first ordering. Confidence differences
alone never suppress spatially distinct candidates. Filtering happens before
crop embedding and thumbnail generation.

After species filtering and pet-to-pet deduplication, accepted pet boxes are
compared with automatic and manual People face boxes for the same asset. People
normally suppresses a conflicting pet when either intersection-over-union is at
least `0.50`, or the intersection covers at least `90%` of the smaller box.
The latter threshold is stored as `0.90`. Before applying those rules, the
runtime preserves a pet box whose area is more
than `1.50` times the face area while occupying less than `0.60` of the image.
This keeps a legitimate pet body containing a smaller human face while still
suppressing the known mural-shaped false positive. Confidence does not override
this geometry decision. Suppressed boxes are discarded before crop embedding
and thumbnail generation and are absent from dashboard cards, pet gallery
queries, detail annotations, and overlays.
When People updates overlap with a recognition write in another process, Pets
retains the affected assets in the active session and retries reconciliation
with current People boxes after acquiring the shared mutation lease.

Each accepted crop receives:

- a normalized DINOv2 embedding;
- a stable `pet_key` derived from asset identity, quantized geometry, and image
  dimensions;
- a cropped PNG under `.iPhoto/pets/thumbnails/`;
- model, image-size, confidence, and species metadata.

The DINOv2 migration preserves `dinov2-vits14-imagenet-normalized-v1`.
The original verified v1 release model was exported without changing weights
or its output layer. Real-image/raw-output/distance/production-cluster evidence
is recorded in the [equivalence report](../requirements/evidence/onnx-runtime/dinov2-equivalence.json).
Generation assignment/activation, USearch compatibility keys, thresholds and
all durable identity/recovery semantics remain in their current repositories
and mutation coordinator. Historical production-library acceptance is still
Pending Manual Validation; use an isolated copy.

Automatic clustering uses `species-bounded-single-link-v3` with a default cosine link
threshold of `0.42`. A candidate merge needs at least one cross-cluster link at
or below that threshold, while the resulting cluster diameter must remain at or
below `0.42 × 1.5`. Compatibility includes species, embedding pipeline version,
embedding dimension, and generation. Detections from the same asset have a
cannot-link constraint and cannot enter one automatic cluster. Stable detection
member keys provide deterministic merge tie-breaking. Incremental automatic
matching applies the same compatibility and cluster-wide bounds when comparing
persisted members. Stable state uses `pet_key` mappings and profile distance to
preserve canonical `pet_id` values across rebuilds.

The detector and clustering pipeline versions are stored separately. A detector
version change resets eligible `done` assets to `pending`; a clustering-only
version change reclusters stored embeddings without resetting asset scan state.
The People-priority filter is part of the detector pipeline version so existing
libraries are re-evaluated after upgrading.

When an exact `pet_key` carries a canonical identity into a new embedding
contract, compatible detections from the same batch may join that staged anchor.
The runtime switch atomically retires the identity's incompatible old-contract
detections. Any retired asset outside the committed replacement scope is marked
`pending`, and the complete changed/retired asset sets are persisted for crash
recovery before the snapshot event is dispatched. Until each retired asset is
processed, a target-contract migration record lets only that asset fuzzy-match
the anchored identity even while its new profile has fewer than two samples.
Processing the asset consumes the record, so ordinary one-sample profiles never
become general embedding candidates. Outstanding records follow explicit Pet
merges and advance to the newest target contract if another embedding upgrade
starts before the previous drain finishes.

### User Control Of Identity Membership

Species stays internal to recognition and is not a user-facing identity
category, control, or confirmation requirement. Users can merge, move, assign, and name
identities across species and model contracts without seeing a species-based
restriction. Species, similarity, embedding version/dimension, and generation
are automatic inference criteria, not validity checks for user identities.
Same-asset conflicts, hidden-state protection, reference integrity, and
transaction/recovery guards still apply.

`build_pet_records_from_detections()` accepts mixed members by default, without
an opt-in or strict identity mode. The profile center and boundaries use one
compatible embedding-contract subset; identity counts and cover selection
include all members. Automatic clustering partitions comparable model contracts
before computing distances, including when a snapshot contains multiple vector
dimensions. This arithmetic separation must not split a saved identity.

Exact durable `pet_key` assignments and merge redirects take precedence over
model heuristics in consolidation, rescans, rebuilds, and restart recovery.
Reserve exact key anchors before fuzzy matches so input order cannot displace
them. Mixing species or contracts, or exceeding automatic distance bounds,
must not reject or undo those assignments or pause consolidation. Mixed
identities produce no composition warning or routine preservation notice.
Malformed model data and genuine persistence/recovery failures keep their
existing error handling. Pending consolidation continues through its existing
journal and queue after restart, without clearing library state or requiring a
full rescan. Embedding upgrades retain the migration bookkeeping above.

## Scan Scheduling And Status

`global_index.db.assets.pet_status` is independent from `face_status` and uses:

| Status | Meaning |
| --- | --- |
| `pending` | Eligible image has not completed the current detector pipeline. |
| `retry` | First asset-level failure; it may be attempted once more. |
| `failed` | Repeated asset-level failure; a later metadata rescan can reset it. |
| `done` | Detection completed, including valid images with no pets. |
| `skipped` | Video, non-primary Live Photo component, or another ineligible asset. |

Recognition services and cached dashboard summaries may be bound or warmed
without importing or initializing the AI pipelines. Application startup,
metadata-scan completion, persisted `pending`/`retry` rows, and an interactive
rescan do not activate Face or Pet workers.

The desktop activation gate requires both the People view to have been shown
and its first viewport to be ready. `RecognitionCoordinator` then waits for the
current 350 ms quiet interval before invoking
`LibraryRuntimeController.activate_recognition_scans()`. Once activated for the
current library, workers drain eligible persisted rows and may consume rows
committed by later metadata scans. Lower-level explicit activation remains a
controller/test integration surface; it must not be presented as automatic
desktop startup behavior.

The Pet worker uses small batches and queue top-up from the asset repository.
Missing dependencies and models pause recognition while preserving pending
rows. Recovery prompts and successful-install resumption follow the
[shared lifecycle contract](../architecture.md#recognition-extension-installation).
The same rule applies when a running ORT session fails and its one CPU recovery
cannot complete. Detector and embedder wrappers preserve runtime/model errors;
the pipeline aborts the batch before the coordinator receives any asset failure.
The worker releases its runtime and uncommitted thumbnail staging. Pending and
retry rows, including successful detections from the unfinished batch, remain
eligible after restart. Native graph/input contract failures pause the worker;
ordinary unreadable images retain the individual retry/failed transition.

After the desktop activation gate, an independent background check also offers
the silent v2 upgrade for existing People-only model installations, including
libraries with no queued recognition work. Failure uses the Settings installation
actions with a translated pet-recognition upgrade message. The check does not
initialize inference runtimes and shares the existing one-attempt/prompt limit.
Disabled Pet scanning/downloads and explicit Pet model overrides suppress it.

Standard Pet scan notices carry a status code and optional technical detail.
The dashboard translates the notice when it is shown and refreshes it on a
language switch. Technical details retain their original text.

## Persistence And Mutation Safety

```text
<LibraryRoot>/.iPhoto/pets/
├── pet_index.db       # rebuildable detections and pet records
├── pet_state.db       # durable user decisions
└── thumbnails/        # rebuildable crops, except crops retained by covers
```

Snapshot commits replace rebuildable runtime rows and synchronize durable state
before final bookkeeping. A committed runtime marker remains unsynced if state
synchronization fails; the shared mutation journal recovers it forward before
admitting another mutation. Asset `pet_status='done'` is written only after the
snapshot and state synchronization have committed.

The state database retains restore projections and per-asset completion, even
for successful scans with no detections. Restore data and referenced crop
geometry survive deleted media and runtime snapshot removal. Native projections
rehydrate under the shared mutation lease/journal; existing assignments,
redirects and rejected keys retain precedence. Incremental synchronization is
scoped to changed assets and reuses the native/state connections. Detector and
clustering metadata must survive too, so cache reconstruction does not schedule
an unnecessary detector upgrade. Empty cards are excluded only at the dashboard
boundary; pins and identity choices remain available.
Profile-only consolidation also copies its affected owner records and consumes
their durable queue seeds when no detection changed asset membership.

Fact replacement includes every explicit changed/retired asset, including assets
with no surviving runtime rows. Completion and revocation are independent:
only successful automatic results establish versioned completion evidence;
retry/failed/stale and retired assets revoke it. Existing detections and identity
edits do not establish success. Completion records are tied to the detector
pipeline target. Ambiguous legacy records retain displayable history but keep
the existing recognition activation gate on media return.
Explicit service retry/skipped requests also journal completion revocation
before writing the asset status, including headless callers.

Native writes require the explicit projection readiness marker and completion
of any projection journal head. Binding an empty runtime does not admit writes
over existing durable data. Foreground desktop calls use saved read projections
and return busy for mutations while a background reader prepares the runtime.
Durable operation receipts allow state-synced commits to recover after runtime
cache removal. If a not-yet-persisted batch is lost too, its journal still applies
retirement and requeues only its affected assets without claiming completion.

User mutations include rename, hide/unhide, merge, set cover, delete a rejected
detection, move a detection to another pet, and move a detection into a new pet.
Deleting a detection records its `pet_key` as rejected so a rescan does not
restore it. If it was the custom cover, that cover reference is removed and a
remaining key detection becomes the automatic cover.

Runtime replacement creates new UUID-based crop files. Cleanup is intentionally
candidate-based: only thumbnail paths displaced by a successful transaction are
considered, and paths still referenced by runtime detections or durable covers
are retained. Do not replace this with a blind directory sweep; the worker may
have written crops for an in-flight batch that has not committed yet.

## People & Pets Composition

Recognition progress is distinct from failures. Preparing models, waiting for
indexed photos and waiting for saved projection recovery do not mean Pets is
unavailable. The worker clears recovery/batch warnings when it resumes and
publishes current remaining retry/failure counts on completion. The dashboard
shows People and Pets states separately, retains errors alongside existing
cards, and displays model installation as automatic recovery progress.
Primary status sentences are translated at render time; raw diagnostics remain
available in tooltips and logs. See the architecture's
[dashboard status contract](../architecture.md#recognition-dashboard-status).

The dashboard supports person, pet, and identity-group cards. Pets can be
pinned, opened as gallery queries, hidden, named, merged, and used in groups.
Cross-kind person/pet merges are represented as durable identity redirects;
same-kind pet merges are applied in the Pets repositories. Mixed identity
groups and redirects are coordination state stored by the People state
repository, while each bounded context keeps ownership of its own canonical
records.

Photo detail/playback surfaces request both face and pet annotations and render
them through the shared recognition annotation/overlay transport. A pet
annotation remains a `PetDetectionRecord`/`AssetPetAnnotation`; it must not be
coerced into a face or person record.

### Pet covers and pins

- Choose `Set as Cover` on a single photo in a pet gallery opened from its card
  or sidebar pin. The action requires a matching pet detection with a crop.
  The cover is durable and can still display while its detection is unavailable.
- The pet card's `Delete Detection` action applies to the detection behind the
  displayed cover. It is enabled when that detection is available and still
  belongs to the pet. The mutation checks ownership again after confirmation.
- `Pin` in a pet card's menu saves a sidebar entry for the current library.
  Give an unnamed pet a name before pinning. A durable pet profile keeps the
  pin valid while the runtime snapshot is empty. Clicking a confirmed empty pin
  asks whether to keep or remove it; keeping opens an empty gallery. Saved native
  records restore its original identity without inference when media returns.
  See the
  [persistence model](../architecture.md#persistence-model) for pin storage.

## Focused Verification

Durable restore fault injection and status/admission coverage use disposable
libraries and require no inference models:

```bash
QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q tests/test_recognition_restore_consistency.py
IPHOTO_RUN_PETS_SCALE_CONTRACT=1 QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q tests/contracts/test_pets_scale_contract.py
```

```bash
.venv/bin/python -m pytest -q tests/test_pet_service.py
.venv/bin/python -m pytest -q tests/test_pet_remediation_contracts.py
.venv/bin/python -m pytest -q tests/test_people_service.py tests/test_people_repository.py
.venv/bin/python -m pytest -q tests/gui/widgets/test_people_dashboard_widget.py
.venv/bin/python -m pytest -q tests/test_recognition_scan_status.py \
  tests/gui/ui/controllers/test_recognition_extension_controller.py
.venv/bin/python -m pytest -q tests/test_navigation_coordinator_cluster_gallery.py \
  tests/test_album_sidebar.py tests/ui/controllers/test_context_menu_cover.py
.venv/bin/python -m pytest -q tests/gui/coordinators/test_playback_coordinator.py
.venv/bin/python -m pytest -q tests/ui/widgets/test_face_name_overlay.py
```

Also run `python3 tools/check_architecture.py` after changing session, port, or
GUI dependency boundaries.
