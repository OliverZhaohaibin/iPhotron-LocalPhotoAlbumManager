"""Durable, model-free recognition projections in each context's state database."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing, nullcontext
from pathlib import Path
from typing import Iterable

from iPhoto.sqlite_utils import configure_sqlite_connection, connect_sqlite

_PROJECTION_VERSION = 1
COMPLETION_EVIDENCE_VERSION = 1


class ProjectionNotReadyError(RuntimeError):
    """Native writes must wait for the background projection reader."""


def projection_ready(runtime: sqlite3.Connection) -> bool:
    if not runtime.execute(
        "SELECT 1 FROM sqlite_master WHERE name = 'recognition_projection_meta'"
    ).fetchone():
        return False
    row = runtime.execute(
        "SELECT value FROM recognition_projection_meta WHERE key = 'ready'"
    ).fetchone()
    return row is not None and int(row[0]) == _PROJECTION_VERSION


def require_projection_ready(runtime: sqlite3.Connection) -> None:
    if not projection_ready(runtime):
        raise ProjectionNotReadyError("Recognition projection recovery must finish before writing")


def _mark_projection_ready(runtime: sqlite3.Connection) -> None:
    runtime.execute(
        "CREATE TABLE IF NOT EXISTS recognition_projection_meta (key TEXT PRIMARY KEY, value INTEGER NOT NULL)"
    )
    runtime.execute(
        "INSERT OR REPLACE INTO recognition_projection_meta VALUES ('ready', ?)",
        (_PROJECTION_VERSION,),
    )


def _projection_empty(source, state, tables) -> bool:
    return not any(
        conn.execute(f"SELECT 1 FROM {_quote(table)} LIMIT 1").fetchone()
        for conn, table in (
            (source, tables[0]),
            (state, "restore_" + tables[0]),
            (state, "recognition_restore_assets"),
            (state, "restore_" + tables[1]),
            (state, "recognition_restore_commits"),
            *((state, "restore_" + table) for table in _metadata_tables(source)),
        )
    )


def bootstrap_empty_projection(source, state, tables, coordinator) -> bool:
    """Binding may establish schema-only readiness, never replay/backfill rows."""
    scope = coordinator.try_mutation_scope() if coordinator is not None else nullcontext(True)
    with scope as acquired:
        if not acquired:
            return False
        if projection_ready(source):
            return True
        if not _projection_empty(source, state, tables):
            return False
        with source:
            _mark_projection_ready(source)
        return True


def library_projections_ready(root: Path) -> bool:
    """An O(1) admission check, including contexts not yet bound by the session."""
    from iPhoto.utils.pathutils import resolve_work_dir

    work = resolve_work_dir(root)
    if work is None:
        return True
    for folder, runtime_name, state_name in (
        ("faces", "face_index.db", "face_state.db"),
        ("pets", "pet_index.db", "pet_state.db"),
    ):
        runtime_path, state_path = work / folder / runtime_name, work / folder / state_name
        if not runtime_path.is_file() and not state_path.is_file():
            continue
        if not runtime_path.is_file():
            return False
        with closing(connect_sqlite(runtime_path)) as runtime:
            if not projection_ready(runtime):
                return False
    return True


class RestoreCancelledError(RuntimeError):
    """Leave the journal head recoverable when its library is closing."""


def _check_cancelled(callback) -> None:
    if callback is not None and callback():
        raise RestoreCancelledError("Recognition projection preparation cancelled")


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _metadata_tables(source: sqlite3.Connection) -> tuple[str, ...]:
    candidates = (
        "scan_metadata",
        "embedding_generations",
        "pet_contract_migration_assets",
        "pet_clustering_consolidation_queue",
    )
    return tuple(
        name
        for name in candidates
        if source.execute(
            "SELECT 1 FROM sqlite_master WHERE name = ?",
            (name,),
        ).fetchone()
    )


def ensure_restore_schema(
    source: sqlite3.Connection, state: sqlite3.Connection, tables: tuple[str, str]
) -> None:
    for table in (*tables, *_metadata_tables(source)):
        columns = source.execute(f"PRAGMA table_info({_quote(table)})").fetchall()
        definitions = []
        primary = sorted((column for column in columns if column[5]), key=lambda column: column[5])
        for column in columns:
            definition = f"{_quote(column[1])} {column[2]}"
            if column[5] and len(primary) == 1:
                definition += " PRIMARY KEY"
            if column[3]:
                definition += " NOT NULL"
            if column[4] is not None:
                definition += f" DEFAULT {column[4]}"
            definitions.append(definition)
        if len(primary) > 1:
            definitions.append(
                f"PRIMARY KEY ({', '.join(_quote(column[1]) for column in primary)})"
            )
        saved = f"restore_{table}"
        state.execute(f"CREATE TABLE IF NOT EXISTS {_quote(saved)} ({', '.join(definitions)})")
        existing = {row[1] for row in state.execute(f"PRAGMA table_info({_quote(saved)})")}
        for column, definition in zip(columns, definitions):
            if column[1] not in existing:
                state.execute(f"ALTER TABLE {_quote(saved)} ADD COLUMN {definition}")
        for column in columns:
            if column[1] in {
                "asset_id",
                "person_id",
                "pet_id",
                "face_key",
                "pet_key",
                "thumbnail_path",
            }:
                state.execute(
                    f"CREATE INDEX IF NOT EXISTS {_quote(saved + '_' + column[1])} "
                    f"ON {_quote(saved)} ({_quote(column[1])})"
                )
    state.execute("""
        CREATE TABLE IF NOT EXISTS recognition_restore_assets (
            asset_id TEXT PRIMARY KEY, completed INTEGER NOT NULL DEFAULT 0,
            evidence_version INTEGER NOT NULL DEFAULT 0,
            pipeline_version TEXT NOT NULL DEFAULT ''
        )
    """)
    if "evidence_version" not in {
        row[1] for row in state.execute("PRAGMA table_info(recognition_restore_assets)")
    }:
        # Older snapshots conflated observations/edits with successful inference.
        # Keep their facts, but never upgrade that ambiguous completion evidence.
        state.execute(
            "ALTER TABLE recognition_restore_assets ADD COLUMN evidence_version INTEGER NOT NULL DEFAULT 0"
        )
    if "pipeline_version" not in {
        row[1] for row in state.execute("PRAGMA table_info(recognition_restore_assets)")
    }:
        state.execute(
            "ALTER TABLE recognition_restore_assets ADD COLUMN pipeline_version TEXT NOT NULL DEFAULT ''"
        )
    state.execute("""
        CREATE TABLE IF NOT EXISTS recognition_restore_meta (
            key TEXT PRIMARY KEY, value INTEGER NOT NULL
        )
    """)
    state.execute("""
        CREATE TABLE IF NOT EXISTS recognition_restore_crops (
            thumbnail_path TEXT PRIMARY KEY, asset_id TEXT NOT NULL,
            box_x INTEGER NOT NULL, box_y INTEGER NOT NULL,
            box_w INTEGER NOT NULL, box_h INTEGER NOT NULL
        )
    """)
    state.execute("""
        CREATE TABLE IF NOT EXISTS recognition_restore_commits (
            operation_id TEXT PRIMARY KEY, payload_json TEXT NOT NULL,
            state_synced INTEGER NOT NULL, sequence INTEGER NOT NULL DEFAULT 0
        )
    """)
    if "sequence" not in {
        row[1] for row in state.execute("PRAGMA table_info(recognition_restore_commits)")
    }:
        state.execute(
            "ALTER TABLE recognition_restore_commits ADD COLUMN sequence INTEGER NOT NULL DEFAULT 0"
        )
    state.execute(
        "CREATE INDEX IF NOT EXISTS restore_commits_sequence ON recognition_restore_commits(sequence)"
    )
    state.execute(
        "CREATE INDEX IF NOT EXISTS restore_crops_asset ON recognition_restore_crops(asset_id)"
    )
    state.commit()


def capture_metadata(source, state, *, assets=None, owners=None, is_cancelled=None) -> None:
    for table in _metadata_tables(source):
        column, values = (
            ("asset_id", assets)
            if table == "pet_contract_migration_assets"
            else (
                ("pet_id", owners)
                if table == "pet_clustering_consolidation_queue"
                else (None, None)
            )
        )
        chunks = (
            [None]
            if values is None
            else [tuple(values)[start : start + 900] for start in range(0, len(values), 900)]
        )
        with _state_transaction(state):
            for chunk in chunks:
                where = (
                    ""
                    if chunk is None
                    else f" WHERE {_quote(column)} IN ({', '.join('?' for _ in chunk)})"
                )
                state.execute(f"DELETE FROM {_quote('restore_' + table)}{where}", chunk or ())
                cursor = source.execute(f"SELECT * FROM {_quote(table)}{where}", chunk or ())
                columns = tuple(item[0] for item in cursor.description)
                while rows := cursor.fetchmany(256):
                    _check_cancelled(is_cancelled)
                    state.executemany(
                        f"INSERT OR REPLACE INTO {_quote('restore_' + table)} ({', '.join(map(_quote, columns))}) VALUES ({', '.join('?' for _ in columns)})",
                        (tuple(row) for row in rows),
                    )


def _state_transaction(state):
    # State repositories may already own the transaction containing user choices.
    # A nested connection context would commit those choices before metadata/facts.
    return nullcontext() if state.in_transaction else state


def update_completion(
    state, *, completed_assets=(), revoked_assets=(), pipeline_version=""
) -> None:
    completed = set(str(value) for value in completed_assets if value)
    revoked = set(str(value) for value in revoked_assets if value)
    if completed & revoked:
        raise ValueError("An asset cannot complete and revoke recognition in one commit")
    state.executemany(
        "INSERT OR REPLACE INTO recognition_restore_assets(asset_id, completed, evidence_version) VALUES (?, 0, ?)",
        ((value, COMPLETION_EVIDENCE_VERSION) for value in revoked),
    )
    state.executemany(
        "INSERT OR REPLACE INTO recognition_restore_assets(asset_id, completed, evidence_version, pipeline_version) VALUES (?, 1, ?, ?)",
        ((value, COMPLETION_EVIDENCE_VERSION, pipeline_version) for value in completed),
    )


def capture_commit(state, payload, *, state_synced: bool = True) -> None:
    """The receipt is committed with facts, before the runtime sync acknowledgment."""
    operation_id = str(payload.get("operation_id") or "")
    if not operation_id:
        return
    # Keep pruning on a small covering index. OFFSET on the payload table reads
    # up to 1000 large JSON rows on every batch and evicts hot fact/state pages.
    sequence = int(
        state.execute(
            "SELECT COALESCE(MAX(sequence), 0) + 1 FROM recognition_restore_commits"
        ).fetchone()[0]
    )
    state.execute(
        "INSERT OR REPLACE INTO recognition_restore_commits(operation_id, payload_json, state_synced, sequence) VALUES (?, ?, ?, ?)",
        (
            operation_id,
            json.dumps(payload, sort_keys=True, separators=(",", ":")),
            int(state_synced),
            sequence,
        ),
    )
    state.execute(
        "DELETE FROM recognition_restore_commits WHERE sequence <= ?",
        (sequence - 1000,),
    )


def capture_snapshot(
    source: sqlite3.Connection,
    state: sqlite3.Connection,
    tables: tuple[str, str],
    *,
    completed_assets: Iterable[str] = (),
    revoked_assets: Iterable[str] = (),
    scope_assets: Iterable[str] | None = None,
    scope_owners: Iterable[str] = (),
    is_cancelled=None,
) -> None:
    """Refresh committed assets without scanning unrelated native detections."""
    facts, identities = tables
    owner_column = "person_id" if facts == "faces" else "pet_id"
    completed = set(str(value) for value in completed_assets if value)
    revoked = set(str(value) for value in revoked_assets if value)
    owner_scope = set(str(value) for value in scope_owners if value)
    pipeline_version = ""
    if completed and facts == "pet_detections":
        metadata = dict(
            source.execute(
                "SELECT key, value FROM scan_metadata WHERE key IN ('detector_migration_target', 'detector_pipeline_version')"
            )
        )
        pipeline_version = (
            metadata.get("detector_migration_target")
            or metadata.get("detector_pipeline_version")
            or ""
        )
    scope = (
        None
        if scope_assets is None
        else tuple(dict.fromkeys(str(value) for value in scope_assets if value))
    )
    if scope is None:
        cursor = source.execute(
            f"SELECT DISTINCT asset_id FROM {_quote(facts)} WHERE asset_id IS NOT NULL"
        )
        while batch := cursor.fetchmany(256):
            _check_cancelled(is_cancelled)
            values = tuple(str(row[0]) for row in batch)
            capture_snapshot(
                source,
                state,
                tables,
                scope_assets=values,
                is_cancelled=is_cancelled,
            )
        capture_metadata(source, state, is_cancelled=is_cancelled)
        if owner_scope:
            capture_snapshot(
                source,
                state,
                tables,
                scope_assets=(),
                scope_owners=owner_scope,
                is_cancelled=is_cancelled,
            )
        with _state_transaction(state):
            update_completion(
                state,
                completed_assets=completed,
                revoked_assets=revoked,
                pipeline_version=pipeline_version,
            )
            state.execute(
                "INSERT OR REPLACE INTO recognition_restore_meta VALUES ('backfilled', 1)"
            )
        return

    def select_rows(conn, table, column, values):
        if values is None:
            for row in conn.execute(f"SELECT * FROM {_quote(table)}"):
                _check_cancelled(is_cancelled)
                yield row
        else:
            values = tuple(values)
            for start in range(0, len(values), 900):
                chunk = values[start : start + 900]
                for row in conn.execute(
                    f"SELECT * FROM {_quote(table)} WHERE {_quote(column)} IN ({', '.join('?' for _ in chunk)})",
                    chunk,
                ):
                    _check_cancelled(is_cancelled)
                    yield row

    # Keep one bounded batch per asset scope. Full replacement is already bounded
    # by its owning snapshot workflow; incremental Pet commits pass only changed IDs.
    fact_rows = list(select_rows(source, facts, "asset_id", scope))
    # The explicit fact scope includes assets with *no* remaining runtime rows
    # (retirement or a successful empty result). Completion is independent.
    replaced = set(scope)
    owners = owner_scope | {str(row[owner_column]) for row in fact_rows if row[owner_column]}
    for row in select_rows(state, "restore_" + facts, "asset_id", replaced):
        if row[owner_column]:
            owners.add(str(row[owner_column]))
    identity_rows = list(
        select_rows(source, identities, owner_column, None if scope is None else owners)
    )
    with _state_transaction(state):
        state.executemany(
            f"DELETE FROM {_quote('restore_' + facts)} WHERE asset_id = ?",
            ((value,) for value in replaced),
        )
        for table, rows in ((facts, fact_rows), (identities, identity_rows)):
            if not rows:
                continue
            columns = tuple(rows[0].keys())
            sql = (
                f"INSERT OR REPLACE INTO {_quote('restore_' + table)} "
                f"({', '.join(map(_quote, columns))}) VALUES ({', '.join('?' for _ in columns)})"
            )
            for start in range(0, len(rows), 256):
                _check_cancelled(is_cancelled)
                state.executemany(sql, (tuple(row) for row in rows[start : start + 256]))
        state.executemany(
            "INSERT OR REPLACE INTO recognition_restore_crops VALUES (?, ?, ?, ?, ?, ?)",
            (
                (
                    row["thumbnail_path"],
                    row["asset_id"],
                    row["box_x"],
                    row["box_y"],
                    row["box_w"],
                    row["box_h"],
                )
                for row in fact_rows
                if row["thumbnail_path"]
            ),
        )
        covers = "person_covers" if facts == "faces" else "pet_covers"
        manual_guard = (
            " AND NOT EXISTS (SELECT 1 FROM manual_faces WHERE manual_faces.thumbnail_path = recognition_restore_crops.thumbnail_path)"
            if facts == "faces"
            else ""
        )
        state.executemany(
            f"DELETE FROM recognition_restore_crops WHERE asset_id = ? "
            f"AND NOT EXISTS (SELECT 1 FROM {_quote('restore_' + facts)} AS facts WHERE facts.thumbnail_path = recognition_restore_crops.thumbnail_path) "
            f"AND NOT EXISTS (SELECT 1 FROM {covers} WHERE {covers}.thumbnail_path = recognition_restore_crops.thumbnail_path)"
            + manual_guard,
            ((value,) for value in replaced),
        )
        for owner in owners:
            if not state.execute(
                f"SELECT 1 FROM {_quote('restore_' + facts)} WHERE {_quote(owner_column)} = ? LIMIT 1",
                (owner,),
            ).fetchone():
                state.execute(
                    f"DELETE FROM {_quote('restore_' + identities)} WHERE {_quote(owner_column)} = ?",
                    (owner,),
                )
        update_completion(
            state,
            completed_assets=completed,
            revoked_assets=revoked,
            pipeline_version=pipeline_version,
        )
        capture_metadata(source, state, assets=scope, owners=owners, is_cancelled=is_cancelled)


def restore_projection(
    target: sqlite3.Connection,
    state: sqlite3.Connection,
    tables: tuple[str, str],
    *,
    is_cancelled=None,
) -> None:
    """Rehydrate native records without detection, embedding, or clustering."""
    with target:
        for table in (*_metadata_tables(target), *tables):
            _check_cancelled(is_cancelled)
            cursor = state.execute(f"SELECT * FROM {_quote('restore_' + table)}")
            columns = tuple(item[0] for item in cursor.description)
            sql = (
                f"INSERT OR IGNORE INTO {_quote(table)} "
                f"({', '.join(map(_quote, columns))}) "
                f"VALUES ({', '.join('?' for _ in columns)})"
            )
            while rows := cursor.fetchmany(256):
                _check_cancelled(is_cancelled)
                target.executemany(sql, (tuple(row) for row in rows))
        marker = "people_runtime_commits" if tables[0] == "faces" else "pet_runtime_commits"
        for row in state.execute(
            "SELECT operation_id, payload_json, state_synced FROM recognition_restore_commits ORDER BY rowid"
        ):
            target.execute(
                f"INSERT OR IGNORE INTO {_quote(marker)} (operation_id, payload_json, state_synced, created_at, updated_at) "
                "VALUES (?, ?, ?, datetime('now'), datetime('now'))",
                tuple(row),
            )


def _prepare_projection_contents(runtime, saved, tables, *, is_cancelled=None):
    if projection_ready(runtime):
        return
    marker = "people_runtime_commits" if tables[0] == "faces" else "pet_runtime_commits"
    scope = set()
    owner_scope = set()
    statuses = {}
    for row in runtime.execute(f"SELECT payload_json FROM {marker} ORDER BY rowid"):
        _check_cancelled(is_cancelled)
        # Also repair v1 snapshots whose sync acknowledgment preceded this fix.
        # Only explicit mutation scopes may remove saved history; absent media
        # and a merely nonempty runtime never imply retirement or completion.
        payload = json.loads(row[0])
        scope.update(payload.get("changed_asset_ids", ()))
        scope.update(payload.get("retired_asset_ids", ()))
        owner_scope.update(payload.get("affected_pet_ids", payload.get("changed_person_ids", ())))
        for value in (
            *payload.get("revoked_asset_ids", ()),
            *payload.get("retry_asset_ids", ()),
            *payload.get("retired_asset_ids", ()),
        ):
            statuses[value] = False
        if payload.get("completion_evidence_version") == COMPLETION_EVIDENCE_VERSION:
            for value in payload.get("done_asset_ids", ()):
                statuses[value] = True
    values = tuple(scope)
    for start in range(0, len(values), 256):
        capture_snapshot(
            runtime,
            saved,
            tables,
            scope_assets=values[start : start + 256],
            is_cancelled=is_cancelled,
        )
    owners = tuple(owner_scope)
    for start in range(0, len(owners), 256):
        capture_snapshot(
            runtime,
            saved,
            tables,
            scope_assets=(),
            scope_owners=owners[start : start + 256],
            is_cancelled=is_cancelled,
        )
    with saved:
        # Completion is already durable on a receipt-backed replay. Native
        # markers are used here only for revocations; upgrading old successes
        # would give them an unverified detector pipeline contract.
        update_completion(
            saved, revoked_assets=(value for value, done in statuses.items() if not done)
        )
    # Replay is a transaction: cancellation/crash cannot publish a partial runtime.
    # Existing rows may be an interrupted legacy backfill; they never prove ready.
    restore_projection(runtime, saved, tables, is_cancelled=is_cancelled)
    capture_snapshot(runtime, saved, tables, is_cancelled=is_cancelled)
    _check_cancelled(is_cancelled)
    with runtime:
        _mark_projection_ready(runtime)


def _reconcile_lost_commit(runtime, saved, tables, operation) -> None:
    expected_kind = "people_scan_commit" if tables[0] == "faces" else "pet_scan_commit"
    if str(operation.kind) != expected_kind:
        return
    marker = "people_runtime_commits" if tables[0] == "faces" else "pet_runtime_commits"
    if runtime.execute(
        f"SELECT 1 FROM {marker} WHERE operation_id = ?", (operation.operation_id,)
    ).fetchone():
        return
    if saved.execute(
        "SELECT 1 FROM recognition_restore_commits WHERE operation_id = ?",
        (operation.operation_id,),
    ).fetchone():
        return
    payload = operation.payload
    # Native commit and durable sync can be separated by a crash followed by
    # external cache removal. The journal's explicit retirement still applies;
    # absent a receipt, the lost batch cannot claim successful completion.
    with saved:
        retired = tuple(payload.get("retired_asset_ids", ()))
        saved.executemany(
            f"DELETE FROM {_quote('restore_' + tables[0])} WHERE asset_id = ?",
            ((value,) for value in retired),
        )
        update_completion(
            saved,
            revoked_assets=(
                *payload.get("done_asset_ids", ()),
                *payload.get("retry_asset_ids", ()),
                *payload.get("failed_asset_ids", ()),
                *retired,
            ),
        )
        if tables[0] == "pet_detections":
            saved.executemany(
                "UPDATE restore_pet_detections SET is_stale = 1, stale_reason = 'runtime_commit_lost' WHERE asset_id = ?",
                ((value,) for value in payload.get("done_asset_ids", ())),
            )


def prepare_projection(
    source: sqlite3.Connection,
    state: sqlite3.Connection,
    tables: tuple[str, str],
    coordinator,
    *,
    kind: str,
    is_cancelled=None,
    allow_bulk: bool = True,
) -> bool:
    """Only a completed, journaled replay admits writes; reads can use saved rows."""
    _check_cancelled(is_cancelled)
    operation_kind = f"{kind}_restore_projection"

    if coordinator is None:
        # Unbound helpers may read saved rows. Only the session's background
        # reader may replay a nonempty projection under its lease/journal.
        return bootstrap_empty_projection(source, state, tables, None)

    nested = coordinator.mutation_active and not coordinator.projection_work_active
    allow_bulk = allow_bulk and not nested and coordinator.projection_work_allowed
    with coordinator.try_mutation_scope() as acquired:
        if not acquired:
            return False
        pending = coordinator.unfinished_head()
        if projection_ready(source) and (pending is None or str(pending.kind) != operation_kind):
            return True
        if pending is None and _projection_empty(source, state, tables):
            # Schema-only bootstrap has no projection to replay or recover.
            with source:
                _mark_projection_ready(source)
            return True
        if not allow_bulk:
            return False

        source_path = Path(source.execute("PRAGMA database_list").fetchone()[2])
        state_path = Path(state.execute("PRAGMA database_list").fetchone()[2])

        def recover(operation) -> bool:
            with coordinator.restore_projection_scope():
                with (
                    closing(connect_sqlite(source_path)) as runtime,
                    closing(connect_sqlite(state_path)) as saved,
                ):
                    runtime.row_factory = saved.row_factory = sqlite3.Row
                    _prepare_projection_contents(runtime, saved, tables, is_cancelled=is_cancelled)
                coordinator.transition(operation.operation_id, "finalized")
                return True

        coordinator.register_projection_recovery(operation_kind, recover)
        if pending is not None:
            with coordinator.restore_projection_scope():
                if str(pending.kind) == operation_kind:
                    recover(pending)
                else:
                    # Projection recovery is part of the unfinished operation's
                    # lease. Its owning handler runs only after both contexts
                    # are ready; it must not finalize against a partial runtime.
                    _reconcile_lost_commit(source, state, tables, pending)
                    _prepare_projection_contents(source, state, tables, is_cancelled=is_cancelled)
            return projection_ready(source)
        operation_id = coordinator.try_prepare(operation_kind, {})
        if operation_id is None:
            return False
        with coordinator.restore_projection_scope():
            _prepare_projection_contents(source, state, tables, is_cancelled=is_cancelled)
            coordinator.transition(operation_id, "finalized")
        return True


def open_snapshot_read(
    runtime: sqlite3.Connection, state_path: Path | None, tables: tuple[str, str]
) -> sqlite3.Connection:
    """Use durable rows if the rebuildable projection is temporarily absent."""
    if state_path is None or projection_ready(runtime):
        return runtime
    saved = connect_sqlite(state_path, check_same_thread=False)
    saved.row_factory = sqlite3.Row
    configure_sqlite_connection(saved, state_path, wal=True)
    if not saved.execute(
        "SELECT 1 FROM sqlite_master WHERE name = ?", ("restore_" + tables[0],)
    ).fetchone():
        saved.close()
        return runtime
    has_saved_facts = saved.execute(
        f"SELECT 1 FROM {_quote('restore_' + tables[0])} LIMIT 1"
    ).fetchone()
    if not has_saved_facts and runtime.execute(
        f"SELECT 1 FROM {_quote(tables[0])} LIMIT 1"
    ).fetchone():
        # Schema creation and partial backfill must not hide a legacy runtime.
        # This is a display preference, never a proof of complete membership.
        saved.close()
        return runtime
    for table in tables:
        saved.execute(
            f"CREATE TEMP VIEW {_quote(table)} AS SELECT * FROM {_quote('restore_' + table)}"
        )
    runtime.close()
    return saved


def has_saved_snapshot(path: Path, table: str) -> bool:
    if not path.is_file():
        return False
    with closing(connect_sqlite(path)) as conn:
        return (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE name = ?", ("restore_" + table,)
            ).fetchone()
            is not None
        )


def open_context_read(runtime_path: Path, state_path: Path, tables: tuple[str, str]):
    if runtime_path.is_file():
        conn = connect_sqlite(runtime_path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        return open_snapshot_read(conn, state_path, tables)
    conn = connect_sqlite(state_path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    for table in tables:
        conn.execute(
            f"CREATE TEMP VIEW {_quote(table)} AS SELECT * FROM {_quote('restore_' + table)}"
        )
    return conn
