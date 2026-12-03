# Trash Restore State Guardrails

This note protects Recently Deleted, restore metadata, and durable user state.

## Contract

- Normal collections must exclude Recently Deleted rows through `is_deleted`.
- The Recently Deleted collection must still show deleted rows.
- Empty People, Pets and group cards disappear from the dashboard without
  deleting identities, names, order, group membership or pinned sidebar entries.
  A pin is removed for empty media only after a worker verifies emptiness and
  the user confirms; revalidate before unpinning. Offline/read failures and
  incomplete index updates are unknown and must not trigger empty-state cleanup.
- Restore and external reappearance reuse durable native recognition records
  by content ID without detection, embedding or reclustering. Preserve successful
  empty recognition results and saved crop geometry across runtime cache rebuilds.
  Only missing legacy history enters normal gated recognition queues.
- Publish availability after the entire in-app index move has finished, never
  between removing source rows and inserting destination rows. Restore refreshes
  bypass dashboard debounce, while retaining session/revision checks.
- Delete-to-trash must preserve enough restore metadata:
  `original_rel_path`, `original_album_id`, and `original_album_subpath` where
  available.
- Restore must clear trash metadata from the destination row after successful
  lifecycle application.
- Restore planning should use session-bound `plan_restore_request(...)`; do not
  bypass it with GUI-only path guesses.
- Restore must keep Live Photo pairs together only when the restore planner
  identifies the pair. Do not add same-stem motion files for non-Live assets.
- Scan merge and rescan must not implicitly clear durable user decisions such as
  favorites, hidden/trash state, pinned/order, manual metadata, People/Pets state, or
  edit sidecars.
- Watcher reconciliation must migrate verified renamed assets and unfinished
  location write jobs before pruning missing album rows. Match relative media
  paths and asset IDs derived from file content; filenames alone must not
  transfer user state.
- An entry disappearing during tree enumeration invalidates the snapshot. Keep
  the previous tree and retry pending paths on the next poll before pruning
  missing albums. Missing parent scopes must independently verify their source
  child albums so moving a child and deleting its empty parent preserves state.
- Relocation hints must include newly discovered child albums, even when scan
  scopes are deduplicated to their parents, and accumulate later destinations
  while reconciliation is queued. Dispatched reconciliation must be cancelled
  and retried with fresh hints when new destinations arrive. Nested hints may
  be discarded only when an ancestor verifies strictly more of the same source
  rows; tied matches stay ambiguous and retain source state.
- A relocation destination disappearing before or during verification invalidates
  those hints. Retain every source row, request a fresh worker tree snapshot, and
  retry the deferred source scope with current hints before pruning or migrating.
- In-app album rename must commit indexed paths, Live Photo partners, pending
  location jobs, and completed scan scopes before the renamed album is opened.
  Move indexed thumbnail artifacts to fresh cache keys and retain ready state
  and previews without rescanning media. Drop path-dependent render revisions;
  cache-miss workers must regenerate and publish the current revision. Reusing
  an old media path must not overwrite a renamed asset's cached pixels. Missing
  source artifacts must not adopt unrelated cached pixels at the destination.
  Serialize scan batch commits and publication with renames, rejecting batches
  from an earlier path generation even when the old directory is recreated.
  Retarget pinned selection with the tree snapshot, reject stale watcher
  snapshots, and never let queued pairing recreate the old album directory.

## Focused Checks

```bash
.venv/bin/python -m pytest tests/test_library_watch_service.py tests/application/test_library_scan_service.py -q
.venv/bin/python -m pytest tests/application/test_album_rename_cache_and_scan.py -q
.venv/bin/python -m pytest tests/application/test_temp_library_end_to_end.py tests/application/test_library_asset_lifecycle_service.py tests/services/test_restoration_service.py -q
.venv/bin/python -m pytest tests/cache/test_global_repository.py tests/cache/test_index_store_features.py -q
```
