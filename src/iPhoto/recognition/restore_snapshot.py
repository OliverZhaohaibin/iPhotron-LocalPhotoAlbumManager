"""Durable, model-free recognition projections in each context's state database."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Iterable

from iPhoto.sqlite_utils import configure_sqlite_connection, connect_sqlite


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
            asset_id TEXT PRIMARY KEY, completed INTEGER NOT NULL DEFAULT 1
        )
    """)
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
        with state:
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


def capture_snapshot(
    source: sqlite3.Connection,
    state: sqlite3.Connection,
    tables: tuple[str, str],
    *,
    completed_assets: Iterable[str] = (),
    scope_assets: Iterable[str] | None = None,
    is_cancelled=None,
) -> None:
    """Refresh committed assets without scanning unrelated native detections."""
    facts, identities = tables
    owner_column = "person_id" if facts == "faces" else "pet_id"
    completed = set(str(value) for value in completed_assets if value)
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
                completed_assets=values,
                is_cancelled=is_cancelled,
            )
        capture_metadata(source, state, is_cancelled=is_cancelled)
        with state:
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
    current_assets = {str(row["asset_id"]) for row in fact_rows if row["asset_id"]}
    replaced = completed | current_assets
    owners = {str(row[owner_column]) for row in fact_rows if row[owner_column]}
    for row in select_rows(state, "restore_" + facts, "asset_id", replaced):
        if row[owner_column]:
            owners.add(str(row[owner_column]))
    identity_rows = list(
        select_rows(source, identities, owner_column, None if scope is None else owners)
    )
    with state:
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
        state.executemany(
            "INSERT OR REPLACE INTO recognition_restore_assets(asset_id) VALUES (?)",
            ((value,) for value in replaced),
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
        target.execute(
            f"INSERT OR IGNORE INTO {_quote(marker)} (operation_id, payload_json, state_synced, created_at, updated_at) "
            "VALUES ('restore-projection', '{}', 1, datetime('now'), datetime('now'))"
        )


def prepare_projection(
    source: sqlite3.Connection,
    state: sqlite3.Connection,
    tables: tuple[str, str],
    coordinator,
    *,
    kind: str,
    is_cancelled=None,
) -> None:
    """Backfill/rebuild under the same lease and recovery journal as native writes."""
    _check_cancelled(is_cancelled)
    ensure_restore_schema(source, state, tables)
    operation_kind = f"{kind}_restore_projection"

    def apply() -> None:
        if source.execute(f"SELECT 1 FROM {_quote(tables[0])} LIMIT 1").fetchone():
            capture_snapshot(source, state, tables, is_cancelled=is_cancelled)
        else:
            restore_projection(source, state, tables, is_cancelled=is_cancelled)

    # Recovery must open fresh handles: the first caller may have already closed.
    source_path = Path(source.execute("PRAGMA database_list").fetchone()[2])
    state_path = Path(state.execute("PRAGMA database_list").fetchone()[2])

    def recover(operation) -> bool:
        with coordinator.restore_projection_scope():
            with (
                closing(connect_sqlite(source_path)) as runtime,
                closing(connect_sqlite(state_path)) as saved,
            ):
                runtime.row_factory = saved.row_factory = sqlite3.Row
                if runtime.execute(f"SELECT 1 FROM {_quote(tables[0])} LIMIT 1").fetchone():
                    capture_snapshot(runtime, saved, tables, is_cancelled=is_cancelled)
                else:
                    restore_projection(runtime, saved, tables, is_cancelled=is_cancelled)
            coordinator.transition(operation.operation_id, "finalized")
            return True

    # Repository instances are short-lived; recovery registrations are library-scoped.
    with coordinator.execution_lock:
        registered = getattr(coordinator, "_restore_projection_handlers", None)
        if registered is None:
            registered = set()
            coordinator._restore_projection_handlers = registered
        key = (operation_kind, source_path, state_path)
        if key not in registered:
            coordinator.register_recovery_handler({operation_kind}, recover)
            registered.add(key)
    with coordinator.try_mutation_scope() as acquired:
        if not acquired:
            return
        pending = coordinator.unfinished_head()
        if pending is not None:
            if str(pending.kind) == operation_kind:
                recover(pending)
            else:
                marker = "people_runtime_commits" if kind == "people" else "pet_runtime_commits"
                if not source.execute(f"SELECT 1 FROM {_quote(marker)} LIMIT 1").fetchone():
                    # The owning mutation already holds the journal lease. Cache
                    # reconstruction is part of that operation's recoverable apply.
                    restore_projection(source, state, tables, is_cancelled=is_cancelled)
            return
        has_native = source.execute(f"SELECT 1 FROM {_quote(tables[0])} LIMIT 1").fetchone()
        backfilled = state.execute(
            "SELECT value FROM recognition_restore_meta WHERE key = 'backfilled'"
        ).fetchone()
        if has_native and backfilled:
            return
        marker = "people_runtime_commits" if kind == "people" else "pet_runtime_commits"
        if not has_native and source.execute(f"SELECT 1 FROM {_quote(marker)} LIMIT 1").fetchone():
            return
        if (
            not has_native
            and not state.execute(
                f"SELECT 1 FROM {_quote('restore_' + tables[0])} LIMIT 1"
            ).fetchone()
            and not state.execute("SELECT 1 FROM recognition_restore_assets LIMIT 1").fetchone()
        ):
            return
        operation_id = coordinator.try_prepare(operation_kind, {})
        if operation_id is None:
            return
        with coordinator.restore_projection_scope():
            apply()
            coordinator.transition(operation_id, "finalized")


def open_snapshot_read(
    runtime: sqlite3.Connection, state_path: Path | None, tables: tuple[str, str]
) -> sqlite3.Connection:
    """Use durable rows if the rebuildable projection is temporarily absent."""
    if (
        state_path is None
        or runtime.execute(f"SELECT 1 FROM {_quote(tables[0])} LIMIT 1").fetchone()
    ):
        return runtime
    marker = "people_runtime_commits" if tables[0] == "faces" else "pet_runtime_commits"
    if runtime.execute(f"SELECT 1 FROM {_quote(marker)} LIMIT 1").fetchone():
        return runtime
    saved = connect_sqlite(state_path, check_same_thread=False)
    saved.row_factory = sqlite3.Row
    configure_sqlite_connection(saved, state_path, wal=True)
    if not saved.execute(
        "SELECT 1 FROM sqlite_master WHERE name = ?", ("restore_" + tables[0],)
    ).fetchone():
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
