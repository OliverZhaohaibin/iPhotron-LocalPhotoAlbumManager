"""Reuse committed native recognition facts when original media returns."""

from __future__ import annotations

import sqlite3
import logging
from contextlib import closing
from pathlib import Path
from typing import Any
import os
import stat
import tempfile

from ..sqlite_utils import connect_sqlite
from ..utils.pathutils import resolve_work_dir
from ..domain.recognition_availability import RecognitionRestoreStatus


def restore_saved_statuses(
    root: Path, rows: list[dict[str, Any]], repository
) -> list[dict[str, Any]]:
    work = resolve_work_dir(root)
    if work is None or not rows:
        return rows
    ids = tuple(dict.fromkeys(str(row["id"]) for row in rows if row.get("id")))
    if not ids:
        return rows
    paths = [
        (work / folder / database, column)
        for folder, database, column in (
            ("faces", "face_state.db", "face_status"),
            ("pets", "pet_state.db", "pet_status"),
        )
        if (work / folder / database).is_file()
    ]
    if not paths:
        return rows
    existing = repository.get_rows_by_rels(row["rel"] for row in rows if row.get("rel"))
    returning = {
        str(row["id"])
        for row in rows
        if row.get("id")
        and (
            (previous := existing.get(str(row.get("rel")))) is None
            or previous.get("is_deleted")
            or str(previous.get("id") or "") != str(row["id"])
        )
    }
    if not returning:
        return rows
    completed: dict[str, set[str]] = {}
    from ..recognition.restore_snapshot import COMPLETION_EVIDENCE_VERSION

    for path, column in paths:
        found = set()
        values = tuple(returning)
        try:
            if path.is_file():
                with closing(connect_sqlite(path)) as conn:
                    columns = {
                        row[1]
                        for row in conn.execute("PRAGMA table_info(recognition_restore_assets)")
                    }
                    pipeline_target = ""
                    if (
                        column == "pet_status"
                        and conn.execute(
                            "SELECT 1 FROM sqlite_master WHERE name = 'restore_scan_metadata'"
                        ).fetchone()
                    ):
                        metadata = dict(
                            conn.execute(
                                "SELECT key, value FROM restore_scan_metadata WHERE key IN ('detector_migration_target', 'detector_pipeline_version')"
                            )
                        )
                        pipeline_target = (
                            metadata.get("detector_migration_target")
                            or metadata.get("detector_pipeline_version")
                            or ""
                        )
                    if "evidence_version" in columns:
                        for start in range(0, len(values), 900):
                            chunk = values[start : start + 900]
                            predicate = (
                                " AND pipeline_version = ?"
                                if pipeline_target and "pipeline_version" in columns
                                else ""
                            )
                            if pipeline_target and not predicate:
                                continue
                            found.update(
                                str(row[0])
                                for row in conn.execute(
                                    f"SELECT asset_id FROM recognition_restore_assets WHERE completed = 1 AND evidence_version = ?{predicate} AND asset_id IN ({', '.join('?' for _ in chunk)})",
                                    (
                                        COMPLETION_EVIDENCE_VERSION,
                                        *((pipeline_target,) if predicate else ()),
                                        *chunk,
                                    ),
                                )
                            )
        except (sqlite3.Error, OSError):
            logging.getLogger(__name__).warning(
                "Recognition history is unavailable for %s", path, exc_info=True
            )
        completed[column] = found
    result = []
    for value in rows:
        row = dict(value)
        if (
            not row.get("is_deleted")
            and int(row.get("media_type") or 0) == 0
            and not row.get("live_role")
        ):
            for column, assets in completed.items():
                if str(row.get("id")) in assets and row.get(column) != "skipped":
                    row[column] = "done"
            row["_recognition_restore"] = RecognitionRestoreStatus(
                str(row.get("id") or ""),
                str(row.get("id")) in completed.get("face_status", ()),
                str(row.get("id")) in completed.get("pet_status", ()),
            )
        result.append(row)
    return result


def saved_asset_paths(root: Path, asset_ids) -> tuple[tuple[str, Path], ...]:
    """Advisory paths prevent empty-pin decisions before an external reindex."""
    work = resolve_work_dir(root)
    values = tuple(dict.fromkeys(asset_ids))
    if work is None or not values:
        return ()
    paths = set()
    for folder, database, tables in (
        ("faces", "face_state.db", ("restore_faces", "manual_faces")),
        ("pets", "pet_state.db", ("restore_pet_detections",)),
        ("faces", "face_index.db", ("faces",)),
        ("pets", "pet_index.db", ("pet_detections",)),
    ):
        path = work / folder / database
        if not path.is_file():
            continue
        with closing(connect_sqlite(path)) as conn:
            for table in tables:
                if not conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE name = ?", (table,)
                ).fetchone():
                    continue
                for start in range(0, len(values), 900):
                    chunk = values[start : start + 900]
                    for row in conn.execute(
                        f"SELECT DISTINCT asset_id, asset_rel FROM {table} WHERE asset_id IN ({', '.join('?' for _ in chunk)})",
                        chunk,
                    ):
                        if row[1]:
                            paths.add((str(row[0]), root / str(row[1])))
    return tuple(paths)


def repair_saved_crop(root: Path, path: Path, repository) -> bool:
    """Regenerate a managed crop from saved geometry, without an AI runtime."""
    work = resolve_work_dir(root)
    if work is None:
        return False
    target = Path(path).resolve()
    for folder, database, table, kind in (
        ("faces", "face_state.db", "restore_faces", "person"),
        ("pets", "pet_state.db", "restore_pet_detections", "pet"),
    ):
        directory = work / folder
        try:
            relative = target.relative_to(directory.resolve())
        except ValueError:
            continue
        if not relative.parts or relative.parts[0] != "thumbnails":
            return False
        state_path = directory / database
        if not state_path.is_file():
            return False
        record = None
        with closing(connect_sqlite(state_path)) as conn:
            conn.row_factory = sqlite3.Row
            for candidate in (
                ("recognition_restore_crops", table, "manual_faces")
                if kind == "person"
                else ("recognition_restore_crops", table)
            ):
                if not conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE name = ?", (candidate,)
                ).fetchone():
                    continue
                record = conn.execute(
                    f"SELECT asset_id, box_x, box_y, box_w, box_h FROM {candidate} WHERE thumbnail_path = ? LIMIT 1",
                    (relative.as_posix(),),
                ).fetchone()
                if record is not None:
                    break
        if record is None:
            return False
        from ..utils.hashutils import compute_file_id
        from ..people.image_utils import load_image_rgb, save_face_thumbnail
        from ..pets.image_utils import save_pet_thumbnail

        for row in repository.get_all_rows_by_ids((str(record["asset_id"]),)):
            if row.get("is_deleted") or not row.get("rel"):
                continue
            source = root / str(row["rel"])
            try:
                version = _crop_source_version(source)
                if (
                    version is None
                    or str(record["asset_id"]) != f"as_{compute_file_id(source)}"
                ):
                    continue
                image = load_image_rgb(source)
            except OSError:
                continue

            try:
                if _crop_source_version(source) != version:
                    continue
                bounds = tuple(
                    int(record[key]) for key in ("box_x", "box_y", "box_w", "box_h")
                )
                target.parent.mkdir(parents=True, exist_ok=True)
                descriptor, temporary = tempfile.mkstemp(suffix=".png", dir=target.parent)
                os.close(descriptor)
                try:
                    writer = save_face_thumbnail if kind == "person" else save_pet_thumbnail
                    writer(image, bounds, Path(temporary))
                    # The pathname may be replaced while decoding or cropping.
                    if _crop_source_version(source) != version:
                        continue
                    os.replace(temporary, target)
                    return True
                finally:
                    Path(temporary).unlink(missing_ok=True)
            except OSError:
                continue
            finally:
                image.close()
    return False


def _crop_source_version(path: Path) -> tuple[int, int, int, int, int] | None:
    info = path.stat()
    if not stat.S_ISREG(info.st_mode):
        return None
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns
